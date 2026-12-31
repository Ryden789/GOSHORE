"""GOSHORE 手机版常设 E2E 回归：goshor_server 子进程 + Playwright 无头断言。

用法：python scripts/e2e_mobile.py
退出码：0 = 全部通过；1 = 有用例失败（含服务器启动失败）。

- 共享题库用 .tools/mobile_prep/goshor.db（硬链接进临时目录，只读附加，不改动原库）；
- 个人数据目录（users/）落在 scripts/_e2e_tmp/，跑完整体删除，绝不污染真实数据；
- 覆盖：全路由零 JS 报错、每次路由切换「恰好一次入场动画且动画开始时 DOM 已是
  目标页」、开门守卫 → 每日一题 → 组卷做题（判分/跳过）→ 结算页闭环、
  游客/登录/备份导出接口冒烟。
"""
import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRV_DIR = REPO / "android" / "app" / "src" / "main" / "python"
SRC_DB = REPO / ".tools" / "mobile_prep" / "goshor.db"
if not SRC_DB.exists():
    # CI/新克隆没有 .tools 构建产物时，用仓库内示例库跑同一套回归
    SRC_DB = REPO / "assets" / "content-sample.db"
TMP = REPO / "scripts" / "_e2e_tmp"
WEB_DIR = REPO / "static"

failures = []


def record(ok, name, detail=""):
    tag = "PASS" if ok else "FAIL"
    line = f"[{tag}] {name}"
    if detail:
        line += f" — {detail}"
    print(line, flush=True)
    if not ok:
        failures.append(name)


BASE = ""  # 服务器起来后赋值

# 量「真实渲染字号」的探针：统计页面上所有**可见文字叶子元素**的 computed font-size。
# 只量 <html> 上的 --read-font 变量是不够的 —— 变量变了、元素却写死 px 时它照样通过，
# 这正是「只有设置页看着变了、其它页面纹丝不动」能溜过测试的原因。
FONT_PROBE = """() => {
  const out = [];
  document.querySelectorAll('body *').forEach(el => {
    if (el.children.length) return;                 // 只看叶子，避免容器重复计数
    if (!(el.textContent || '').trim()) return;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return;
    const cs = getComputedStyle(el);
    if (cs.display === 'none' || cs.visibility === 'hidden') return;
    if (parseFloat(cs.opacity) === 0) return;
    const fs = parseFloat(cs.fontSize);
    if (fs > 0) out.push(fs);
  });
  if (!out.length) return null;
  out.sort((a, b) => a - b);
  const sum = out.reduce((a, b) => a + b, 0);
  return {
    n: out.length,
    median: +out[Math.floor(out.length / 2)].toFixed(2),
    mean: +(sum / out.length).toFixed(2),
    min: out[0], max: out[out.length - 1],
  };
}"""


def http_get(path, expect=200):
    try:
        with urllib.request.urlopen(BASE + path, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, {}


def http_post(path, payload, expect=200):
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8"))
        except Exception:
            return e.code, {}


# ---------------------------------------------------------------- 服务器子进程

def start_server():
    """临时目录 + 硬链接共享库 + 子进程启动 goshor_server，返回 (proc, port)。"""
    if TMP.exists():
        shutil.rmtree(TMP, ignore_errors=True)
    (TMP / "img").mkdir(parents=True, exist_ok=True)
    dst_db = TMP / "goshor.db"
    try:
        os.link(SRC_DB, dst_db)  # 硬链接：秒级、零拷贝；服务器只读附加，不写共享库
    except OSError:
        shutil.copy2(SRC_DB, dst_db)

    # 图片目录：桌面题库 vault 存在则复用（只读），否则用空目录（图片 404 不影响断言）
    img_dir = TMP / "img"
    try:
        cfg = json.loads((REPO / "data" / "settings.json").read_text(encoding="utf-8"))
        vault = Path(cfg.get("vault_path", ""))
        if vault.is_dir():
            img_dir = vault
    except Exception:
        pass

    code = (
        "import sys, threading;"
        "from pathlib import Path;"
        f"sys.path.insert(0, {str(REPO)!r});"
        f"sys.path.insert(0, {str(SRV_DIR)!r});"
        "import app.db as _db;"
        # P0 拆库后 connect() 会优先判断桌面 content.db/user.db；E2E 跑在开发机上，
        # 若不屏蔽这两个真实路径，游客统计会读到开发者的 data/user.db（今日已答），
        # 每日开门卡就被误判为已完成。手机端本质是单库，必须只走临时库。
        f"_db.CONTENT_DB_PATH = Path({str(TMP / 'content.db')!r});"
        f"_db.USER_DB_PATH = Path({str(TMP / 'user.db')!r});"
        "import goshor_server as g;"
        f"p = g.start({str(dst_db)!r}, {str(img_dir)!r}, {str(WEB_DIR)!r});"
        "print('PORT=%d' % p, flush=True);"
        "threading.Event().wait()"
    )
    proc = subprocess.Popen(
        [sys.executable, "-u", "-c", code],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")

    port = None
    deadline = time.time() + 60
    while time.time() < deadline:
        if proc.poll() is not None:
            err = proc.stderr.read() if proc.stderr else ""
            raise RuntimeError(f"goshor_server 子进程提前退出（rc={proc.returncode}）：\n{err}")
        line = proc.stdout.readline()
        if not line:
            continue
        line = line.strip()
        if line.startswith("PORT="):
            port = int(line.split("=", 1)[1])
            break
    if not port:
        raise RuntimeError("60 秒内未拿到 goshor_server 监听端口")

    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 60
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(base + "/api/auth/me", timeout=5) as resp:
                if resp.status == 200:
                    return proc, port
        except Exception:
            time.sleep(0.5)
    proc.kill()
    raise RuntimeError("goshor_server 端口已监听但 /api/auth/me 持续不可达")


def stop_server(proc):
    if proc and proc.poll() is None:
        proc.kill()
        try:
            proc.wait(timeout=10)
        except Exception:
            pass


def cleanup_tmp():
    for _ in range(5):
        try:
            shutil.rmtree(TMP, ignore_errors=False)
            return
        except OSError:
            time.sleep(0.8)
    shutil.rmtree(TMP, ignore_errors=True)


# ---------------------------------------------------------------- HTTP 冒烟

def check_http():
    import uuid
    uname = "e2e_" + uuid.uuid4().hex[:8]
    pw = "e2e_pass_123"

    code, me = http_get("/api/auth/me")
    record(code == 200 and me.get("isGuest") is True,
           "HTTP 初始为游客", f"me={me}")

    code, r = http_post("/api/auth/register",
                        {"username": uname, "password": pw, "migrateGuest": False})
    record(code == 200 and r.get("username") == uname and r.get("uid", 0) > 0,
           "HTTP 注册新账号", f"uid={r.get('uid')}")

    code, r = http_post("/api/auth/logout", {})
    record(code == 200 and r.get("isGuest") is True, "HTTP 登出回游客")

    code, r = http_post("/api/auth/login", {"username": uname, "password": "wrong_pw"})
    record(code == 400, "HTTP 错误密码拒绝登录", f"状态码 {code}")

    code, r = http_post("/api/auth/login", {"username": uname, "password": pw})
    record(code == 200 and r.get("username") == uname and not r.get("isGuest"),
           "HTTP 正确密码登录", f"uid={r.get('uid')}")

    code, r = http_post("/api/backup/export", {"include_key": False})
    ok = (code == 200 and r.get("ok") is True
          and str(r.get("name", "")).endswith(".zip") and r.get("size", 0) > 0)
    record(ok, "HTTP 备份导出", f"{r.get('name')} {r.get('size', 0)}B")


# --------------------------------------------------------------- 浏览器断言

# 动画探针：记录 #view 上 pageIn 动画每次触发时的「页面标识」（hash + DOM 结构签名）。
# 双口径：
#   __animLog  —— animationstart 事件（捕获跨帧的"闪两次"：旧页先动画、渲染完再动画）；
#   __animAdds —— MutationObserver 统计 page-in class 被添加次数（同帧同步重复 add
#                 会被浏览器合并成一次动画事件，但 mutation 记录不会合并）。
INIT_JS = """
/* 新手引导默认已读：E2E 断言的是回归流程，不该被首次启动的蒙层挡住点击；
   「引导本身能不能开/关」在最前面的用例里显式 openGuide() 验证。 */
try { localStorage.setItem('g:onboard_done', 'true'); } catch (e) {}
window.__animLog = [];
window.__animAdds = 0;
window.__sig = function () {
  var v = document.getElementById('view');
  if (!v) return location.hash + '|none';
  return location.hash + '|' + v.childElementCount + '|' + v.innerHTML.length;
};
document.addEventListener('animationstart', function (e) {
  if (e.target && e.target.id === 'view' && e.animationName === 'pageIn') {
    window.__animLog.push(window.__sig());
  }
}, true);
(function () {
  function attach() {
    var v = document.getElementById('view');
    if (!v) return;
    new MutationObserver(function (muts) {
      muts.forEach(function (m) {
        var had = m.oldValue && m.oldValue.indexOf('page-in') !== -1;
        if (!had && v.classList.contains('page-in')) window.__animAdds++;
      });
    }).observe(v, { attributes: true, attributeFilter: ['class'],
                    attributeOldValue: true });
  }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', attach);
  } else { attach(); }
})();
"""


def check_browser():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        record(False, "Playwright 环境", "未安装 playwright，无法做页面回归")
        return

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        pg = browser.new_page(viewport={"width": 390, "height": 844})
        pg.add_init_script(INIT_JS)
        js_errors = []   # pageerror + console error（剔除资源加载失败）

        def on_page_error(e):
            """未捕获异常 / 未处理的 Promise 拒绝。

            只留 message 的话，真凶（比如某个子渲染器往已卸载 DOM 写 onclick）会被
            route() 的 catch 吞掉、并归到「当前正在检查的那个路由」上，根本定位不到。
            所以这里把调用栈一起打出来。
            """
            js_errors.append(str(e))
            print("  [PAGEERROR] " + str(e), flush=True)
            for line in (getattr(e, "stack", "") or "").strip().splitlines()[:4]:
                print("      " + line.strip(), flush=True)

        pg.on("pageerror", on_page_error)
        # 资源 404 不算 JS 错误：CI 里没有题库 vault，示例库里 127 道图形推理题的
        # 配图必然 404（见上面 img_dir 的说明）。ErrorGuard 会把这类失败以
        # console.error("[goshore:resource] ...") 打出来，和浏览器自带的
        # "Failed to load resource" 一样要排除，否则断言永远红。
        pg.on("console", lambda m: js_errors.append(m.text)
            if m.type == "error"
            and "Failed to load resource" not in m.text
            and not m.text.startswith("[goshore:resource]") else None)

        # ---- 启动：已登录（HTTP 冒烟末尾登录了 E2E 账号）→ 首页渲染，开门卡可见
        pg.goto(BASE + "/#/home", wait_until="domcontentloaded", timeout=20000)
        try:
            # 冷启动首次 /api/stats 需要建索引连接，给足余量（机器慢时不误判）
            # 新版首页是 study-home；完整统计折叠在 details 内，不能等 .stat-grid 可见
            pg.wait_for_selector(".study-home", timeout=45000)
        except Exception as e:
            detail = f"异常：{e}"
            if js_errors:
                detail += "；JS 错误：" + "；".join(js_errors[:3])
            try:
                detail += f"；hash={pg.evaluate('location.hash')}"
            except Exception:
                pass
            try:
                detail += "；view=" + pg.locator("#view").inner_text()[:120].replace("\n", " ")
            except Exception:
                pass
            record(False, "启动首页渲染", detail)
            browser.close()
            return
        daily_visible = pg.locator("#dailyGo").count() == 1
        daily_flag = pg.evaluate("DAILY_DONE")
        record(daily_visible and daily_flag is False,
               "新账号首页出现每日开门卡",
               f"#dailyGo 可见={daily_visible}，DAILY_DONE={daily_flag}")

        # ---- 新手引导：分层蒙层能开、能翻步、跳过即落本地偏好（常驻入口在 #/help）
        try:
            seeded = pg.evaluate("Pref.get('onboard_done', false)")
            pg.evaluate("openGuide()")
            pg.wait_for_selector(".guide-mask .guide-tip", timeout=4000)
            title1 = pg.locator("#gTitle").inner_text()
            pg.click("#gNext")
            pg.wait_for_function(
                "document.querySelector('#gStep').textContent.startsWith('2 /')", timeout=4000)
            pg.click("#gSkip")
            pg.wait_for_function("!document.querySelector('.guide-mask')", timeout=4000)
            done = pg.evaluate("Pref.get('onboard_done', false)")
            record(bool(seeded) and bool(title1) and done is True,
                   "新手引导：蒙层可开可翻步，跳过即持久化",
                   f"seed={seeded}，首步={title1}，标记={done}")
        except Exception as e:
            record(False, "新手引导：蒙层可开可翻步，跳过即持久化", f"异常：{e}")

        # ---- WARMUP-OPT 每日一题可选：未完成时可直接进入练习/复习/资料页，不再弹回首页
        pg.evaluate("window.__animLog.length = 0")
        pg.evaluate("location.hash = '#/practice'")
        try:
            pg.wait_for_selector("#pGo", timeout=15000)
        except Exception:
            pass
        direct = pg.evaluate("location.hash")
        no_door = pg.locator("#doorPrompt").count() == 0
        practice_ok = pg.locator("#pGo").count() == 1
        record(direct == "#/practice" and no_door and practice_ok,
               "WARMUP-OPT 未完成每日一题也可直达 #/practice，无拦截弹窗",
               f"hash={direct}，#pGo={practice_ok}，弹窗={not no_door}")

        # 回到首页：每日热身卡仍可见，提供「抽今日一题」与「今天跳过」
        pg.evaluate("location.hash = '#/home'")
        try:
            pg.wait_for_selector(".study-home", timeout=15000)
        except Exception:
            pass
        warm_ok = pg.locator("#dailyGo").count() == 1 and pg.locator("#dailySkip").count() == 1
        record(warm_ok, "WARMUP-OPT 首页保留每日一题与跳过入口",
               f"#dailyGo={pg.locator('#dailyGo').count()}，#dailySkip={pg.locator('#dailySkip').count()}")

        # ---- 完成每日一题（开门题）：抽题 → 判分 → 结算 1 题
        try:
            pg.locator("#dailyGo").click()
            pg.wait_for_selector(".opt", timeout=20000)
            pg.locator(".opt").first.click()
            pg.wait_for_selector("#nextBtn", timeout=8000)
            pg.locator("#nextBtn").click()  # 查看结算
            pg.wait_for_selector(".sum-num", timeout=8000)
            m = re.match(r"\s*(\d+)\s*/\s*(\d+)", pg.locator(".sum-num").inner_text())
            ok = bool(m) and int(m.group(2)) == 1
            record(ok, "每日一题完成并出结算页",
                   f"结算 {pg.locator('.sum-num').inner_text().strip()}")
        except Exception as e:
            record(False, "每日一题完成并出结算页", f"异常：{e}")
            browser.close()
            return
        record(pg.evaluate("DAILY_DONE") is True, "开门后 DAILY_DONE=true")

        # ---- N3 考试倒计时：设置日期 → 首页横幅（区间配色/文案）→ 清除后消失
        try:
            from datetime import date as _d, timedelta as _td
            soon = (_d.today() + _td(days=5)).isoformat()
            code, _ = http_post("/api/settings", {"exam_date": soon})
            if code != 200:
                raise RuntimeError(f"写入考试日期失败，HTTP {code}")
            js_errors.clear()
            pg.evaluate("location.hash = '#/all'")
            pg.wait_for_timeout(300)
            pg.evaluate("location.hash = '#/home'")
            pg.wait_for_selector(".countdown", timeout=15000)
            cd = pg.locator(".countdown").first
            cls = cd.get_attribute("class") or ""
            txt = " ".join(cd.inner_text().split())
            big = cd.locator(".cd-n").inner_text().strip()
            problems = []
            if "cd-soon" not in cls:
                problems.append(f"5 天后应为朱砂临考区间，实际 class={cls!r}")
            if big != "5":
                problems.append(f"大号天数应为 5，实际 {big!r}")
            if "天后考试" not in txt:
                problems.append("缺少「天后考试」文案")
            if soon not in txt:
                problems.append(f"未显示考试日期 {soon}")
            if js_errors:
                problems.append("JS 错误：" + "；".join(js_errors[:3]))
            record(not problems, "N3 倒计时：设置日期后首页出现横幅",
                   "；".join(problems) if problems else f"{cls.strip()} · {txt[:44]}")

            code, _ = http_post("/api/settings", {"exam_date": ""})
            if code != 200:
                raise RuntimeError(f"清除考试日期失败，HTTP {code}")
            pg.evaluate("location.hash = '#/all'")
            pg.wait_for_timeout(300)
            pg.evaluate("location.hash = '#/home'")
            pg.wait_for_selector(".study-home", timeout=15000)
            pg.wait_for_timeout(500)
            left = pg.locator(".countdown").count()
            record(left == 0, "N3 倒计时：清除日期后横幅消失",
                   f"剩余 .countdown 数量={left}")
        except Exception as e:
            record(False, "N3 倒计时：设置日期后首页出现横幅", f"异常：{e}")

        # ---- N2 学习提醒：设置页 UI → 保存生效 → 本地镜像 + 网页版轮询就位 → 可关闭
        try:
            js_errors.clear()
            pg.evaluate("location.hash = '#/settings'")
            pg.wait_for_selector("#setRemindOn", timeout=15000)
            problems = [f"缺少 {el}" for el in
                        ("#setRemind", "#setRemindPlan", "#remindState",
                         "#remindPerm", "#remindSys")
                        if pg.locator(el).count() != 1]
            state = ""
            if not problems:
                if not pg.locator("#setRemindOn").is_checked():
                    pg.locator("#setRemindOn").check()
                pg.fill("#setRemind", "07:30")
                pg.locator("#setRemindPlan").check()
                pg.locator("#setSave").click()
                pg.wait_for_timeout(1000)
                state = " ".join(pg.locator("#remindState").inner_text().split())
                if "已保存" not in state and "已开启" not in state:
                    problems.append(f"保存后状态文案异常：{state!r}")
                if js_errors:
                    problems.append("JS 错误：" + "；".join(js_errors[:3]))
            record(not problems, "N2 提醒：设置页开关/时间/planOnly 可保存",
                   "；".join(problems) if problems else f"状态：{state[:44]}")

            # 偏好已落到服务端（换浏览器 / 换设备仍生效）
            code, s = http_get("/api/settings")
            got = ({k: s.get(k) for k in
                    ("reminder_on", "reminder_time", "reminder_plan_only")}
                   if code == 200 else {})
            record(code == 200 and got == {"reminder_on": True,
                                           "reminder_time": "07:30",
                                           "reminder_plan_only": True},
                   "N2 提醒：偏好已持久化到 /api/settings",
                   f"HTTP {code} · {got}")

            # 本地镜像 + 网页版轮询已就位（APP 内则由原生 AlarmManager 接棒）
            mirror = pg.evaluate("JSON.stringify(Pref.get('reminder', ''))") or ""
            # 注意：ReminderWeb 是顶层 const，不会挂到 window 上，必须用裸标识符访问
            has_timer = pg.evaluate(
                "typeof ReminderWeb !== 'undefined' && !!ReminderWeb.timer")
            record("07:30" in mirror and has_timer,
                   "N2 提醒：本地镜像 + 网页版轮询已启动",
                   f"mirror={mirror} timer={has_timer}")

            # 关掉提醒 → 状态与服务端同步回「已关闭」
            pg.locator("#setRemindOn").uncheck()
            pg.locator("#setSave").click()
            pg.wait_for_timeout(800)
            off = " ".join(pg.locator("#remindState").inner_text().split())
            code, s = http_get("/api/settings")
            record("已关闭" in off and s.get("reminder_on") is False,
                   "N2 提醒：关闭后状态与服务端同步",
                   f"状态={off!r} reminder_on={s.get('reminder_on')}")
        except Exception as e:
            record(False, "N2 提醒：设置页开关/时间/planOnly 可保存", f"异常：{e}")

        # ---- N1 断点续做：草稿卡片 → 继续还原（题号/已答/解析）→ 进度回写 → 放弃
        try:
            js_errors.clear()
            # 取 3 道真题做草稿（用顺序组卷接口拿真实 id，避免写死不存在的题）
            code, paper = http_post("/api/paper/sequential",
                                    {"module": "", "kaodian": "", "n": 3})
            ids = paper.get("ids") or []
            if code != 200 or len(ids) < 3:
                raise RuntimeError(f"取不到 3 道真题：HTTP {code} ids={ids}")
            code, _ = http_post("/api/paper-draft/save", {
                "scope": "normal", "title": "E2E 真题卷", "ids": ids,
                "state": {"cur": 0, "deadline": 0,
                          "answers": [{"sel": "A", "correct": False, "ms": 1200, "marked": True},
                                      None, None]},
            })
            if code != 200:
                raise RuntimeError(f"写草稿失败，HTTP {code}")

            pg.evaluate("location.hash = '#/all'")
            pg.wait_for_timeout(300)
            pg.evaluate("location.hash = '#/home'")
            pg.wait_for_selector(".draft-resume", timeout=15000)
            card_txt = " ".join(pg.locator(".draft-resume").first.inner_text().split())
            problems = []
            if "E2E 真题卷" not in card_txt:
                problems.append(f"卡片未显示卷名：{card_txt!r}")
            if "已答 1/3" not in card_txt:
                problems.append(f"卡片进度不对（应为已答 1/3）：{card_txt!r}")
            if "还剩 2 题" not in card_txt:
                problems.append(f"卡片未显示剩余题数：{card_txt!r}")
            if pg.locator('.draft-resume [data-draft-go="normal"]').count() != 1:
                problems.append("缺少「继续」按钮")
            if pg.locator('.draft-resume [data-draft-drop="normal"]').count() != 1:
                problems.append("缺少「放弃」按钮")
            if js_errors:
                problems.append("JS 错误：" + "；".join(js_errors[:3]))
            record(not problems, "N1 续做：首页出现「继续上次」卡片",
                   "；".join(problems) if problems else card_txt[:60])

            # 点「继续」→ 还原到第 1 题，已判题的着色与解析都要回来
            pg.locator('.draft-resume [data-draft-go="normal"]').click()
            pg.wait_for_selector(".opt", timeout=20000)
            prog = " ".join(pg.locator(".prog").inner_text().split())
            n_opt = pg.locator(".opt").count()
            n_correct = pg.locator(".opt.correct").count()
            n_disabled = pg.locator(".opt.disabled").count()
            has_ana = pg.locator("#anaBox .analysis").count() == 1
            problems = []
            if "第 1 / 3 题" not in prog:
                problems.append(f"未还原到第 1 题：{prog!r}")
            if n_disabled != n_opt or n_opt < 2:
                problems.append(f"已答题的选项应全部置灰：disabled={n_disabled} opt={n_opt}")
            if n_correct != 1:
                problems.append(f"应高亮 1 个正确选项：correct={n_correct}")
            if not has_ana:
                problems.append("已答题未还原解析框")
            if js_errors:
                problems.append("JS 错误：" + "；".join(js_errors[:3]))
            record(not problems, "N1 续做：继续后还原题号/已答态/解析",
                   "；".join(problems) if problems else f"{prog} · 选项 {n_opt} 个")

            # 已答题不得重复计入：`.opt.disabled` 带 pointer-events:none（UI 层已拦住），
            # 再用合成 click 绕过 pointer-events 打一次，逻辑层（judge 里的早退）也必须拦住
            before = http_get("/api/paper-draft/normal")[1].get("draft", {}).get("state", {})
            pg.evaluate("document.querySelectorAll('.opt')[0].click()")
            pg.wait_for_timeout(500)
            after = http_get("/api/paper-draft/normal")[1].get("draft", {}).get("state", {})
            same = json.dumps(before.get("answers", [])[:1]) == \
                json.dumps(after.get("answers", [])[:1])
            record(same and pg.locator("#anaBox .analysis").count() == 1,
                   "N1 续做：已答题重复点击不重复计入",
                   f"前={json.dumps(before.get('answers', [])[:1], ensure_ascii=False)[:60]}")

            # 答第 2 题 → 进度自动回写服务端（节流窗口 2.5s，尾随补写后必已落盘）
            pg.locator("#nextBtn").click()
            pg.wait_for_timeout(300)
            pg.locator(".opt").first.click()
            pg.wait_for_timeout(3200)
            st = http_get("/api/paper-draft/normal")[1].get("draft", {}).get("state", {})
            ans = st.get("answers") or []
            sel2 = (ans[1] or {}).get("sel") if len(ans) > 1 else None
            record(bool(sel2), "N1 续做：答题后进度自动回写服务端",
                   f"answers[1].sel={sel2!r} cur={st.get('cur')}")

            # 退出做题页 → 首页卡片进度更新为已答 2/3
            pg.locator("#runExit").click()
            pg.wait_for_selector(".draft-resume", timeout=15000)
            card2 = " ".join(pg.locator(".draft-resume").first.inner_text().split())
            record("已答 2/3" in card2, "N1 续做：退出后首页卡片进度已更新",
                   card2[:60])

            # 放弃 → 卡片消失 + 服务端草稿清空
            pg.locator('.draft-resume [data-draft-drop="normal"]').click()
            pg.wait_for_timeout(800)
            left_cards = pg.locator(".draft-resume").count()
            code, drafts = http_get("/api/paper-drafts")
            items = drafts.get("items") if code == 200 else None
            record(left_cards == 0 and items == [],
                   "N1 续做：放弃后卡片消失且服务端草稿清空",
                   f"卡片={left_cards} items={items}")

            # 过期考场草稿：继续即按「时间到」直接结算（不再二次确认）
            code, _ = http_post("/api/paper-draft/save", {
                "scope": "exam", "title": "E2E 考场卷", "ids": ids,
                "state": {"cur": 0, "deadline": int(time.time() * 1000) - 60000,
                          "answers": [{"sel": "A", "ms": 100}, None, None]},
            })
            if code != 200:
                raise RuntimeError(f"写考场草稿失败，HTTP {code}")
            pg.evaluate("location.hash = '#/all'")
            pg.wait_for_timeout(300)
            pg.evaluate("location.hash = '#/home'")
            pg.wait_for_selector('.draft-resume [data-draft-go="exam"]', timeout=15000)
            pg.locator('.draft-resume [data-draft-go="exam"]').click()
            pg.wait_for_selector(".sum-num", timeout=20000)
            sum_txt = " ".join(pg.locator(".sum-num").inner_text().split())
            code, drafts = http_get("/api/paper-drafts")
            record(bool(sum_txt) and (drafts.get("items") or []) == [],
                   "N1 续做：过期考场草稿继续即直接结算",
                   f"结算={sum_txt!r} 剩余草稿={drafts.get('items')}")
        except Exception as e:
            record(False, "N1 续做：整体流程（卡片→继续→回写→放弃→过期考场）", f"异常：{e}")

        # ---- N5 夜间模式（移动端）：设置页三态 → 落 data-theme → 暗底真生效 → 刷新保持
        # 断言「计算后的 body 底色」而不只是 data-theme 属性 —— 后者只证明 JS 设了属性，
        # 前者才证明 CSS 变量覆写真的生效（这才是「没换肤」类 bug 的照妖镜）。
        try:
            problems = []
            pg.goto(BASE + "/#/settings", wait_until="domcontentloaded", timeout=20000)
            pg.wait_for_selector("#themePick .type-check", timeout=20000)
            n_pick = pg.locator("#themePick .type-check").count()
            if n_pick != 3:
                problems.append(f"主题分段控件应有 3 项，实际 {n_pick}")
            pg.locator("#themePick .type-check").nth(2).click()   # 夜间
            pg.wait_for_timeout(250)
            eff = pg.evaluate("document.documentElement.dataset.theme")
            bg = pg.evaluate("getComputedStyle(document.body).backgroundColor")
            if eff != "dark":
                problems.append(f"点「夜间」后 data-theme 应为 dark，实际 {eff!r}")
            if bg != "rgb(32, 29, 24)":
                problems.append(f"夜间底色应为暖灰墨 #201d18，实际 {bg}")
            pg.reload(wait_until="domcontentloaded")
            pg.wait_for_timeout(500)
            eff2 = pg.evaluate("document.documentElement.dataset.theme")
            if eff2 != "dark":
                problems.append(f"刷新后应保持夜间（偏好持久化 + 防闪烁脚本），实际 {eff2!r}")
            pg.wait_for_selector("#themePick .type-check", timeout=20000)
            pg.locator("#themePick .type-check").nth(0).click()   # 跟随系统（无头默认浅色）
            pg.wait_for_timeout(250)
            eff3 = pg.evaluate("document.documentElement.dataset.theme")
            if eff3 != "light":
                problems.append(f"「跟随系统」在无头（浅色）下应回落 light，实际 {eff3!r}")
            record(not problems, "N5 夜间模式（移动）：三态切换 / 暗底生效 / 刷新保持",
                   "；".join(problems) if problems else f"dark → {eff3}，夜间底色 {bg}")
        except Exception as e:
            record(False, "N5 夜间模式（移动）", f"异常：{e}")

        # ---- N4 字号四档（移动端）：不只是变量变，**非设置页的真实文字**也要跟着变
        #
        # 为什么每次都整页 reload：设置页是从别的路由切回来时**重新渲染**的，
        # 直接点分段控件会撞上「节点刚渲染完就被替换」的竞态（Playwright 报
        # element is not stable / detached，偶发假红）。整页加载后文档全新、节点稳定。
        try:
            problems = []

            def open_settings():
                pg.evaluate("location.hash = '#/settings'")
                pg.reload(wait_until="domcontentloaded", timeout=20000)
                pg.wait_for_selector("#fontPick .type-check", timeout=20000)
                pg.wait_for_timeout(400)

            def pick_and_measure(idx, hashes):
                """点第 idx 档 → 逐个切到目标页 → 量可见文字的真实 computed font-size。"""
                open_settings()
                pg.locator("#fontPick .type-check").nth(idx).click(timeout=15000)
                pg.wait_for_timeout(250)
                eff = pg.evaluate("document.documentElement.dataset.fontsize")
                out = {}
                for h in hashes:
                    pg.evaluate("location.hash = %r" % h)
                    pg.wait_for_timeout(600)
                    out[h] = pg.evaluate(FONT_PROBE)
                return eff, out

            open_settings()
            n_font = pg.locator("#fontPick .type-check").count()
            if n_font != 4:
                problems.append(f"字号分段控件应有 4 档，实际 {n_font}")

            pages = ["#/home", "#/all"]
            eff_sm, sm = pick_and_measure(0, pages)     # 小
            eff_xl, xl = pick_and_measure(3, pages)     # 特大
            if eff_sm != "sm":
                problems.append(f"点「小」后 data-fontsize 应为 sm，实际 {eff_sm!r}")
            if eff_xl != "xl":
                problems.append(f"点「特大」后 data-fontsize 应为 xl，实际 {eff_xl!r}")

            ratios = []
            for name, h in (("首页", "#/home"), ("题库", "#/all")):
                a, b = sm[h], xl[h]
                if not a or not b:
                    problems.append(f"{name} 未采到任何可见文字元素")
                    continue
                if b["n"] < 8:
                    problems.append(f"{name} 可见文字元素太少（{b['n']}），采样不可信")
                ratio = b["median"] / a["median"]
                ratios.append(f"{name}中位 {a['median']}→{b['median']}（×{ratio:.2f}）")
                if ratio < 1.4:
                    problems.append(
                        f"{name}小→特大的**真实渲染**字号只放大 {ratio:.2f} 倍"
                        f"（中位数 {a['median']}→{b['median']}）——该页文字没接上缩放")

            # 特大档下整页不得横向溢出（表格/公式区除外，它们各自可滚动）
            ovf = pg.evaluate(
                "document.documentElement.scrollWidth - document.documentElement.clientWidth")
            if ovf > 1:
                problems.append(f"特大档下页面横向溢出 {ovf}px")

            # 复原为「标准」：全站缩放后 xl 会明显改变排版，留着会影响后续用例
            open_settings()
            pg.locator("#fontPick .type-check").nth(1).click(timeout=15000)
            pg.wait_for_timeout(250)

            record(not problems, "N4 字号（移动）：四档切换 + 非设置页真实文字同步缩放",
                   "；".join(problems) if problems else
                   "、".join(ratios) + f"，溢出 {ovf}px")
        except Exception as e:
            record(False, "N4 字号（移动）", f"异常：{e}")

        # ---- G2 每日目标（移动端）：设目标 → 落服务端 → 首页出进度环 → 比例随作答变化
        try:
            problems = []
            # 先把目标设为 1 题 / 0 分钟（便于「1 题即达标」，且比例可精确断言）
            pg.goto(BASE + "/#/settings", wait_until="domcontentloaded", timeout=20000)
            pg.wait_for_selector("#setGoalQ", timeout=20000)
            pg.fill("#setGoalQ", "1")
            pg.fill("#setGoalM", "0")
            pg.click("#setSave")
            pg.wait_for_timeout(900)
            # 目标必须真的落到服务端设置（防「只改 UI 不落盘」）
            _, st_all = http_get("/api/settings")
            if int(st_all.get("daily_goal_questions", -1)) != 1:
                problems.append(f"目标未落盘：daily_goal_questions={st_all.get('daily_goal_questions')!r}")
            pg.goto(BASE + "/#/home", wait_until="domcontentloaded", timeout=20000)
            pg.wait_for_selector(".goal-panel", timeout=20000)
            ring = pg.locator(".goal-panel .goal-ring").count()
            if ring != 1:
                problems.append(f"首页应有 1 个目标进度环，实际 {ring}")
            # 目标=1 题：做完每日一题（E2E 前段已答过）→ 完成度应为 100%（达标态）
            pct0 = pg.evaluate(
                "parseFloat(document.querySelector('.goal-ring text').textContent)")
            sub = pg.locator(".goal-panel .goal-sub").inner_text()
            if "题量" not in sub:
                problems.append(f"目标文案应含「题量 今日/1」，实际 {sub!r}")
            # 设为 0/0（关闭目标）→ 首页不再出现进度环
            pg.goto(BASE + "/#/settings", wait_until="domcontentloaded", timeout=20000)
            pg.wait_for_selector("#setGoalQ", timeout=20000)
            pg.fill("#setGoalQ", "0")
            pg.click("#setSave")
            pg.wait_for_timeout(900)
            pg.goto(BASE + "/#/home", wait_until="domcontentloaded", timeout=20000)
            pg.wait_for_timeout(700)
            off = pg.locator(".goal-panel").count()
            if off != 0:
                problems.append(f"目标全为 0 时首页不应出现进度环，实际 {off} 个")
            record(not problems, "G2 每日目标（移动）：目标落盘 + 进度环渲染 + 归零隐藏",
                   "；".join(problems) if problems else f"完成度 {pct0}% · {sub}")
        except Exception as e:
            record(False, "G2 每日目标（移动）", f"异常：{e}")

        # ---- G6 搜题历史（移动端）：有结果才记录 → 标签出现 → 点击再搜 → 清空
        try:
            problems = []
            pg.goto(BASE + "/#/search", wait_until="domcontentloaded", timeout=20000)
            pg.wait_for_selector("#srQ", timeout=20000)
            # 预先做一次确定有结果的搜索（用题库里必有的关键词）
            pg.fill("#srQ", "的")
            pg.click("#srGo")
            pg.wait_for_timeout(1200)
            # 历史标签应出现
            pg.wait_for_selector("#shWrap .sh-tag", timeout=15000)
            n_tags = pg.locator("#shWrap .sh-tag").count()
            if n_tags < 1:
                problems.append("有结果搜索后应出现历史标签")
            # 点第一个标签 → 应再次发起搜索（结果数文本更新）
            # 不写死等待时长：题库近 3 万条，计数查询偶发 >1.2s，固定 sleep 会让
            # 这条用例假红（还会连带触发「响应回来时视图已卸载」的空指针）。
            # 改为等计数文案真正落定（最多 15s），超时仍算失败。
            pg.locator("#shWrap .sh-tag").first.click()
            try:
                pg.wait_for_function(
                    "() => { const e = document.getElementById('srCount');"
                    " return !!e && !/正在检索/.test(e.textContent); }",
                    timeout=15000)
            except Exception:
                pass
            cnt = (pg.locator("#srCount").inner_text() or "").strip()
            if "找到" not in cnt:
                problems.append(f"点历史标签应触发再搜，实际计数文案 {cnt!r}")
            # 清空
            pg.click("#shClear")
            pg.wait_for_timeout(400)
            gone = pg.locator("#shWrap").count()
            if gone != 0:
                problems.append("点清空后历史标签块应移除")
            record(not problems, "G6 搜题历史（移动）：记录 / 点击再搜 / 清空",
                   "；".join(problems) if problems else f"记录 {n_tags} 条，点击再搜 {cnt!r}")
        except Exception as e:
            record(False, "G6 搜题历史（移动）", f"异常：{e}")

        # ---- G3 题目笔记（移动端）：做题页写笔记 → 落服务端 → 「我的笔记」可见 → 删除
        try:
            problems = []
            step = "进入做题页"
            # 先找一道真题进做题页（组卷 3 题）
            # 注意：直接 goto 会整页重载并再次触发「开门守卫」（未做每日一题弹回首页），
            # 所以统一走页内 hash 切路由，与文件里其它做题流段一致。
            pg.evaluate("location.hash = '#/home'")
            pg.wait_for_selector("#view", timeout=20000)
            pg.evaluate("location.hash = '#/practice'")
            pg.wait_for_selector("#pGo", timeout=20000)
            pg.click("#pGo")
            # 做题页：笔记入口出现（折叠态）
            pg.wait_for_selector("#noteToggle", timeout=20000)
            if pg.locator("#noteToggle").count() != 1:
                problems.append("做题页应有「📝 我的笔记」入口")
            # 展开 → 文本框出现 → 写内容 → 自动保存
            step = "点击 #noteToggle"
            try:
                pg.click("#noteToggle", timeout=15000)
            except Exception as ce:
                diag = pg.evaluate("""() => {
                  const t = document.getElementById('noteToggle');
                  if (!t) return {err: 'no #noteToggle'};
                  const r = t.getBoundingClientRect();
                  const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
                  const top = document.elementFromPoint(cx, cy);
                  const bar = document.getElementById('qBottomBar');
                  const br = bar ? bar.getBoundingClientRect() : null;
                  return {rect: [r.x|0, r.y|0, r.width|0, r.height|0], vh: window.innerHeight,
                          scrollY: window.scrollY|0,
                          topEl: top ? (top.id || top.className || top.tagName) : null,
                          barRect: br ? [br.x|0, br.y|0, br.width|0, br.height|0] : null,
                          barZ: bar ? getComputedStyle(bar).zIndex : null};
                }""")
                raise RuntimeError(f"{ce} | diag={diag}")
            step = "等待 #nbText"
            pg.wait_for_selector("#nbText", timeout=8000)
            step = "填充笔记"
            note_id = pg.evaluate(
                "document.getElementById('noteBox').dataset.doc")
            pg.fill("#nbText", "E2E 记的笔记")
            pg.wait_for_timeout(1500)   # 等防抖保存
            step = "校验落服务端"
            _, n = http_get(f"/api/doc/{note_id}/note")
            if (n.get("content") or "") != "E2E 记的笔记":
                problems.append(f"笔记未落服务端：{n.get('content')!r}")
            # 「我的笔记」集中浏览可见（页内切路由：goto 会整页重载并触发开门守卫弹回首页）
            step = "跳到 #/notes"
            pg.evaluate("location.hash = '#/notes'")
            pg.wait_for_selector(".note-row", timeout=20000)
            rows = pg.locator(".note-row").count()
            if rows < 1:
                problems.append("「我的笔记」应至少有 1 条")
            body = pg.locator(".note-row .nr-body").first.inner_text()
            if "E2E 记的笔记" not in body:
                problems.append(f"笔记正文不匹配：{body!r}")
            # 删除该条 → 服务端也清掉
            step = "点删除"
            pg.locator(".note-row .nr-del").first.click()
            pg.wait_for_timeout(900)
            step = "校验删除"
            _, n2 = http_get(f"/api/doc/{note_id}/note")
            if (n2.get("content") or "") != "":
                problems.append(f"点删除后服务端笔记应清空，实际 {n2.get('content')!r}")
            record(not problems, "G3 题目笔记（移动）：写/落盘/集中浏览/删除",
                   "；".join(problems) if problems else f"题 {note_id}，列表 {rows} 条")
        except Exception as e:
            diag = ""
            try:
                diag = pg.evaluate("""() => JSON.stringify({
                  hash: location.hash,
                  pGo: !!document.getElementById('pGo'),
                  pMsg: (document.getElementById('pMsg') || {}).textContent,
                  toast: (document.getElementById('toast') || {}).textContent,
                  note: !!document.getElementById('noteToggle'),
                  view: ((document.getElementById('view') || {}).innerText || '').slice(0, 120),
                })""")
            except Exception as de:
                diag = f"diag失败:{de}"
            record(False, "G3 题目笔记（移动）",
                   f"异常（{step}）：{e} | diag={diag} | js={js_errors[-3:]}")

        # ---- G4 单手翻题（移动端）：底部操作条 + 滑动翻题
        try:
            problems = []
            step = "进入做题页"
            pg.evaluate("location.hash = '#/home'")
            pg.wait_for_selector("#view", timeout=20000)
            pg.evaluate("location.hash = '#/practice'")
            pg.wait_for_selector("#pGo", timeout=20000)
            pg.click("#pGo")
            step = "等待底栏"
            pg.wait_for_selector("#qBottomBar", timeout=20000)
            pos0 = (pg.locator("#qBottomBar .qb-pos").inner_text() or "").strip()
            if "1 /" not in pos0:
                problems.append(f"底部条应显示进度 1/N，实际 {pos0!r}")
            # 点「下一题」
            step = "点下一题"
            pg.click("#qbNext")
            pg.wait_for_timeout(600)
            pos1 = (pg.locator("#qBottomBar .qb-pos").inner_text() or "").strip()
            if pos0 == pos1:
                problems.append(f"点下一题后进度应变化（{pos0} → {pos1}）")
            # 模拟左滑 → 再进一题
            step = "模拟左滑"
            pg.evaluate("""() => {
              const el = document.getElementById('view');
              const mk = (x,y) => new Touch({identifier: 1, target: el, clientX: x, clientY: y});
              const t0 = mk(320, 400), t1 = mk(200, 402);
              el.dispatchEvent(new TouchEvent('touchstart', {touches: [t0], changedTouches: [t0], bubbles: true}));
              el.dispatchEvent(new TouchEvent('touchend', {touches: [], changedTouches: [t1], bubbles: true}));
            }""")
            pg.wait_for_timeout(600)
            pos2 = (pg.locator("#qBottomBar .qb-pos").inner_text() or "").strip()
            if pos2 == pos1:
                problems.append(f"左滑后进度应前进（{pos1} → {pos2}）")
            record(not problems, "G4 单手翻题（移动）：底部操作条 + 左右滑动",
                   "；".join(problems) if problems else f"{pos0} → {pos1} → {pos2}")
        except Exception as e:
            diag = ""
            try:
                diag = pg.evaluate("""() => JSON.stringify({
                  hash: location.hash,
                  pGo: !!document.getElementById('pGo'),
                  pMsg: (document.getElementById('pMsg') || {}).textContent,
                  toast: (document.getElementById('toast') || {}).textContent,
                  bar: !!document.getElementById('qBottomBar'),
                  view: ((document.getElementById('view') || {}).innerText || '').slice(0, 120),
                })""")
            except Exception as de:
                diag = f"diag失败:{de}"
            record(False, "G4 单手翻题（移动）",
                   f"异常（{step}）：{e} | diag={diag} | js={js_errors[-3:]}")

        # ---- 全路由遍历：零 JS 错误 + 恰好一次入场动画 + 动画时 DOM 已是目标页
        routes = pg.evaluate("Object.keys(ROUTES)")
        print(f"  路由清单（{len(routes)} 个）：{' '.join(routes)}", flush=True)
        pg.goto(BASE + "/#/all", wait_until="domcontentloaded", timeout=15000)
        pg.wait_for_timeout(900)
        for route in routes:
            target = "#/" + route
            js_errors.clear()
            prev_sig = pg.evaluate("window.__sig()")
            pg.evaluate("window.__animLog.length = 0; window.__animAdds = 0")
            pg.evaluate(f"location.hash = {target!r}")
            anim_ok = True
            try:
                pg.wait_for_function("window.__animLog.length >= 1", timeout=20000)
            except Exception:
                anim_ok = False
            pg.wait_for_timeout(700)  # 等渲染收尾与可能多弹的第二次动画
            log = pg.evaluate("window.__animLog.slice()")
            adds = pg.evaluate("window.__animAdds")
            cur_sig = pg.evaluate("window.__sig()")
            body_text = pg.locator("#view").inner_text().strip()

            problems = []
            if not anim_ok:
                problems.append("入场动画未触发")
            elif len(log) != 1:
                problems.append(f"入场动画触发 {len(log)} 次（应恰好 1 次）")
            if adds != 1:
                problems.append(f"page-in 被添加 {adds} 次（应恰好 1 次）")
            if log:
                anim_hash = log[0].split("|", 1)[0]
                if anim_hash != target:
                    problems.append(f"动画触发时 hash={anim_hash}，非目标 {target}")
                if log[0] == prev_sig:
                    problems.append("动画触发时 DOM 仍是上一页（先闪旧页再跳转）")
                if log[0] != cur_sig:
                    pass  # 动画后子区域异步刷新（如卡片页）属正常，不判失败
            if not body_text:
                problems.append("#view 空白")
            if js_errors:
                problems.append("JS 错误：" + "；".join(js_errors[:3]))
            record(not problems, f"路由 {target}",
                   "；".join(problems) if problems
                   else f"动画 1 次，签名 {log[0] if log else '-'}")

        # ---- N4 字号：全路由 × 特大档零横向溢出
        # 全站字号缩放后最容易踩的坑：某个宫格/表格用了 1fr 或固定宽度，
        # 字号放大后把文档撑宽（实测 #/all 的 .hub-grid 在特大档 +46px）。
        # 只测一两个页面盖不住，所以这里把 33 个路由全扫一遍。
        # 注意：每页要等够 800ms 让该页的接口请求落地 —— 否则「请求还在飞就切走」
        # 会触发各页异步回调写已卸载 DOM 的报错，那是另一个问题（见交接文档），
        # 不该由这条用例来背。
        try:
            problems = []
            pg.evaluate("location.hash = '#/settings'")
            pg.reload(wait_until="domcontentloaded", timeout=20000)
            pg.wait_for_selector("#fontPick .type-check", timeout=20000)
            pg.wait_for_timeout(400)
            pg.locator("#fontPick .type-check").nth(3).click(timeout=15000)   # 特大
            pg.wait_for_timeout(250)
            bad = []
            for route in routes:
                pg.evaluate(f"location.hash = '#/{route}'")
                pg.wait_for_timeout(800)
                ovf = pg.evaluate(
                    "document.documentElement.scrollWidth"
                    " - document.documentElement.clientWidth")
                if ovf > 1:
                    bad.append(f"#{route} +{ovf}px")
            if bad:
                problems.append("特大档横向溢出：" + "、".join(bad[:6]))
            # 复原为「标准」
            pg.evaluate("location.hash = '#/settings'")
            pg.reload(wait_until="domcontentloaded", timeout=20000)
            pg.wait_for_selector("#fontPick .type-check", timeout=20000)
            pg.wait_for_timeout(400)
            pg.locator("#fontPick .type-check").nth(1).click(timeout=15000)
            pg.wait_for_timeout(250)
            record(not problems, "N4 字号：全路由 × 特大档零横向溢出",
                   "；".join(problems) if problems
                   else f"{len(routes)} 个路由全部无横向溢出")
        except Exception as e:
            record(False, "N4 字号：全路由 × 特大档零横向溢出", f"异常：{e}")

        # ---- UX-06 小屏：320px 窄屏 × 全路由零横向溢出
        # 细则要求覆盖 320 / 375 / 768 / 1366；无头浏览器只测手机版入口，
        # 这里至少锁死最窄的 320px（最易溢出），更宽视口与桌面端由静态校验器覆盖。
        try:
            problems = []
            pg.set_viewport_size({"width": 320, "height": 720})
            pg.wait_for_timeout(200)
            bad = []
            for route in routes:
                pg.evaluate(f"location.hash = '#/{route}'")
                pg.wait_for_timeout(500)
                ovf = pg.evaluate(
                    "document.documentElement.scrollWidth"
                    " - document.documentElement.clientWidth")
                if ovf > 1:
                    bad.append(f"#{route} +{ovf}px")
            if bad:
                problems.append("320px 横向溢出：" + "、".join(bad[:6]))
            record(not problems, "UX-06 小屏：320px × 全路由零横向溢出",
                   "；".join(problems) if problems
                   else f"{len(routes)} 个路由在 320px 下均无横向溢出")
        except Exception as e:
            record(False, "UX-06 小屏：320px × 全路由零横向溢出", f"异常：{e}")
        finally:
            pg.set_viewport_size({"width": 390, "height": 844})

        # ---- 做题流闭环：组卷 5 题 → 判分/跳过 → 结算数据正确
        try:
            pg.evaluate("location.hash = '#/practice'")
            pg.wait_for_selector("#pGo", timeout=20000)
            pg.locator('.chip[data-n="5"]').click()
            pg.locator("#pGo").click()
            pg.wait_for_selector(".opt", timeout=20000)
            # 题序：判分、跳过、判分、跳过、判分
            acts = ["judge", "skip", "judge", "skip", "judge"]
            ok_n = 0
            for i, act in enumerate(acts):
                if act == "judge":
                    pg.locator(".opt").first.click()
                    pg.wait_for_selector("#nextBtn", timeout=8000)
                    head = pg.locator("#anaBox .analysis b").inner_text()
                    if head.startswith(("✓", "⚑")):
                        ok_n += 1
                    pg.locator("#nextBtn").click()
                    if i < len(acts) - 1:
                        pg.wait_for_selector(".opt:not(.disabled)", timeout=8000)
                else:
                    pg.locator("#skipBtn").click()
                    if i < len(acts) - 1:
                        pg.wait_for_selector(".opt", timeout=8000)
            pg.wait_for_selector(".sum-num", timeout=8000)
            sum_txt = pg.locator(".sum-num").inner_text()
            m = re.match(r"\s*(\d+)\s*/\s*(\d+)", sum_txt)
            body = pg.locator("#view").inner_text()
            rate = round(ok_n / 3 * 100)
            problems = []
            if not m:
                problems.append(f"结算数字格式异常：{sum_txt!r}")
            else:
                if int(m.group(2)) != 3:
                    problems.append(f"计入判分题数应为 3，实际 {m.group(2)}")
                if int(m.group(1)) != ok_n:
                    problems.append(f"答对数应为 {ok_n}，实际 {m.group(1)}")
            if "已跳过 2 题" not in body:
                problems.append("缺少「已跳过 2 题」提示")
            if f"正确率 {rate}%" not in body:
                problems.append(f"正确率应为 {rate}%")
            if js_errors:
                problems.append("JS 错误：" + "；".join(js_errors[:3]))
            record(not problems, "做题流闭环：组卷→判分→跳过→结算",
                   "；".join(problems) if problems
                   else f"结算 {sum_txt.strip()}，跳过 2，正确率 {rate}%")
        except Exception as e:
            record(False, "做题流闭环：组卷→判分→跳过→结算", f"异常：{e}")

        # ---- N1 断点续做（桌面端 app.js）：runPaper 落盘 → route() 强制落盘 → resumeScope 还原
        # 说明：桌面端做题内嵌在 #/paper 的 paperBody 里，而移动端 server 没有
        # /api/kaodian-list；桌面 renderHome 又要 /api/study-time，响应结构也与移动端不同。
        # 所以这里落在一个两端都有的页面（设置页），再用顶层函数 runPaper + 显式 container 驱动，
        # 覆盖的正是 N1 在桌面端的接线：DraftPaper 落盘 / route() 的 leave() / draftAlign 还原。
        try:
            derr = []
            pg2 = browser.new_page(viewport={"width": 1280, "height": 900})
            pg2.add_init_script(INIT_JS)
            pg2.on("pageerror", lambda e: derr.append(str(e)))
            pg2.goto(BASE + "/index.html#/settings", wait_until="domcontentloaded", timeout=20000)
            pg2.wait_for_selector("#remindOn", timeout=30000)

            code, paper = http_post("/api/paper/sequential",
                                    {"module": "", "kaodian": "", "n": 3})
            ids = paper.get("ids") or []
            if code != 200 or len(ids) < 3:
                raise RuntimeError(f"取不到 3 道真题：HTTP {code} ids={ids}")

            # 建草稿 → 答第 1 题（桌面端 .option 走 /api/answer 判分）
            pg2.evaluate(
                "(ids) => runPaper(ids, {container: document.getElementById('view'),"
                " title: '桌面E2E'})", ids)
            pg2.wait_for_selector(".option", timeout=15000)
            n_opt = pg2.locator(".option").count()
            pg2.locator(".option").first.click()
            pg2.wait_for_timeout(3200)     # 等节流窗口 + 尾随补写落盘
            st = http_get("/api/paper-draft/normal")[1].get("draft") or {}
            ans = (st.get("state") or {}).get("answers") or []
            problems = []
            if not st:
                problems.append("桌面端答题后未落草稿")
            elif not (ans and ans[0] and ans[0].get("sel")):
                problems.append(f"草稿里没有第 1 题作答：{ans[:1]}")
            if derr:
                problems.append("JS 错误：" + "；".join(derr[:3]))
            record(not problems, "N1 续做（桌面）：答题后自动落草稿",
                   "；".join(problems) if problems
                   else f"answers[0]={json.dumps(ans[:1], ensure_ascii=False)[:60]}")

            # route() 的 leave()：答第 2 题后**立刻切页**，草稿也必须已落盘
            # （节流窗口内本来不会写，靠 route() → DraftPaper.leave() 强制落）
            pg2.locator("#next").click()
            # 等第 2 题真的渲染出来再点选项：只等固定 200ms 会点到上一题的残留 DOM，
            # 于是 answers[1] 始终为空 —— 实测约 1/5 概率假红（e2e5 就撞上了）。
            try:
                pg2.wait_for_function(
                    "() => { const t = document.querySelector('.paper-runner-top span');"
                    " return !!t && /第\\s*2\\s*\\//.test(t.textContent); }",
                    timeout=8000)
            except Exception:
                pass
            pg2.wait_for_timeout(120)
            pg2.locator(".option").first.click()
            # 等判分落库并重绘（.option.disabled）后再切页，避免网络慢时点完立刻 route
            # 把未写入的 answers[1] 落成空值（旧断言 400ms 固定等待的偶发假红）。
            try:
                pg2.wait_for_selector(".option.disabled", timeout=8000)
            except Exception:
                pass
            pg2.wait_for_timeout(100)
            # 切页触发 hashchange → route() → DraftPaper.leave() 强制落盘。
            # 注意：runPaper 是**内嵌渲染**（把题面塞进 #view），并不改 hash，
            # 此刻 hash 仍是 #/settings；而给 location.hash 赋同一个值不会触发
            # hashchange，route() 也就不会跑。所以必须切到**另一个**真实路由
            # （#/marks 对应 /api/marks，移动 server 有该接口，渲染不会报错）。
            pg2.evaluate("location.hash = '#/marks'")
            pg2.wait_for_timeout(600)
            st2 = http_get("/api/paper-draft/normal")[1].get("draft") or {}
            ans2 = (st2.get("state") or {}).get("answers") or []
            sel2 = (ans2[1] or {}).get("sel") if len(ans2) > 1 else None
            record(bool(sel2) and (st2.get("state") or {}).get("cur") == 1,
                   "N1 续做（桌面）：切页时 route() 强制落盘草稿",
                   f"answers[1].sel={sel2!r} cur={(st2.get('state') or {}).get('cur')}")

            # resumeScope 还原：题号 + 已判题着色（先回到设置页，证明离开做题页后一切正常）
            pg2.evaluate("location.hash = '#/settings'")
            pg2.wait_for_selector("#remindOn", timeout=20000)
            pg2.evaluate(
                "() => runPaper([], {resumeScope: 'normal',"
                " container: document.getElementById('view'), title: '继续'})")
            pg2.wait_for_selector(".option", timeout=15000)
            prog = " ".join(pg2.locator(".paper-runner-top").first.inner_text().split())
            dis = pg2.locator(".option.disabled").count()
            cor = pg2.locator(".option.correct").count()
            # 断点续做应还原到**草稿记录的题号**：本段在切页前答了 Q1+Q2，
            # 草稿 cur=1，所以恢复后停在「第 2 / 3 题」而非第 1 题（不要照抄移动段）。
            exp_q = int((st2.get("state") or {}).get("cur") or 0) + 1
            problems = []
            if f"第 {exp_q} / 3 题" not in prog:
                problems.append(f"未还原到草稿记录的第 {exp_q} 题：{prog!r}")
            if dis != n_opt:
                problems.append(f"已答题选项应全部置灰：disabled={dis} opt={n_opt}")
            if cor != 1:
                problems.append(f"应高亮 1 个正确选项：correct={cor}")
            record(not problems, "N1 续做（桌面）：resumeScope 还原题号与已答态",
                   "；".join(problems) if problems else f"{prog} · 选项 {n_opt} 个")

            pg2.close()
            http_post("/api/paper-draft/clear", {"scope": "normal"})
        except Exception as e:
            record(False, "N1 续做（桌面）：整体流程", f"异常：{e}")

        # ---- N5 夜间模式（桌面端）：同一套共享块在 app.js 里也要生效（含 CSS 变量覆写）
        try:
            problems = []
            step = "桌面设置页"
            pg3 = browser.new_page(viewport={"width": 1280, "height": 900})
            pg3.add_init_script(INIT_JS)
            pg3.goto(BASE + "/index.html#/settings", wait_until="domcontentloaded", timeout=20000)
            pg3.wait_for_selector("#themePick .type-check", timeout=30000)
            n3 = pg3.locator("#themePick .type-check").count()
            if n3 != 3:
                problems.append(f"主题分段控件应有 3 项，实际 {n3}")
            pg3.locator("#themePick .type-check").nth(2).click()   # 夜间
            pg3.wait_for_timeout(250)
            eff = pg3.evaluate("document.documentElement.dataset.theme")
            bg = pg3.evaluate("getComputedStyle(document.body).backgroundColor")
            if eff != "dark":
                problems.append(f"点「夜间」后 data-theme 应为 dark，实际 {eff!r}")
            if bg != "rgb(32, 29, 24)":
                problems.append(f"夜间底色应为暖灰墨 #201d18，实际 {bg}")
            pg3.locator("#themePick .type-check").nth(0).click()   # 跟随系统（无头默认浅色）
            pg3.wait_for_timeout(250)
            eff2 = pg3.evaluate("document.documentElement.dataset.theme")
            bg2 = pg3.evaluate("getComputedStyle(document.body).backgroundColor")
            if eff2 != "light":
                problems.append(f"「跟随系统」在无头（浅色）下应回落 light，实际 {eff2!r}")
            if bg2 == bg:
                problems.append("浅色与夜间底色相同 —— CSS 变量覆写没生效")
            record(not problems, "N5 夜间模式（桌面）：三态切换 / 暗底生效",
                   "；".join(problems) if problems else f"dark({bg}) → {eff2}({bg2})")

            # N4 字号（桌面）：同一套共享块，非设置页的真实文字同样要跟着缩放
            # （与移动端同因：整页 reload 后再点，避开设置页重渲染的点击竞态）
            problems = []

            def d_open_settings():
                pg3.evaluate("location.hash = '#/settings'")
                pg3.reload(wait_until="domcontentloaded", timeout=20000)
                pg3.wait_for_selector("#fontPick .type-check", timeout=20000)
                pg3.wait_for_timeout(400)

            def d_pick_and_measure(idx, hashes):
                d_open_settings()
                pg3.locator("#fontPick .type-check").nth(idx).click(timeout=15000)
                pg3.wait_for_timeout(250)
                eff = pg3.evaluate("document.documentElement.dataset.fontsize")
                out = {}
                for h in hashes:
                    pg3.evaluate("location.hash = %r" % h)
                    pg3.wait_for_timeout(800)      # 桌面首页异步渲染 + .rise 入场
                    out[h] = pg3.evaluate(FONT_PROBE)
                return eff, out

            d_eff_sm, d_sm_map = d_pick_and_measure(0, ["#/home"])
            d_eff_xl, d_xl_map = d_pick_and_measure(3, ["#/home"])
            d_sm, d_xl = d_sm_map["#/home"], d_xl_map["#/home"]

            if d_eff_sm != "sm":
                problems.append(f"桌面端点「小」后 data-fontsize 应为 sm，实际 {d_eff_sm!r}")
            if d_eff_xl != "xl":
                problems.append(f"桌面端点「特大」后 data-fontsize 应为 xl，实际 {d_eff_xl!r}")
            if not d_sm or not d_xl:
                problems.append("桌面端首页未采到可见文字元素")
                d_ratio = 1.0
            else:
                if d_xl["n"] < 8:
                    problems.append(f"桌面端首页可见文字元素太少（{d_xl['n']}），采样不可信")
                d_ratio = d_xl["median"] / d_sm["median"]
                if d_ratio < 1.4:
                    problems.append(
                        f"桌面端首页真实渲染字号只放大 {d_ratio:.2f} 倍"
                        f"（中位数 {d_sm['median']}→{d_xl['median']}）——该页文字没接上缩放")
            # 复原为「标准」
            d_open_settings()
            pg3.locator("#fontPick .type-check").nth(1).click(timeout=15000)
            pg3.wait_for_timeout(250)

            record(not problems, "N4 字号（桌面）：四档切换 + 首页真实文字同步缩放",
                   "；".join(problems) if problems else
                   f"首页中位 {d_sm['median']}→{d_xl['median']}（×{d_ratio:.2f}）")

            # G2 每日目标（桌面）：目标生效 → 首页进度环 → 归零隐藏
            problems = []
            pg3.evaluate("location.hash = '#/settings'")
            pg3.wait_for_selector("#goalQ", timeout=20000)
            pg3.fill("#goalQ", "1")
            pg3.fill("#goalM", "0")
            pg3.click("#save")
            pg3.wait_for_timeout(900)
            pg3.evaluate("location.hash = '#/home'")
            # 首页为异步渲染，且面板带 .rise 入场动画（初始 opacity:0）——
            # 这里只要求元素进 DOM（attached），再切回浅色态后读数量。
            try:
                pg3.wait_for_selector(".goal-panel", state="attached", timeout=20000)
            except Exception:
                pass
            pg3.wait_for_timeout(700)
            d_ring = pg3.locator(".goal-panel .goal-ring").count()
            if d_ring != 1:
                problems.append(f"桌面首页应有 1 个目标进度环，实际 {d_ring}")
            pg3.evaluate("location.hash = '#/settings'")
            pg3.wait_for_selector("#goalQ", timeout=20000)
            pg3.fill("#goalQ", "0")
            pg3.fill("#goalM", "0")
            pg3.click("#save")
            pg3.wait_for_timeout(900)
            pg3.evaluate("location.hash = '#/home'")
            pg3.wait_for_timeout(900)
            d_off = pg3.locator(".goal-panel").count()
            if d_off != 0:
                problems.append(f"桌面端目标全 0 时不应出现进度环，实际 {d_off} 个")
            record(not problems, "G2 每日目标（桌面）：进度环渲染 + 归零隐藏",
                   "；".join(problems) if problems else "目标生效并可按 0 关闭")

            # G6 搜题历史（桌面）：有结果才记录 → 标签出现 → 点击再搜 → 清空
            problems = []
            pg3.evaluate("location.hash = '#/search'")
            pg3.wait_for_selector("#q", timeout=20000)
            pg3.fill("#q", "的")
            pg3.click("#go")
            # 题库涨到 7 万题后，计数查询明显变慢（实测「增长」5.3s），
            # 固定 sleep 会让这条用例假红。与移动端同口径：等文案落定再断言。
            try:
                pg3.wait_for_function(
                    "() => { const e = document.getElementById('rcount');"
                    " return !!e && !/正在检索/.test(e.textContent); }",
                    timeout=30000)
            except Exception:
                pass
            try:
                pg3.wait_for_selector("#shWrap .sh-tag", timeout=15000)
            except Exception:
                problems.append("桌面端有结果搜索后应出现历史标签")
            d_tags = pg3.locator("#shWrap .sh-tag").count()
            if d_tags < 1 and not problems:
                problems.append("历史标签数为 0")
            pg3.locator("#shWrap .sh-tag").first.click()
            # 同移动端：等计数文案落定，不写死 sleep（题库大，计数查询偶发变慢）
            try:
                pg3.wait_for_function(
                    "() => { const e = document.getElementById('rcount');"
                    " return !!e && !/正在检索/.test(e.textContent); }",
                    timeout=15000)
            except Exception:
                pass
            d_cnt = (pg3.locator("#rcount").inner_text() or "").strip()
            if "找到" not in d_cnt:
                problems.append(f"桌面端点历史标签应触发再搜，实际 {d_cnt!r}")
            pg3.click("#shClear")
            pg3.wait_for_timeout(400)
            d_gone = pg3.locator("#shWrap").count()
            if d_gone != 0:
                problems.append("桌面端点清空后历史标签块应移除")
            record(not problems, "G6 搜题历史（桌面）：记录 / 点击再搜 / 清空",
                   "；".join(problems) if problems else f"记录 {d_tags} 条，再搜 {d_cnt!r}")

            # G3 题目笔记（桌面）：底稿页写笔记 → 落服务端 → 「我的笔记」可见
            problems = []
            step = "桌面 G3 打开题目"
            pg3.evaluate("location.hash = '#/search'")
            pg3.wait_for_selector("#q", timeout=20000)
            pg3.fill("#q", "的")
            pg3.click("#go")
            pg3.wait_for_timeout(1200)
            pg3.locator(".doc-item").first.click()
            pg3.wait_for_selector(".doc-header", timeout=20000)
            # 切到底稿 tab（笔记入口在那里）
            pg3.evaluate("location.hash = location.hash.replace(/(#\\/doc\\/\\d+).*/, '$1/didao')")
            pg3.wait_for_selector("#noteBox", timeout=20000)
            d_doc = pg3.evaluate("document.getElementById('noteBox').dataset.doc")
            pg3.fill("#nbText", "桌面端笔记")
            pg3.wait_for_timeout(1500)
            _, dn = http_get(f"/api/doc/{d_doc}/note")
            if (dn.get("content") or "") != "桌面端笔记":
                problems.append(f"桌面笔记未落服务端：{dn.get('content')!r}")
            pg3.evaluate("location.hash = '#/notes'")
            pg3.wait_for_selector(".note-row", timeout=20000)
            d_rows = pg3.locator(".note-row").count()
            if d_rows < 1:
                problems.append("桌面「我的笔记」应至少有 1 条")
            record(not problems, "G3 题目笔记（桌面）：写/落盘/集中浏览",
                   "；".join(problems) if problems else f"题 {d_doc}，列表 {d_rows} 条")

            # G4 单手翻题（桌面）：桌面 #/paper 页依赖 /api/kaodian-list（移动 server 没有），
            # 因此与 N1 一样用顶层 runPaper + 显式 container 驱动，只验证滑动翻题的接线。
            problems = []
            step = "桌面 G4 组卷"
            code, paper = http_post("/api/paper/sequential",
                                    {"module": "", "kaodian": "", "n": 3})
            ids = paper.get("ids") or []
            if code != 200 or len(ids) < 3:
                problems.append(f"取不到 3 道真题：HTTP {code} ids={ids}")
            else:
                pg3.evaluate(
                    "(ids) => runPaper(ids, {container: document.getElementById('view'),"
                    " title: 'G4桌面'})", ids)
                pg3.wait_for_selector("#next", timeout=15000)
                top0 = (pg3.locator(".paper-runner-top").first.inner_text() or "").strip()
                if "第 1 /" not in top0:
                    problems.append(f"桌面首题应显示「第 1 / N 题」，实际 {top0!r}")
                # 左滑（桌面也走 SwipePaging，挂在 container 上）→ 前进一题
                step = "桌面 G4 左滑"
                pg3.evaluate("""() => {
                  const el = document.getElementById('view');
                  const mk = (x,y) => new Touch({identifier: 1, target: el, clientX: x, clientY: y});
                  const t0 = mk(320, 400), t1 = mk(200, 402);
                  el.dispatchEvent(new TouchEvent('touchstart', {touches: [t0], changedTouches: [t0], bubbles: true}));
                  el.dispatchEvent(new TouchEvent('touchend', {touches: [], changedTouches: [t1], bubbles: true}));
                }""")
                pg3.wait_for_timeout(700)
                top1 = (pg3.locator(".paper-runner-top").first.inner_text() or "").strip()
                if top0 == top1:
                    problems.append(f"桌面端左滑后题号应前进（{top0} → {top1}）")
                record(not problems, "G4 单手翻题（桌面）：滑动翻题",
                       "；".join(problems) if problems else f"{top0} → {top1}")
            pg3.close()
        except Exception as e:
            record(False, "N5 夜间模式（桌面）", f"异常（{step}）：{e}")

        # ---- A11Y-01：点击式列表项改用原生 <a>/<button> 后，键盘可聚焦 + Enter 激活。
        #      语义与外观的静态保证由 tools/check_a11y_rows.mjs 长期守着；
        #      这里只证明「浏览器里真的 Tab 得到、Enter 真的触发一次」。
        A11Y_D_NAME = "A11Y-01 桌面：搜题结果/首页统计卡为原生 <a> 且 Enter 可激活"
        try:
            problems = []
            step = "A11Y-01 桌面"
            pa = browser.new_page(viewport={"width": 1280, "height": 900})
            pa.add_init_script(INIT_JS)
            pa.goto(BASE + "/index.html#/search", wait_until="domcontentloaded", timeout=30000)
            step = "A11Y-01 桌面·等搜索框 #q"
            pa.wait_for_selector("#q", timeout=30000)
            pa.fill("#q", "的")
            pa.click("#go")
            step = "A11Y-01 桌面·等搜索结果 #list .doc-item"
            pa.wait_for_selector("#list .doc-item", timeout=30000)
            tag = pa.eval_on_selector("#list .doc-item", "e => e.tagName")
            href = pa.eval_on_selector("#list .doc-item", "e => e.getAttribute('href') || ''")
            did = pa.eval_on_selector("#list .doc-item", "e => e.dataset.id")
            if tag != "A" or href != f"#/doc/{did}":
                problems.append(f"搜题结果应为 <a href='#/doc/{did}'>，实际 <{tag} href={href!r}>")
            else:
                pa.locator("#list .doc-item").first.focus()
                pa.keyboard.press("Enter")
                step = "A11Y-01 桌面·Enter 后等详情 .doc-header"
                pa.wait_for_selector(".doc-header", timeout=30000)
                if pa.evaluate("location.hash") != f"#/doc/{did}":
                    problems.append(f"Enter 应进入 #/doc/{did}，实际 {pa.evaluate('location.hash')}")
                pa.wait_for_timeout(300)
            pa.evaluate("location.hash = '#/overview'")
            step = "A11Y-01 桌面·等首页统计卡 .stat-card.link"
            pa.wait_for_selector(".stat-card.link", timeout=30000)
            cards = pa.eval_on_selector_all(
                ".stat-card.link",
                "els => els.map(e => e.tagName + '|' + (e.getAttribute('href') || ''))")
            if not cards or not all(x.startswith("A|#/") for x in cards):
                problems.append(f"首页可点统计卡应为 <a href>，实际 {cards}")
            record(not problems, A11Y_D_NAME,
                   "；".join(problems) if problems else
                   f"搜题首行 → #/doc/{did}，统计卡 {len(cards)} 张")
            pa.close()
        except Exception as e:
            record(False, A11Y_D_NAME, f"异常（{step}）：{e}")

        A11Y_M_NAME = "A11Y-01 移动：搜题结果/掌握度行为原生 <button> 且 Enter 可激活"
        try:
            problems = []
            step = "A11Y-01 移动搜题"
            pb = browser.new_page(viewport={"width": 390, "height": 844})
            pb.add_init_script(INIT_JS)
            pb.goto(BASE + "/m/#/search", wait_until="domcontentloaded", timeout=20000)
            pb.wait_for_selector("#srQ", timeout=20000)
            pb.fill("#srQ", "的")
            pb.click("#srGo")
            pb.wait_for_selector("#srList .sr-item", timeout=20000)
            tag = pb.eval_on_selector("#srList .sr-item",
                                      "e => e.tagName + ':' + e.getAttribute('type')")
            if tag != "BUTTON:button":
                problems.append(f"搜题结果应为 <button type=button>，实际 {tag}")
            else:
                pb.locator("#srList .sr-item").first.press("Enter")
                try:
                    pb.wait_for_function(
                        "document.getElementById('mTitle').textContent === '做题中'",
                        timeout=10000)
                except Exception:
                    problems.append("搜题行 Enter 未进入做题视图")
            # 掌握度行（大库聚合较慢；取不到数据就只记录「无数据」）
            step = "A11Y-01 移动掌握度"
            pb.evaluate("location.hash = '#/home'")
            pb.wait_for_timeout(400)
            pb.goto(BASE + "/m/#/mastery", wait_until="domcontentloaded", timeout=20000)
            try:
                pb.wait_for_selector(".mst-row", timeout=25000)
            except Exception:
                pass
            mst_n = pb.locator(".mst-row").count()
            if mst_n:
                mst = pb.eval_on_selector_all(
                    ".mst-row",
                    "els => els.slice(0, 5).map(e => e.tagName + ':' + (e.getAttribute('type') || ''))")
                if not all(t == "BUTTON:button" for t in mst):
                    problems.append(f"掌握度行应为 <button>，实际 {mst}")
            record(not problems, A11Y_M_NAME,
                   "；".join(problems) if problems else
                   f"搜题首行 Enter → 做题中；掌握度 {mst_n} 行"
                   + ("" if mst_n else "（无数据，跳过）"))
            pb.close()
        except Exception as e:
            record(False, A11Y_M_NAME, f"异常（{step}）：{e}")

        # ---- PAGE-02：设置分区导航由「单行横滚 + 隐藏滚动条」改为换行后，
        #      320px 与特大字号下六个分区必须全部可见、不横滚、不超过两行。
        PAGE02_NAME = "PAGE-02 移动设置分区导航：320px/特大字号下 6 个分区全可见且不横滚"
        try:
            problems = []
            step = "PAGE-02 设置分区"
            pd = browser.new_page(viewport={"width": 320, "height": 720})
            pd.add_init_script(INIT_JS)
            for fs_idx, fs_name in ((1, "常规"), (3, "特大")):
                # 设置页重渲染会替换节点，先整页 reload 再点分段控件
                pd.goto(BASE + "/m/#/settings", wait_until="domcontentloaded", timeout=20000)
                pd.wait_for_selector("#fontPick .type-check", timeout=30000)
                pd.locator("#fontPick .type-check").nth(fs_idx).click(timeout=15000)
                pd.wait_for_timeout(400)
                m = pd.evaluate("""() => {
                  const idx = document.querySelector('.m-index');
                  const btns = [...document.querySelectorAll('.si-btn')];
                  const vw = window.innerWidth;
                  return {
                    n: btns.length,
                    rows: new Set(btns.map(b => Math.round(b.getBoundingClientRect().top))).size,
                    overflow: idx ? Math.round(idx.scrollWidth - idx.clientWidth) : -1,
                    clipped: btns.filter(b => {
                      const r = b.getBoundingClientRect();
                      return r.left < -0.5 || r.right > vw + 0.5 || r.width < 12;
                    }).map(b => b.textContent.trim()),
                  };
                }""")
                if m["n"] != 6 or m["overflow"] > 1 or m["rows"] > 2 or m["clipped"]:
                    problems.append(f"{fs_name}字号：{m}")
            # 点最后一个分区仍准确定位（标题不被吸顶栏遮住）
            step = "PAGE-02 定位"
            pd.locator(".si-btn").last.click()
            pd.wait_for_timeout(900)
            pos = pd.evaluate("""() => {
              const b = document.querySelectorAll('.si-btn')[5];
              const sec = document.getElementById(b.dataset.sec);
              const head = document.getElementById('mhead');
              const hh = head ? head.getBoundingClientRect().height : 0;
              const r = sec.getBoundingClientRect();
              return {sec: b.dataset.sec, top: Math.round(r.top), headH: Math.round(hh)};
            }""")
            if pos["top"] < pos["headH"] - 4:
                problems.append(f"点「数据清空」后标题被吸顶栏遮住：{pos}")
            record(not problems, PAGE02_NAME,
                   "；".join(problems) if problems else
                   f"6 个分区 ≤2 行、零横滚；末项定位 top={pos['top']}（吸顶 {pos['headH']}）")
            pd.close()
        except Exception as e:
            record(False, PAGE02_NAME, f"异常（{step}）：{e}")

        # ---- CHIP-HEAT：移动组卷页「模块」chip 的选中态不得被正确率热力色覆盖。
        #      旧实现把 heatCls 刷在 chip 自身 class 上，与 .chip.on 同为 (0,2,0)
        #      优先级且热力规则在后 —— 已练过的模块（判断推理 / 常识判断）永远显示成
        #      红色，看着像"取消不掉的选中"。现在背景只表示选中态，正确率走热力圆点。
        CHIP_NAME = "CHIP-HEAT 移动组卷：模块 chip 选中态唯一，热力色不冒充选中"
        try:
            problems = []
            pc = browser.new_page(viewport={"width": 390, "height": 844})
            pc.add_init_script(INIT_JS)
            # 组卷页在开门守卫的锁定名单里：先把 dskip 置成今天，直接进页面
            pc.add_init_script("""
              (function () {
                var d = new Date();
                var s = d.getFullYear() + '-' +
                        String(d.getMonth() + 1).padStart(2, '0') + '-' +
                        String(d.getDate()).padStart(2, '0');
                try { localStorage.setItem('g:dskip', JSON.stringify(s)); } catch (e) {}
              })();
            """)
            pc.goto(BASE + "/m/#/paper", wait_until="domcontentloaded", timeout=20000)
            pc.wait_for_selector("#pMods .chip", timeout=20000)

            CHIP_PROBE = """() => {
              const chips = [...document.querySelectorAll('#pMods .chip')];
              const bg = c => getComputedStyle(c).backgroundColor;
              const on = chips.filter(c => c.classList.contains('on'));
              const off = chips.filter(c => !c.classList.contains('on'));
              const onBg = [...new Set(on.map(bg))];
              return {
                n: chips.length, onN: on.length, onBg: onBg,
                leaked: off.filter(c => onBg.includes(bg(c)))
                           .map(c => c.textContent.trim()),
                dots: chips.filter(c => c.querySelector('.heat-dot')).length,
              };
            }"""

            m = pc.evaluate(CHIP_PROBE)
            if m["n"] < 6:
                problems.append(f"模块 chip 数量异常：{m}")
            if m["onN"] != 1:
                problems.append(f"默认应恰好 1 个 chip 选中，实际 {m['onN']}")
            if m["leaked"]:
                problems.append(f"未选中的 chip 与选中色同色（热力色冒充选中）：{m['leaked']}")
            if m["dots"] < 1:
                problems.append("没有任何模块 chip 带热力圆点（正确率提示丢失）")

            # 切到另一个模块后，选中态必须唯一转移
            pc.click('#pMods .chip[data-m="资料分析"]')
            pc.wait_for_timeout(400)
            m2 = pc.evaluate(CHIP_PROBE)
            if m2["onN"] != 1 or m2["leaked"]:
                problems.append(f"切换模块后选中态不唯一：{m2}")

            record(not problems, CHIP_NAME,
                   "；".join(problems) if problems
                   else f"{m['n']} 个 chip，选中唯一（{m['onBg']}），热力圆点 {m['dots']} 个")
            pc.close()
        except Exception as e:
            record(False, CHIP_NAME, f"异常：{e}")

        # ---- HOME-CTA：双端首页唯一主操作，按草稿/到期错题/仅到期词卡/推荐/空题库取第一项
        HOME_CTA_NAME = "HOME-CTA 双端首页主操作：五态优先级、文案与首屏位置"
        try:
            problems = []
            step = "HOME-CTA 准备"
            code, base_stats = http_get("/api/stats")
            if code != 200:
                raise RuntimeError(f"/api/stats HTTP {code}")
            cst, base_stime = http_get("/api/study-time")
            cpl, base_plan = http_get("/api/study-plan")
            if cst != 200 or cpl != 200:
                raise RuntimeError(f"/api/study-time {cst} / /api/study-plan {cpl}")
            states = [
                ("draft",
                 [{"scope": "normal", "title": "状态测试卷", "total": 15, "answered": 7,
                   "left": 8, "cur": 7, "updated": 1}],
                 {"review_due": 6, "card_due": 4, "doc_counts": {"真题": 10}},
                 "继续练习 · 第 8/15 题"),
                ("review", [], {"review_due": 6, "card_due": 4, "doc_counts": {"真题": 10}},
                 "开始复习 · 6 道到期题"),
                ("cards", [], {"review_due": 0, "card_due": 4, "doc_counts": {"真题": 10}},
                 "开始记忆 · 4 张到期词卡"),
                ("recommend", [], {"review_due": 0, "card_due": 0, "doc_counts": {"真题": 10}},
                 "开始推荐练习 · 15 题"),
                ("import", [], {"review_due": 0, "card_due": 0, "doc_counts": {}},
                 "导入题库"),
            ]

            def mock_json(p, pattern, obj):
                def handler(route):
                    route.fulfill(status=200, content_type="application/json",
                                  body=json.dumps(obj, ensure_ascii=False))
                p.route(pattern, handler)

            for label, viewport, url in (
                ("移动", {"width": 390, "height": 844}, BASE + "/m/#/home"),
                ("桌面", {"width": 1440, "height": 900}, BASE + "/index.html#/home"),
            ):
                for kind, drafts, over, want in states:
                    step = f"HOME-CTA {label} {kind}"
                    pcx = browser.new_page(viewport=viewport)
                    pcx.add_init_script(INIT_JS)
                    stats = dict(base_stats)
                    stats.update(over)
                    mock_json(pcx, "**/api/stats", stats)
                    mock_json(pcx, "**/api/paper-drafts", {"items": drafts})
                    mock_json(pcx, "**/api/study-plan", base_plan)
                    mock_json(pcx, "**/api/study-time", base_stime)
                    mock_json(pcx, "**/api/settings", {})
                    try:
                        pcx.goto(url, wait_until="domcontentloaded", timeout=30000)
                        pcx.wait_for_selector("#homeCtaBtn", timeout=30000)
                        got = " ".join(pcx.locator("#homeCtaBtn").inner_text().split())
                        if got != want:
                            problems.append(f"{label}/{kind} 主按钮应为 {want!r}，实际 {got!r}")
                        if pcx.locator("#homeCta").count() != 1:
                            problems.append(f"{label}/{kind} 缺少唯一主操作卡片")
                        pos = pcx.evaluate("""() => {
                          const c = document.getElementById('homeCta');
                          const t = document.querySelector('.goal-panel, .study-home-stats, .study-home-columns');
                          const b = document.getElementById('homeCtaBtn');
                          if (!c || !t || !b) return null;
                          const cr = c.getBoundingClientRect(), tr = t.getBoundingClientRect();
                          const br = b.getBoundingClientRect();
                          return {cta: Math.round(cr.top), rest: Math.round(tr.top),
                                  btnTop: Math.round(br.top), btnBottom: Math.round(br.bottom),
                                  vh: innerHeight, w: Math.round(br.width)};
                        }""")
                        if not pos:
                            problems.append(f"{label}/{kind} 缺少主操作/今日进度节点")
                        else:
                            if pos["cta"] >= pos["rest"]:
                                problems.append(f"{label}/{kind} 主操作未在今日进度/工具之前：{pos}")
                            if not (pos["btnTop"] >= 0 and pos["btnBottom"] <= pos["vh"] and pos["w"] > 20):
                                problems.append(f"{label}/{kind} 主按钮不在首屏可见区：{pos}")
                    finally:
                        pcx.close()

            # 主操作点击：到期错题一键进入队列；到期词卡进入词卡今日到期；空库进入导入；推荐组卷请求 15 题
            step = "HOME-CTA 点击行为（移动）"
            code, paper = http_post("/api/paper/sequential", {"module": "", "kaodian": "", "n": 3})
            ids = paper.get("ids") or []
            if code != 200 or len(ids) < 3:
                raise RuntimeError(f"取不到 3 道真题：HTTP {code} ids={ids}")
            pc2 = browser.new_page(viewport={"width": 390, "height": 844})
            pc2.add_init_script(INIT_JS)
            s_rev = dict(base_stats)
            s_rev.update({"review_due": 3, "card_due": 0, "doc_counts": {"真题": 10}})
            mock_json(pc2, "**/api/stats", s_rev)
            mock_json(pc2, "**/api/paper-drafts", {"items": []})
            mock_json(pc2, "**/api/study-plan", base_plan)
            mock_json(pc2, "**/api/settings", {})
            mock_json(pc2, "**/api/reviews", {"items": [
                {"id": i, "title": f"到期题{i}", "kaodian": "判断推理", "module": "判断推理",
                 "stage": 1} for i in ids]})
            try:
                pc2.goto(BASE + "/m/#/home", wait_until="domcontentloaded", timeout=30000)
                pc2.wait_for_selector("#homeCtaBtn", timeout=30000)
                if "开始复习 · 3 道到期题" not in pc2.locator("#homeCtaBtn").inner_text():
                    problems.append("到期错题主按钮文案不符，无法验证点击")
                pc2.locator("#homeCtaBtn").click()
                pc2.wait_for_selector(".opt", timeout=20000)
                title = pc2.locator("#mTitle").inner_text()
                if "今日复习（3）" not in title:
                    problems.append(f"到期错题主操作未进入复习队列：标题 {title!r}")
            finally:
                pc2.close()

            pc3 = browser.new_page(viewport={"width": 390, "height": 844})
            pc3.add_init_script(INIT_JS)
            s_cards = dict(base_stats)
            s_cards.update({"review_due": 0, "card_due": 4, "doc_counts": {"真题": 10}})
            mock_json(pc3, "**/api/stats", s_cards)
            mock_json(pc3, "**/api/paper-drafts", {"items": []})
            mock_json(pc3, "**/api/study-plan", base_plan)
            mock_json(pc3, "**/api/settings", {})
            try:
                pc3.goto(BASE + "/m/#/home", wait_until="domcontentloaded", timeout=30000)
                pc3.wait_for_selector("#homeCtaBtn", timeout=30000)
                pc3.locator("#homeCtaBtn").click()
                pc3.wait_for_function("location.hash === '#/cards'", timeout=8000)
                pc3.wait_for_selector("#cardBody", timeout=20000)
                if pc3.locator("#homeCtaBtn").count():
                    problems.append("到期词卡主操作跳转后仍残留首页按钮")
            finally:
                pc3.close()

            pc4 = browser.new_page(viewport={"width": 390, "height": 844})
            pc4.add_init_script(INIT_JS)
            s_empty = dict(base_stats)
            s_empty.update({"review_due": 0, "card_due": 0, "doc_counts": {}})
            mock_json(pc4, "**/api/stats", s_empty)
            mock_json(pc4, "**/api/paper-drafts", {"items": []})
            mock_json(pc4, "**/api/study-plan", base_plan)
            mock_json(pc4, "**/api/settings", {})
            try:
                pc4.goto(BASE + "/m/#/home", wait_until="domcontentloaded", timeout=30000)
                pc4.wait_for_selector("#homeCtaBtn", timeout=30000)
                if pc4.locator("#homeCtaBtn").inner_text().strip() != "导入题库":
                    problems.append("空题库主按钮文案不是「导入题库」")
                pc4.locator("#homeCtaBtn").click()
                pc4.wait_for_function("location.hash === '#/import'", timeout=8000)
            finally:
                pc4.close()

            pc5 = browser.new_page(viewport={"width": 390, "height": 844})
            pc5.add_init_script(INIT_JS)
            s_rec = dict(base_stats)
            s_rec.update({"review_due": 0, "card_due": 0, "doc_counts": {"真题": 10}})
            mock_json(pc5, "**/api/stats", s_rec)
            mock_json(pc5, "**/api/paper-drafts", {"items": []})
            mock_json(pc5, "**/api/study-plan", base_plan)
            mock_json(pc5, "**/api/settings", {})
            mock_json(pc5, "**/api/paper/adaptive", {"ids": ids, "requested": 15})
            try:
                pc5.goto(BASE + "/m/#/home", wait_until="domcontentloaded", timeout=30000)
                pc5.wait_for_selector("#homeCtaBtn", timeout=30000)
                with pc5.expect_request(
                        lambda r: "/api/paper/adaptive" in r.url and r.method == "POST") as reqi:
                    pc5.locator("#homeCtaBtn").click()
                payload = json.loads(reqi.value.post_data or "{}")
                if payload.get("n") != 15:
                    problems.append(f"推荐练习请求题量应为 15，实际 {payload}")
                pc5.wait_for_selector(".opt", timeout=20000)
            finally:
                pc5.close()

            # 每日热身「今天跳过」：卡片消失并写当天偏好
            step = "WARMUP-SKIP"
            pw = browser.new_page(viewport={"width": 390, "height": 844})
            pw.add_init_script(INIT_JS)
            s_zero = dict(base_stats)
            s_zero.update({"today_answers": 0, "today_graded": 0,
                           "review_due": 0, "card_due": 0, "doc_counts": {"真题": 10}})
            mock_json(pw, "**/api/stats", s_zero)
            mock_json(pw, "**/api/paper-drafts", {"items": []})
            mock_json(pw, "**/api/study-plan", base_plan)
            mock_json(pw, "**/api/settings", {})
            try:
                pw.goto(BASE + "/m/#/home", wait_until="domcontentloaded", timeout=30000)
                pw.wait_for_selector("#dailySkip", timeout=30000)
                pw.locator("#dailySkip").click()
                pw.wait_for_timeout(300)
                gone = pw.locator("#dailyCard").count() == 0
                today = time.strftime("%Y-%m-%d")
                mark = pw.evaluate("Pref.get('dskip', '')")
                if not gone or mark != today:
                    problems.append(f"跳过每日一题未生效：卡片消失={gone}，dskip={mark!r}")
            finally:
                pw.close()

            record(not problems, HOME_CTA_NAME,
                   "；".join(problems[:4]) if problems else
                   "移动 390×844 / 桌面 1440×900 五态文案与顺序一致；点击进入对应任务；跳过热身生效")
        except Exception as e:
            record(False, HOME_CTA_NAME, f"异常（{step}）：{e}")

        # ---- PRACTICE-CENTER：手机练习中心首屏快速练习/真题套卷、自定义组卷与无结果提示
        PRACTICE_NAME = "PRACTICE-CENTER 手机练习中心：首屏快速练习/真题套卷 + 自定义组卷"
        try:
            problems = []
            step = "PRACTICE-CENTER 打开"
            pp = browser.new_page(viewport={"width": 390, "height": 844})
            pp.add_init_script(INIT_JS)
            pp.goto(BASE + "/m/#/training", wait_until="domcontentloaded", timeout=30000)
            pp.wait_for_selector("#quickGo", timeout=30000)
            pp.wait_for_timeout(400)
            layout = pp.evaluate("""() => {
              const box = id => { const e = document.getElementById(id); return e ? e.getBoundingClientRect() : null; };
              const q = box('quickGo'), e = box('examQuickGo');
              const h1 = document.querySelector('.page-title');
              const hr = h1 ? h1.getBoundingClientRect() : null;
              const head = document.querySelector('.study-page-head');
              const btn = document.getElementById('quickGo');
              return {
                vh: innerHeight, q: q && {t: Math.round(q.top), b: Math.round(q.bottom), w: Math.round(q.width)},
                e: e && {t: Math.round(e.top), b: Math.round(e.bottom), w: Math.round(e.width)},
                title: document.getElementById('mTitle').textContent,
                h1: h1 ? {w: Math.round(hr.width), h: Math.round(hr.height),
                          pos: head ? getComputedStyle(head).position : 'none'} : null,
                quickTxt: (document.getElementById('quickPractice') || {}).innerText || '',
                primary: btn ? getComputedStyle(btn).backgroundColor : '',
                overflow: Math.round(document.documentElement.scrollWidth - innerWidth),
              };
            }""")
            if not layout["q"] or not layout["e"]:
                problems.append(f"缺少快速练习/真题套卷入口：{layout}")
            else:
                if layout["q"]["b"] > layout["vh"] or layout["e"]["b"] > layout["vh"]:
                    problems.append(f"390px 首屏看不到两个入口：{layout}")
                if layout["q"]["w"] < 30 or layout["e"]["w"] < 30:
                    problems.append(f"入口按钮宽度异常：{layout}")
            if "智能 · 全部模块 · 10 题 · 不限时" not in layout["quickTxt"]:
                problems.append("快速练习未显示默认参数说明")
            if layout["title"] != "练习中心":
                problems.append(f"顶栏页名应为练习中心，实际 {layout['title']!r}")
            if not layout["h1"] or layout["h1"]["pos"] != "absolute" or layout["h1"]["w"] > 2:
                problems.append(f"正文 h1 应仅对读屏保留（sr-only），实际 {layout['h1']}")
            if layout["overflow"] > 1:
                problems.append(f"练习中心出现横向滚动：{layout['overflow']}px")

            # 快速练习：复用 /api/paper/adaptive，默认 {module:'', n:10}，生成后直接进题
            step = "PRACTICE-CENTER 快速练习"
            with pp.expect_request(
                    lambda r: "/api/paper/adaptive" in r.url and r.method == "POST") as reqi:
                pp.locator("#quickGo").click()
            payload = json.loads(reqi.value.post_data or "{}")
            if payload.get("module") != "" or payload.get("n") != 10 or payload.get("kaodian", "") != "":
                problems.append(f"快速练习请求参数不是默认值：{payload}")
            pp.wait_for_selector(".opt", timeout=20000)
            if "快速练习" not in pp.locator("#mTitle").inner_text():
                problems.append(f"快速练习未直接进入做题：{pp.locator('#mTitle').inner_text()!r}")

            # 自定义组卷：控件收进折叠、考点/模块/题量可提交
            step = "PRACTICE-CENTER 自定义组卷"
            pp.evaluate("route()")
            pp.wait_for_selector("#quickGo", timeout=20000)
            pp.locator("#customPaperFold summary").click()
            pp.wait_for_timeout(300)
            if pp.locator("#pGo").count() != 1:
                problems.append("自定义组卷缺少开始组卷按钮")
            for sel in ("#pModes .chip", "#pMods .chip", "#pKaodian", "[data-n]", "#pMins .chip"):
                if pp.locator(sel).count() < 1:
                    problems.append(f"自定义组卷缺少控件 {sel}")
            pp.locator('#pMods .chip[data-m="资料分析"]').click()
            pp.locator('[data-n="5"]').click()
            pp.fill("#pKaodian", "增长量")
            with pp.expect_request(
                    lambda r: "/api/paper/adaptive" in r.url and r.method == "POST") as reqi2:
                pp.locator("#pGo").click()
            p2 = json.loads(reqi2.value.post_data or "{}")
            if p2.get("module") != "资料分析" or p2.get("n") != 5 or p2.get("kaodian") != "增长量":
                problems.append(f"自定义组卷参数未按选择提交：{p2}")
            pp.wait_for_timeout(1200)

            # 无结果：保留已选条件并给出调整提示
            step = "PRACTICE-CENTER 无结果"
            pp.evaluate("route()")
            pp.wait_for_selector("#quickGo", timeout=20000)
            pp.locator("#customPaperFold summary").click()
            pp.wait_for_timeout(250)
            pp.locator('#pMods .chip[data-m="资料分析"]').click()
            pp.route("**/api/paper/adaptive", lambda r: r.fulfill(
                status=200, content_type="application/json",
                body=json.dumps({"ids": [], "requested": 10, "strict_pool": 0})))
            try:
                pp.locator("#pGo").click()
                pp.wait_for_timeout(700)
                msg = pp.locator("#pMsg").inner_text()
                still_on = pp.eval_on_selector(
                    '#pMods .chip[data-m="资料分析"]', "e => e.classList.contains('on')")
                btn_ok = not pp.locator("#pGo").is_disabled()
                if "调整" not in msg or "模块" not in msg or "题量" not in msg:
                    problems.append(f"无结果提示未要求调整模块/题量：{msg!r}")
                if not still_on:
                    problems.append("无结果后已选模块条件丢失")
                if not btn_ok:
                    problems.append("无结果后组卷按钮未恢复可点")
            finally:
                pp.unroute("**/api/paper/adaptive")

            # 真题套卷入口：展开既有套卷选择并聚焦搜索框
            step = "PRACTICE-CENTER 真题套卷"
            pp.evaluate("route()")
            pp.wait_for_selector("#examQuickGo", timeout=20000)
            pp.locator("#examQuickGo").click()
            pp.wait_for_timeout(300)
            exam_state = pp.evaluate("""() => {
              const f = document.getElementById('examFold');
              const q = document.getElementById('examQuery');
              return {open: !!(f && f.open), focus: document.activeElement && document.activeElement.id,
                      hasSearch: !!q, hasSel: !!document.getElementById('examSel')};
            }""")
            if not exam_state["open"] or not exam_state["hasSearch"] or not exam_state["hasSel"]:
                problems.append(f"真题套卷入口未展开套卷选择/搜索：{exam_state}")
            if exam_state["focus"] != "examQuery":
                problems.append(f"真题套卷入口未聚焦搜索框：{exam_state}")
            pp.close()

            # 320px + 特大字号：允许纵向展开，按钮可触达且无横向滚动
            step = "PRACTICE-CENTER 320px/特大字号"
            p320 = browser.new_page(viewport={"width": 320, "height": 720})
            p320.add_init_script(INIT_JS)
            p320.goto(BASE + "/m/#/training", wait_until="domcontentloaded", timeout=30000)
            p320.wait_for_selector("#quickGo", timeout=30000)
            for fs in ("md", "xl"):
                p320.evaluate("(v) => FontSize.set(v)", fs)
                p320.wait_for_timeout(300)
                m = p320.evaluate("""() => {
                  const q = document.getElementById('quickGo').getBoundingClientRect();
                  const e = document.getElementById('examQuickGo').getBoundingClientRect();
                  return {sw: Math.round(document.documentElement.scrollWidth),
                          iw: innerWidth,
                          q: {l: Math.round(q.left), r: Math.round(q.right), w: Math.round(q.width), h: Math.round(q.height)},
                          e: {l: Math.round(e.left), r: Math.round(e.right), w: Math.round(e.width), h: Math.round(e.height)}};
                }""")
                if m["sw"] > m["iw"] + 1:
                    problems.append(f"320px/{fs} 出现横向滚动：{m}")
                for k in ("q", "e"):
                    b = m[k]
                    if b["l"] < -0.5 or b["r"] > 320.5 or b["w"] < 20 or b["h"] < 20:
                        problems.append(f"320px/{fs} {k} 按钮不可触达：{m}")
            p320.close()
            record(not problems, PRACTICE_NAME,
                   "；".join(problems[:4]) if problems else
                   "390×844 首屏双入口可见；快速练习默认参数一致；自定义/无结果/真题套卷/320px 特大字号通过")
        except Exception as e:
            record(False, PRACTICE_NAME, f"异常（{step}）：{e}")

        # ---- REVIEW-CENTER：双端复习巩固今日到期队列、去重、空态与失败重试
        REVIEW_NAME = "REVIEW-CENTER 双端复习巩固：今日到期三类队列、去重、空态与失败重试"
        try:
            problems = []
            step = "REVIEW-CENTER 准备"
            today = time.strftime("%Y-%m-%d")
            rv_items = [{"id": 1, "title": "到期题A", "kaodian": "判断推理", "module": "判断推理", "stage": 1},
                        {"id": 2, "title": "到期题B", "kaodian": "资料分析", "module": "资料分析", "stage": 2}]
            cd_items = [{"id": 100 + i, "stem": f"词卡{i}"} for i in range(4)]
            weak_obj = {"items": [{"id": 1, "point_name": "归纳不全", "reason": "缺要点", "miss_count": 1, "stage": 1}],
                        "summary": {"total": 3, "due": 1, "repeated": 0}}

            def mock_review(p, rv, cd, weak, fail_reviews=False):
                if fail_reviews:
                    p.route("**/api/reviews", lambda r: r.fulfill(
                        status=500, content_type="application/json",
                        body=json.dumps({"detail": "mock 失败"})))
                else:
                    mock_json(p, "**/api/reviews", rv)
                mock_json(p, "**/api/due-cards", cd)
                def weak_handler(route):
                    route.fulfill(status=200, content_type="application/json",
                                  body=json.dumps(weak, ensure_ascii=False))
                p.route(re.compile(r".*/api/essay/weak.*"), weak_handler)

            for label, viewport, url in (
                ("移动", {"width": 390, "height": 844}, BASE + "/m/#/review-center"),
                ("桌面", {"width": 1440, "height": 900}, BASE + "/index.html#/review-center"),
            ):
                # 有到期任务：数量与入口正确，目录去重
                step = f"REVIEW-CENTER {label} 有到期"
                pr = browser.new_page(viewport=viewport)
                pr.add_init_script(INIT_JS)
                mock_review(pr, {"items": rv_items}, {"items": cd_items}, weak_obj)
                try:
                    pr.goto(url, wait_until="domcontentloaded", timeout=30000)
                    pr.wait_for_selector(".due-queues", timeout=30000)
                    info = pr.evaluate("""() => ({
                      nums: [...document.querySelectorAll('.due-queue-num')].map(e => e.textContent.trim()),
                      labels: [...document.querySelectorAll('.due-queue-label')].map(e => e.textContent.trim()),
                      hrefs: [...document.querySelectorAll('.due-queue')].map(e => e.getAttribute('href')),
                      cards: [...document.querySelectorAll('.study-feature h3, .study-feature b')].map(e => e.textContent.trim()),
                      title: document.getElementById('mTitle') ? document.getElementById('mTitle').textContent : '',
                      h1: (() => { const h = document.querySelector('.page-title');
                        const head = document.querySelector('.study-page-head');
                        if (!h) return null; const r = h.getBoundingClientRect();
                        return {w: Math.round(r.width), pos: head ? getComputedStyle(head).position : 'none'}; })(),
                      text: document.getElementById('view').innerText,
                    })""")
                    if info["nums"] != ["2", "4", "1"]:
                        problems.append(f"{label} 到期数量应为 [2,4,1]，实际 {info['nums']}")
                    if info["hrefs"] != ["#/review", "#/cards", "#/review/weak"]:
                        problems.append(f"{label} 队列入口不对：{info['hrefs']}")
                    if not all(x in info["text"] for x in ("错题本", "掌握度", "收藏", "笔记")):
                        problems.append(f"{label} 下方缺少错题本/掌握度/收藏/笔记")
                    if "今日复习" in info["cards"] or "辨析卡" in info["cards"]:
                        problems.append(f"{label} 复习目录仍存在重复入口：{info['cards']}")
                    if label == "移动":
                        if info["title"] != "复习巩固":
                            problems.append(f"移动复习中心顶栏页名应为复习巩固，实际 {info['title']!r}")
                        if not info["h1"] or info["h1"]["pos"] != "absolute" or info["h1"]["w"] > 2:
                            problems.append(f"移动复习中心正文 h1 应仅读屏保留：{info['h1']}")
                finally:
                    pr.close()

                # 全部完成 / 暂无到期
                for mode, marker, want in (("done", today, "今日复习已完成"),
                                           ("none", "", "今天没有到期任务")):
                    step = f"REVIEW-CENTER {label} {mode}"
                    pe = browser.new_page(viewport=viewport)
                    pe.add_init_script(INIT_JS)
                    if marker:
                        pe.add_init_script(
                            "try{localStorage.setItem('g:review_done_day', JSON.stringify("
                            + json.dumps(marker) + "));}catch(e){}")
                    mock_review(pe, {"items": []}, {"items": []},
                                {"items": [], "summary": {"total": 0, "due": 0, "repeated": 0}})
                    try:
                        pe.goto(url, wait_until="domcontentloaded", timeout=30000)
                        pe.wait_for_selector(".due-queues", timeout=30000)
                        txt = pe.locator("#view").inner_text()
                        if want not in txt:
                            problems.append(f"{label}/{mode} 未显示「{want}」")
                    finally:
                        pe.close()

                # 加载失败 → 保留重试入口
                step = f"REVIEW-CENTER {label} 失败重试"
                pf = browser.new_page(viewport=viewport)
                pf.add_init_script(INIT_JS)
                mock_review(pf, {"items": rv_items}, {"items": cd_items}, weak_obj, fail_reviews=True)
                try:
                    pf.goto(url, wait_until="domcontentloaded", timeout=30000)
                    retry = "#rvCenterRetry"
                    pf.wait_for_selector(retry, timeout=30000)
                    pf.unroute("**/api/reviews")
                    mock_json(pf, "**/api/reviews", {"items": rv_items})
                    pf.locator(retry).click()
                    pf.wait_for_selector(".due-queues", timeout=30000)
                    nums = pf.eval_on_selector_all(
                        ".due-queue-num", "els => els.map(e => e.textContent.trim())")
                    if nums != ["2", "4", "1"]:
                        problems.append(f"{label} 重试后数量仍不对：{nums}")
                finally:
                    pf.close()

            # 真实接口一致性 + 返回后刷新请求
            step = "REVIEW-CENTER 真实数量与刷新"
            c1, real_rv = http_get("/api/reviews")
            c2, real_cd = http_get("/api/due-cards")
            c3, real_wk = http_get("/api/essay/weak?due_only=1&limit=1")
            if not (c1 == c2 == c3 == 200):
                raise RuntimeError(f"真实到期接口异常：{c1}/{c2}/{c3}")
            real_nums = [str(len(real_rv.get("items") or [])),
                         str(len(real_cd.get("items") or [])),
                         str((real_wk.get("summary") or {}).get("due", 0))]
            reqs = {"n": 0}
            prr = browser.new_page(viewport={"width": 390, "height": 844})
            prr.add_init_script(INIT_JS)
            def _count_route(route):
                reqs["n"] += 1
                route.continue_()
            prr.route("**/api/reviews", _count_route)
            try:
                prr.goto(BASE + "/m/#/review-center", wait_until="domcontentloaded", timeout=30000)
                prr.wait_for_selector(".due-queues", timeout=30000)
                got_nums = prr.eval_on_selector_all(
                    ".due-queue-num", "els => els.map(e => e.textContent.trim())")
                if got_nums != real_nums:
                    problems.append(f"展示数量与真实队列不一致：页面 {got_nums} vs 接口 {real_nums}")
                before = reqs["n"]
                prr.evaluate("location.hash = '#/home'")
                prr.wait_for_timeout(300)
                prr.evaluate("location.hash = '#/review-center'")
                prr.wait_for_selector(".due-queues", timeout=30000)
                if reqs["n"] <= before:
                    problems.append("返回复习页未重新请求队列数量")
            finally:
                prr.close()
            record(not problems, REVIEW_NAME,
                   "；".join(problems[:4]) if problems else
                   f"双端三类数量/入口/去重/空态/重试通过；真实数量 {real_nums} 一致，返回后刷新")
        except Exception as e:
            record(False, REVIEW_NAME, f"异常（{step}）：{e}")

        # ---- HINT-FOCUS：速记条仅首次进入答题场景出现，可键盘关闭并恢复焦点；游客条避让
        HINT_NAME = "HINT-FOCUS 速记条入答题场景 + 关闭焦点恢复 + 游客条避让"
        try:
            problems = []
            step = "HINT-FOCUS 准备"
            code, paper = http_post("/api/paper/sequential", {"module": "", "kaodian": "", "n": 1})
            ids = paper.get("ids") or []
            if code != 200 or not ids:
                raise RuntimeError(f"取不到 1 道真题：HTTP {code}")
            ph = browser.new_page(viewport={"width": 390, "height": 844})
            ph.add_init_script(INIT_JS)
            ph.route("**/api/auth/me", lambda r: r.fulfill(
                status=200, content_type="application/json",
                body=json.dumps({"isGuest": True, "uid": 0, "username": ""})))
            try:
                ph.goto(BASE + "/m/#/home", wait_until="domcontentloaded", timeout=30000)
                ph.wait_for_selector(".study-home", timeout=30000)
                home_hint = ph.locator(".hint-bar").count()
                if home_hint != 0:
                    problems.append("首页不应出现操作速记条（应首次进入答题场景才显示）")
                gb = ph.evaluate("""() => {
                  const g = document.getElementById('guestBar');
                  const a = g && g.querySelector('a[href="#/login"]');
                  return {hidden: !g || g.hidden, text: g ? g.innerText : '', link: !!a};
                }""")
                if gb["hidden"] or not gb["link"] or "游客" not in gb["text"]:
                    problems.append(f"游客提示条缺少身份/登录入口：{gb}")

                ph.evaluate("(ids) => runPaper(ids, {title: '速记测试'})", ids)
                ph.wait_for_selector(".opt", timeout=20000)
                ph.wait_for_selector(".hint-bar", timeout=5000)
                ph.wait_for_timeout(400)   # 等 pageIn 动画结束（transform 会暂时改变 fixed 参照）
                hb = ph.evaluate("""() => {
                  const c = document.getElementById('hintClose');
                  const g = document.getElementById('guestBar');
                  const q = document.getElementById('qBottomBar');
                  const h = document.querySelector('.hint-bar');
                  const rect = e => e ? e.getBoundingClientRect() : null;
                  const gr = rect(g), qr = rect(q), hr = rect(h);
                  return {tag: c ? c.tagName : '', aria: c ? c.getAttribute('aria-label') : '',
                          gb: gr && Math.round(gr.bottom), qt: qr && Math.round(qr.top),
                          ht: hr && Math.round(hr.top),
                          focusable: c ? c.tabIndex : -1};
                }""")
                if hb["tag"] != "BUTTON" or not hb["aria"] or hb["focusable"] < 0:
                    problems.append(f"速记条关闭按钮应为可聚焦 button 并带 aria-label：{hb}")
                if hb["qt"] is not None and hb["gb"] is not None and hb["gb"] > hb["qt"] + 0.5:
                    problems.append(f"游客提示条与答题操作条重叠：{hb}")
                if hb["ht"] is not None and hb["gb"] is not None and hb["gb"] > hb["ht"] + 0.5:
                    problems.append(f"游客提示条与速记条重叠：{hb}")
                ph.locator("#hintClose").focus()
                ph.keyboard.press("Enter")
                ph.wait_for_timeout(300)
                after = ph.evaluate("""() => ({
                  bars: document.querySelectorAll('.hint-bar').length,
                  on: document.body.classList.contains('hint-on'),
                  seen: Pref.get('hintseen', ''),
                  active: document.activeElement && document.activeElement.id,
                })""")
                if after["bars"] != 0 or after["on"]:
                    problems.append(f"键盘关闭速记条失败：{after}")
                if after["seen"] != today:
                    problems.append(f"关闭速记条未记录当天 hintseen：{after}")
                if after["active"] != "view":
                    problems.append(f"关闭速记条后焦点应回到主内容 #view，实际 {after['active']!r}")
            finally:
                ph.close()
            record(not problems, HINT_NAME,
                   "；".join(problems[:4]) if problems else
                   "首页不显示速记条；答题场景出现；原生按钮 Enter 可关且焦点回 #view；游客条避让")
        except Exception as e:
            record(False, HINT_NAME, f"异常（{step}）：{e}")

        # ---- ENC-001：入口 HTML 带 UTF-8 BOM 时，Chromium 会把 BOM 当文本节点，
        #      doctype 失效并退回 BackCompat（CSS 选择器/盒模型随之异常）。
        #      桌面 `/` 用临时静态服务器（带 charset=utf-8，与 FastAPI StaticFiles 一致），
        #      移动 `/m/` 直接走 goshor_server。
        RENDER_NAME = "ENC-001 入口渲染模式：桌面 / 与移动 /m/ 均为 CSS1Compat + html doctype"
        desktop_srv = None
        try:
            class _StaticHandler(http.server.SimpleHTTPRequestHandler):
                def __init__(self, *a, **kw):
                    super().__init__(*a, directory=str(WEB_DIR), **kw)

                def guess_type(self, path):
                    ctype = super().guess_type(path)
                    if ctype.startswith("text/") or path.endswith(".js"):
                        return ctype + "; charset=utf-8"
                    return ctype

                def log_message(self, *a):
                    pass

            desktop_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _StaticHandler)
            threading.Thread(target=desktop_srv.serve_forever, daemon=True).start()
            desk_base = f"http://127.0.0.1:{desktop_srv.server_address[1]}"
            RENDER_PROBE = ("() => ({compat: document.compatMode,"
                            " doctype: document.doctype ? document.doctype.name : null})")
            problems = []
            for label, url in (("桌面 /", desk_base + "/"), ("移动 /m/", BASE + "/m/")):
                rp = browser.new_page(viewport={"width": 390, "height": 844})
                try:
                    if label == "桌面 /":
                        # 桌面页只验文档解析模式，拦掉非文档请求避免静态服务器上的 API 噪声
                        rp.route("**/*", lambda route: route.continue_()
                                 if route.request.resource_type == "document" else route.abort())
                    rp.goto(url, wait_until="domcontentloaded", timeout=20000)
                    m = rp.evaluate(RENDER_PROBE)
                    if m.get("compat") != "CSS1Compat" or m.get("doctype") != "html":
                        problems.append(f"{label} 渲染模式异常：{m}")
                finally:
                    rp.close()
            record(not problems, RENDER_NAME,
                   "；".join(problems) if problems
                   else "桌面 / 与移动 /m/ 均为 CSS1Compat，doctype=html")
        except Exception as e:
            record(False, RENDER_NAME, f"异常：{e}")
        finally:
            if desktop_srv is not None:
                desktop_srv.shutdown()
                desktop_srv.server_close()

        # ---- ENC-002：旧版本壳缓存存在时，新 SW 激活后应清理旧缓存，
        #      且页面样式/脚本仍从当前版本正常加载（不被旧缓存毒化）。
        OLD_NAME = "ENC-002 旧缓存升级：旧版本壳缓存被清理，CSS/JS 正常加载"
        octx = None
        try:
            octx = browser.new_context(viewport={"width": 390, "height": 844})
            op = octx.new_page()
            op.goto(BASE + "/offline.html", wait_until="domcontentloaded", timeout=20000)
            op.evaluate("""async () => {
              const c = await caches.open('goshore-20261124-sl23-shell');
              await c.put('/m/m.css', new Response('body{display:none!important}',
                {headers: {'Content-Type': 'text/css'}}));
              await c.put('/m/m.js', new Response('window.__OLD_CACHE_HIT__=true;',
                {headers: {'Content-Type': 'application/javascript'}}));
            }""")
            op.goto(BASE + "/m/#/home", wait_until="domcontentloaded", timeout=30000)
            sw = op.evaluate("() => navigator.serviceWorker.ready.then(r => r.active && r.active.scriptURL)")
            op.wait_for_function(
                "async () => !(await caches.keys()).some(k => k.includes('20261124-sl23'))",
                timeout=30000)
            keys = op.evaluate("() => caches.keys()")
            cur_ver = re.search(r'const VERSION = "goshore-([^"]+)"',
                                (WEB_DIR / "sw.js").read_text(encoding="utf-8")).group(1)
            res = op.evaluate("""async (ver) => {
              const css = await fetch('/m/m.css?v=' + ver);
              const js = await fetch('/m/m.js?v=' + ver);
              return {cssStatus: css.status, jsStatus: js.status,
                      sheets: document.styleSheets.length,
                      oldHit: !!window.__OLD_CACHE_HIT__};
            }""", cur_ver)
            problems = []
            if not sw or not sw.endswith("/sw.js"):
                problems.append(f"SW 未激活：{sw}")
            if any("20261124-sl23" in k for k in keys):
                problems.append(f"旧缓存未清理：{keys}")
            if res.get("cssStatus") != 200 or res.get("jsStatus") != 200:
                problems.append(f"CSS/JS 加载异常：{res}")
            if res.get("sheets", 0) < 1 or res.get("oldHit"):
                problems.append(f"样式未生效或命中旧 JS：{res}")
            record(not problems, OLD_NAME,
                   "；".join(problems) if problems
                   else f"旧缓存已清理，当前缓存 {keys}，CSS/JS 200，样式表 {res.get('sheets')} 个")
        except Exception as e:
            record(False, OLD_NAME, f"异常：{e}")
        finally:
            if octx is not None:
                octx.close()

        # ---- EXAM-P0：双目标选择 / 卷目筛选 / 政治理论模板入口（T01/T02/T06/T12 子集）
        TARGET_NAME = "EXAM-P0 双目标：首页目标条与切换、卷目筛选、模板入口与实际卷一致"
        try:
            problems = []
            errs = []

            def watch(page):
                page.on("pageerror", lambda e: errs.append(str(e)))

            # 1) 接口冒烟：默认沿用事业单位 C 类，目录筛选与模板/原卷元数据齐全
            code, cur = http_get("/api/settings")
            if code != 200 or (cur.get("exam_targets") or {}).get("primary") != "shiye_c":
                http_post("/api/settings", {"exam_targets": {
                    "primary": "shiye_c", "secondary": "",
                    "papers": {"shiye_c": "c"}, "years": {"shiye_c": "2026"}}})
            code, cat = http_get("/api/exam-targets")
            if code != 200 or not (cat.get("catalog") or {}).get("targets"):
                problems.append(f"/api/exam-targets 异常：HTTP {code}")
            code, ex = http_get("/api/exams?target=guokao&year=2026&paper=city&limit=5")
            ex_items = ex.get("items") or []
            if code != 200 or not ex_items:
                problems.append(f"/api/exams 筛选无结果：HTTP {code}")
            else:
                it = ex_items[0]
                if it.get("paper") != "city" or it.get("year") != "2026" or it.get("c", 0) < 100:
                    problems.append(f"卷目元数据异常：{ {k: it.get(k) for k in ('year','paper','c','status')} }")
                code, ep = http_post("/api/exam-paper", {"exam": it["exam"]})
                if (code != 200 or ep.get("origin") != "paper" or ep.get("paper") != "city"
                        or ep.get("minutes") != 120 or len(ep.get("ids") or []) < 100):
                    problems.append(f"原卷来源/元数据异常：HTTP {code} origin={ep.get('origin')} min={ep.get('minutes')}")
            code, exq = http_get("/api/exams?q=" + urllib.parse.quote("区考") + "&limit=10")
            q_items = exq.get("items") or []
            if code != 200 or not q_items or any(i.get("target") != "neimenggu" for i in q_items):
                problems.append(f"区考别名映射异常：HTTP {code} n={len(q_items)}")
            code, tpl = http_post("/api/exam-template", {
                "target": "guokao", "paper": "city", "year": "2027"})
            tparts = {p["module"]: p for p in (tpl.get("parts") or [])}
            if (code != 200 or not tpl.get("ok") or tpl.get("origin") != "mock"
                    or tpl.get("verified") is not False or "待公布" not in (tpl.get("note") or "")
                    or "政治理论" not in tparts or tparts["政治理论"]["avail"] <= 0):
                problems.append(f"模板接口/政治理论拆分异常：HTTP {code} ok={tpl.get('ok')} "
                                f"verified={tpl.get('verified')} parts={list(tparts)}")

            # 2) 桌面首页：目标条在主 CTA 上方，双目标选择并持久化
            pd = browser.new_page(viewport={"width": 1440, "height": 900})
            watch(pd)
            pd.add_init_script(INIT_JS)
            pd.goto(BASE + "/index.html#/home", wait_until="domcontentloaded", timeout=30000)
            pd.wait_for_selector("#targetSwitch", timeout=20000)
            bar0 = pd.locator("#targetBar").inner_text()
            if "主攻" not in bar0:
                problems.append(f"桌面首页目标条缺失：{bar0!r}")
            above = pd.evaluate("""() => {
              const t = document.getElementById('targetBar'), c = document.getElementById('homeCta');
              return !!(t && c && t.getBoundingClientRect().top <= c.getBoundingClientRect().top);
            }""")
            if not above:
                problems.append("桌面目标条不在主 CTA 上方")
            pd.locator("#targetSwitch").click()
            pd.wait_for_selector("#targetModal", timeout=4000)
            pd.select_option("#tgPrimary", "neimenggu")
            pd.select_option("#tgPaper", "county")
            pd.select_option("#tgSecondary", "guokao")
            pd.wait_for_selector("#tgSecWrap:not([hidden])", timeout=3000)
            pd.select_option("#tgSecondaryPaper", "city")
            pd.fill("#tgYear", "2026")
            pd.locator("#tgSave").click()
            pd.wait_for_function("!document.querySelector('#targetModal')", timeout=6000)
            pd.wait_for_function(
                "document.querySelector('#targetBar') && document.querySelector('#targetBar').textContent.includes('内蒙古')",
                timeout=8000)
            bar1 = pd.locator("#targetBar").inner_text()
            if "内蒙古" not in bar1 or "国考" not in bar1:
                problems.append(f"桌面双目标保存后展示异常：{bar1!r}")
            code, saved = http_get("/api/settings")
            et = saved.get("exam_targets") or {}
            if et.get("primary") != "neimenggu" or et.get("secondary") != "guokao":
                problems.append(f"桌面目标未持久化：{et}")

            # 3) 桌面练习中心：目标筛选默认跟随主攻，可按年度/卷别筛出正确卷别与模板按钮
            pd.evaluate("location.hash = '#/paper'")
            pd.wait_for_selector("#catTarget", timeout=20000)
            if pd.input_value("#catTarget") != "neimenggu":
                problems.append(f"桌面卷目筛选未跟随主攻目标：{pd.input_value('#catTarget')}")
            pd.select_option("#catTarget", "guokao")
            pd.wait_for_timeout(200)
            pd.select_option("#catYear", "2026")
            pd.select_option("#catPaper", "city")
            pd.wait_for_function(
                "() => { const m = document.getElementById('examMsg');"
                " const o = [...document.querySelectorAll('#examSel option')];"
                " return !!m && m.textContent.includes('2026 年')"
                " && o.length === 1 && o[0].textContent.includes('2026年国家公务员'); }",
                timeout=10000)
            pd.evaluate("""() => {
              const s = document.getElementById('examSel');
              const o = [...s.options].find(x => x.textContent.includes('地市级'));
              if (o) { s.value = o.value; s.dispatchEvent(new Event('change')); }
            }""")
            meta = pd.locator("#examMeta").inner_text()
            if "2026 年" not in meta or "国考" not in meta or not ("市地" in meta or "地市" in meta) or "回忆版" not in meta:
                problems.append(f"桌面卷目预览元数据异常：{meta!r}")
            tpl_text = pd.locator("#tplRow").inner_text()
            if "国考" not in tpl_text or "市地" not in tpl_text:
                problems.append(f"桌面模板按钮未按目标/卷别动态展示：{tpl_text!r}")
            pd.locator("#catClear").click()
            pd.wait_for_timeout(300)
            if pd.input_value("#catTarget") != "" or pd.input_value("#catYear") != "":
                problems.append("桌面清除筛选未清空目标/年度")
            pd.close()

            # 4) 手机首页 + 练习中心：目标行在顶栏下方，切换后首屏确认目标，实际卷与预览一致
            pm = browser.new_page(viewport={"width": 390, "height": 844})
            watch(pm)
            pm.add_init_script(INIT_JS)
            pm.goto(BASE + "/m/#/home", wait_until="domcontentloaded", timeout=30000)
            pm.wait_for_selector("#targetSwitch", timeout=20000)
            mline = pm.locator("#targetBar").inner_text()
            if "主攻" not in mline or "内蒙古" not in mline:
                problems.append(f"手机首页目标行异常：{mline!r}")
            mabove = pm.evaluate("""() => {
              const t = document.getElementById('targetBar'), c = document.getElementById('homeCta');
              return !!(t && c && t.getBoundingClientRect().top <= c.getBoundingClientRect().top);
            }""")
            if not mabove:
                problems.append("手机目标行不在主 CTA 上方")
            pm.locator("#targetSwitch").click()
            pm.wait_for_selector("#targetModal", timeout=4000)
            pm.select_option("#tgPrimary", "guokao")
            pm.select_option("#tgPaper", "city")
            pm.select_option("#tgSecondary", "")
            pm.locator("#tgSave").click()
            pm.wait_for_function("!document.querySelector('#targetModal')", timeout=6000)
            pm.wait_for_function(
                "document.querySelector('#targetBar') && document.querySelector('#targetBar').textContent.includes('国考')",
                timeout=8000)
            mline2 = pm.locator("#targetBar").inner_text()
            if "国考" not in mline2 or "市地" not in mline2:
                problems.append(f"手机切换目标后展示异常：{mline2!r}")

            pm.evaluate("location.hash = '#/training'")
            pm.wait_for_selector("#quickDesc", timeout=20000)
            pm.wait_for_function(
                "document.querySelector('#quickDesc') && document.querySelector('#quickDesc').textContent.includes('国考')",
                timeout=8000)
            qdesc = pm.locator("#quickDesc").inner_text()
            if "市地" not in qdesc:
                problems.append(f"手机练习中心首屏未确认目标：{qdesc!r}")
            pm.locator("#examFold summary").click()
            pm.wait_for_selector("#mCatTarget", timeout=8000)
            if pm.input_value("#mCatTarget") != "guokao":
                problems.append(f"手机卷目筛选未跟随目标：{pm.input_value('#mCatTarget')}")
            pm.wait_for_timeout(200)
            pm.select_option("#mCatYear", "2026")
            pm.select_option("#mCatPaper", "city")
            pm.wait_for_function(
                "() => { const m = document.getElementById('examMsg');"
                " const o = [...document.querySelectorAll('#examSel option')];"
                " return !!m && m.textContent.includes('2026 年')"
                " && o.length === 1 && o[0].textContent.includes('2026年国家公务员'); }",
                timeout=10000)
            pm.evaluate("""() => {
              const s = document.getElementById('examSel');
              const o = [...s.options].find(x => x.textContent.includes('地市级'));
              if (o) { s.value = o.value; s.dispatchEvent(new Event('change')); }
            }""")
            mmeta = pm.locator("#examMeta").inner_text()
            if "2026 年" not in mmeta or not ("市地" in mmeta or "地市" in mmeta) or "回忆版" not in mmeta:
                problems.append(f"手机卷目预览元数据异常：{mmeta!r}")
            preview_exam = pm.input_value("#examSel")
            captured = {}

            def paper_handler(route):
                body = json.loads(route.request.post_data or "{}")
                captured["exam"] = body.get("exam")
                route.fulfill(status=200, content_type="application/json", body=json.dumps({
                    "ids": [1, 2], "minutes": 120, "name": body.get("exam"),
                    "origin": "paper", "source_label": "原卷 · 真题套卷",
                    "year": "2026", "paper": "city", "paper_name": "市地及以下综合管理类",
                    "status": "回忆版", "target": "guokao",
                }, ensure_ascii=False))

            pm.route("**/api/exam-paper", paper_handler)
            pm.locator("#examGo").click()
            pm.wait_for_function(
                "document.querySelector('#mTitle') && document.querySelector('#mTitle').textContent.includes('2026 年')",
                timeout=15000)
            mtitle = pm.locator("#mTitle").inner_text()
            if captured.get("exam") != preview_exam:
                problems.append(f"实际取卷与预览不一致：预览={preview_exam!r} 实际={captured.get('exam')!r}")
            if "市地" not in mtitle or "原卷" not in mtitle or "2026 年" not in mtitle:
                problems.append(f"手机首屏未确认实际卷别/来源：{mtitle!r}")
            pm.unroute("**/api/exam-paper")

            # 5) 手机模板入口：按当前目标展示卷别按钮，结果写明来源/待公布/缺口
            pm.evaluate("route()")
            pm.wait_for_selector("#tplFold", timeout=20000)
            pm.locator("#tplFold summary").click()
            pm.wait_for_selector("#mTplBox .tpl-btn", timeout=6000)
            mtpl_text = pm.locator("#mTplBox").inner_text()
            if "国考" not in mtpl_text or "市地" not in mtpl_text:
                problems.append(f"手机模板入口按钮异常：{mtpl_text!r}")
            captured_tpl = {}

            def tpl_handler(route):
                body = json.loads(route.request.post_data or "{}")
                captured_tpl.update(body)
                route.fulfill(status=200, content_type="application/json", body=json.dumps({
                    "ok": False,
                    "error": "当前目标与年度暂无可用真题，已列出各模块缺口",
                    "name": "国考 · 地市级 行测（2026 配比）", "ids": [],
                    "origin": "mock",
                    "source_label": "模拟组卷 · 题库真题按配比抽取",
                    "target": "guokao", "paper": "city", "year": "2026",
                    "target_year": "2027", "verified": False,
                    "note": "2027 年度题量待公布/待核对，按 2026 年回忆卷配比练习",
                    "lack": ["政治理论（题库暂无）"], "parts": [], "scale": 0.1,
                }, ensure_ascii=False))

            pm.route("**/api/exam-template", tpl_handler)
            pm.locator("#mTplBox .tpl-btn").first.click()
            pm.wait_for_function(
                "document.querySelector('#mTplMsg') && document.querySelector('#mTplMsg').textContent.includes('缺口')",
                timeout=10000)
            mtplmsg = pm.locator("#mTplMsg").inner_text()
            if "待公布" not in mtplmsg or "缺口" not in mtplmsg or "2026 年配比" not in mtplmsg:
                problems.append(f"手机模板结果提示异常：{mtplmsg!r}")
            if captured_tpl.get("target") != "guokao" or captured_tpl.get("paper") != "provincial":
                problems.append(f"手机模板请求目标/卷别异常：{captured_tpl}")
            pm.unroute("**/api/exam-template")
            pm.close()

            if errs:
                problems.append("页面 JS 错误：" + "；".join(errs[:3]))
            # 收尾恢复默认事业单位 C 类，避免影响后续人工打开
            http_post("/api/settings", {"exam_targets": {
                "primary": "shiye_c", "secondary": "",
                "papers": {"shiye_c": "c"}, "years": {"shiye_c": "2026"}}})
            record(not problems, TARGET_NAME,
                   "；".join(problems[:5]) if problems else
                   "目标目录/筛选/模板接口通过；桌面与手机目标条位置/切换/持久化、卷目筛选、模板入口与实际卷一致")
        except Exception as e:
            record(False, TARGET_NAME, f"异常：{e}")

        # ============================================================
        # EXAM-P0-002：个人留卷 / 跨卷避重 / 双端提示 / 开卷快照与首答报告
        # ============================================================
        RES_NAME = "EXAM-P0-002 个人留卷与首答报告"
        problems = []
        stage = "init"
        try:
            http_post("/api/settings", {"exam_targets": {
                "primary": "guokao", "secondary": "",
                "papers": {"guokao": "city"}, "years": {"guokao": "2026"}}})

            # 1) 接口：留卷唯一/幂等、预览口径、空池原因、模板缺口、版本解除
            qs = urllib.parse.urlencode({"target": "guokao", "year": "2026", "paper": "city"})
            code, ex = http_get("/api/exams?" + qs)
            exams = ex.get("items") or []
            exam = ""
            if code == 200 and exams:
                cand = [x for x in exams
                        if "2026年国家公务员" in x.get("exam", "")
                        and "地市" in x.get("exam", "")] or exams
                exam = cand[0]["exam"]
            if not exam:
                problems.append(f"未找到 2026 国考地市级卷：HTTP {code} items={len(exams)}")
            else:
                code, p0 = http_post("/api/exam-reservations/preview", {"exam": exam})
                if code != 200 or not p0.get("ok") or p0.get("reserved_self") is not None:
                    problems.append(f"初始预览异常：HTTP {code} ok={p0.get('ok')}")
                code, r1 = http_post("/api/exam-reservations", {"action": "reserve", "exam": exam})
                code2, r2 = http_post("/api/exam-reservations", {"action": "reserve", "exam": exam})
                if (code != 200 or not r1.get("ok") or not r1.get("created")
                        or not r2.get("ok") or r2.get("created")
                        or r2.get("item", {}).get("res_id") != r1.get("item", {}).get("res_id")):
                    problems.append(f"留卷唯一/幂等异常：r1={r1} r2={r2}")
                code, listed = http_get("/api/exam-reservations")
                if code != 200 or listed.get("total") != 1:
                    problems.append(f"留卷列表异常：{listed}")
                code, p1 = http_post("/api/exam-reservations/preview", {"exam": exam})
                if (not p1.get("reserved_self") or p1.get("reserved_excluded", 0) <= 0
                        or p1.get("remaining_candidates") != 0):
                    problems.append(f"留卷后预览未体现排除：{p1}")
                # 智能/顺序/随机空池：不静默补回，给出留卷原因
                code, rp = http_post("/api/paper", {
                    "module": "政治理论", "n": 5, "target": "guokao",
                    "paper": "city", "year": "2026"})
                if rp.get("ids") or not rp.get("blocked_by_reservations") or "留卷" not in rp.get("reason", ""):
                    problems.append(f"空池未说明留卷原因：{rp}")
                code, rs = http_post("/api/paper/sequential", {
                    "module": "政治理论", "n": 5, "target": "guokao",
                    "paper": "city", "year": "2026"})
                if rs.get("ids") or not rs.get("blocked_by_reservations"):
                    problems.append(f"顺序组卷未排除留卷：{rs}")
                code, rt = http_post("/api/exam-template", {
                    "target": "guokao", "paper": "city", "year": "2026"})
                if rt.get("ok") or not rt.get("blocked_by_reservations") or "留卷" not in rt.get("error", ""):
                    problems.append(f"模板缺口未优先说明留卷影响：{rt.get('error')} blocked={rt.get('blocked_by_reservations')}")
                # 版本校验解除
                code, bad = http_post("/api/exam-reservations", {
                    "action": "release", "exam": exam, "version": 99})
                if bad.get("ok") or bad.get("code") != "stale":
                    problems.append(f"解除留卷未校验版本：{bad}")
                code, rel = http_post("/api/exam-reservations", {
                    "action": "release", "exam": exam, "version": 1})
                if not rel.get("ok") or not rel.get("released"):
                    problems.append(f"解除留卷失败：{rel}")

                # 2) 开卷快照 + 交卷幂等 + 首答报告 + 自动解除对应版本留卷
                code, rr = http_post("/api/exam-reservations", {"action": "reserve", "exam": exam})
                resv = rr.get("item") or {}
                if resv.get("version") != 2:
                    problems.append(f"重新留卷版本未递增：{resv}")
                code, ep = http_post("/api/exam-paper", {"exam": exam})
                ids = ep.get("ids") or []
                if not ids:
                    problems.append("原卷无题目，无法验证开卷快照")
                else:
                    sid3 = ids[:3]
                    code, so = http_post("/api/exam-session/open", {
                        "exam": exam, "ids": sid3, "title": exam,
                        "reservation": {"res_id": resv.get("res_id"), "exam": exam,
                                        "version": resv.get("version")}})
                    if code != 200 or not so.get("ok") or not so.get("session_id"):
                        problems.append(f"开卷快照失败：{so}")
                    else:
                        body = {
                            "session_id": so["session_id"],
                            "items": [
                                {"doc_id": sid3[0], "selected": "A", "correct": True, "ms": 1000},
                                {"doc_id": sid3[1], "selected": "B", "correct": False, "ms": 1200},
                            ],
                        }
                        code, b1 = http_post("/api/answer/batch", body)
                        code, b2 = http_post("/api/answer/batch", body)
                        rep = b1.get("report") or {}
                        ov = rep.get("overall") or {}
                        if (not b1.get("ok") or b1.get("replayed") or not b1.get("reservation_released")
                                or ov.get("ok") != 1 or ov.get("wrong") != 1 or ov.get("judged") != 2
                                or ov.get("rate") != 50.0):
                            problems.append(f"首答报告/自动解除异常：{b1}")
                        if not b2.get("ok") or not b2.get("replayed") or b2.get("n") != 0:
                            problems.append(f"交卷重试未幂等：{b2}")
                        code, listed2 = http_get("/api/exam-reservations")
                        if listed2.get("total") != 0:
                            problems.append(f"交卷后留卷未自动解除：{listed2}")
                    # 三态 None 不误判错：空分母显示暂无可判分记录
                    code, so2 = http_post("/api/exam-session/open", {
                        "exam": exam, "ids": [ids[0]], "title": exam})
                    code, bt = http_post("/api/answer/batch", {
                        "session_id": so2.get("session_id"),
                        "items": [{"doc_id": ids[0], "selected": "A", "correct": None, "ms": 800}]})
                    ov2 = (bt.get("report") or {}).get("overall") or {}
                    if (ov2.get("ungraded") != 1 or ov2.get("judged") != 0
                            or ov2.get("rate") is not None
                            or (bt.get("report") or {}).get("empty_text") != "暂无可判分记录"):
                        problems.append(f"三态/空分母口径异常：{bt}")

            # 3) 桌面端：留卷/解除按钮 + 预览提示 + 搜题徽标 + 详情保护门
            stage = "desktop-open"
            pd = browser.new_page(viewport={"width": 1440, "height": 900})
            watch(pd)
            pd.add_init_script(INIT_JS)
            pd.goto(BASE + "/index.html#/paper", wait_until="domcontentloaded", timeout=30000)
            pd.wait_for_selector("#examSel", timeout=20000)
            pd.wait_for_function(
                "() => [...document.querySelectorAll('#examSel option')].some(o => o.value)", timeout=12000)
            pd.evaluate("""() => {
              const s = document.getElementById('examSel');
              const o = [...s.options].find(x => x.textContent.includes('2026年国家公务员') && x.textContent.includes('地市')) || s.options.find(x => x.value) || s.options[0];
              s.value = o.value; s.dispatchEvent(new Event('change'));
            }""")
            stage = "desktop-preview"
            pd.wait_for_function(
                "() => { const e = document.getElementById('examPreview');"
                " return !!e && e.textContent.includes('剩余候选') && e.textContent.includes('完整性'); }",
                timeout=10000)
            stage = "desktop-reserve"
            pd.locator("#examReserve").click()
            try:
                pd.wait_for_function(
                    "() => { const m = document.getElementById('reserveMsg');"
                    " const l = document.getElementById('reserveList');"
                    " return !!m && m.textContent.includes('已留作模考')"
                    " && !!l && l.textContent.includes('有效') && l.textContent.includes('解除'); }",
                    timeout=10000)
                pd.wait_for_function(
                    "() => { const e = document.getElementById('examPreview');"
                    " return !!e && e.textContent.includes('已留卷'); }", timeout=10000)
            except Exception:
                print("DEBUG desktop-reserve:",
                      repr(pd.locator("#reserveMsg").inner_text()),
                      repr(pd.locator("#reserveList").inner_text()[:200]),
                      repr(pd.locator("#examPreview").inner_text()[:200]),
                      repr(pd.input_value("#examSel")),
                      errs[-5:], flush=True)
                raise
            stage = "desktop-search"
            # 桌面搜题徽标 + 详情保护门（用拦截搜索返回受保护题，详情走真实接口）
            first_id = 0
            if exam:
                code, ep0 = http_post("/api/exam-paper", {"exam": exam})
                first_id = (ep0.get("ids") or [0])[0]
            if first_id:
                pd.route("**/api/search", lambda route: route.fulfill(
                    status=200, content_type="application/json", body=json.dumps({
                        "items": [{"id": first_id, "title": "留卷保护验证题", "kind": "真题",
                                   "module": "判断推理", "kaodian": "图形推理",
                                   "region": "国考", "year": "2026", "qid": "E2E-RES",
                                   "reserved": True}],
                        "total": 1,
                    }, ensure_ascii=False)))
                pd.evaluate("location.hash = '#/search'")
                pd.wait_for_selector("#q", timeout=12000)
                pd.fill("#q", "留卷")
                pd.locator("#go").click()
                pd.wait_for_selector("#list .doc-item", timeout=15000)
                if pd.locator("#list .reserved-badge").count() <= 0:
                    problems.append("桌面搜题结果未显示留卷保护徽标")
                else:
                    pd.locator("#list .doc-item:has(.reserved-badge)").first.click()
                    pd.wait_for_function(
                        "() => (document.body.innerText || '').includes('该题属于留卷保护范围')",
                        timeout=10000)
                    pd.locator("#reservedContinue").click()
                    pd.wait_for_function(
                        "() => !document.querySelector('#reservedContinue') && !!document.querySelector('.doc-header')",
                        timeout=10000)
                pd.unroute("**/api/search")
            # 桌面解除留卷
            stage = "desktop-release"
            pd.evaluate("location.hash = '#/paper'")
            pd.wait_for_selector("#examSel", timeout=12000)
            pd.wait_for_function(
                "() => [...document.querySelectorAll('#examSel option')].some(o => o.value)", timeout=10000)
            pd.evaluate("""() => {
              const s = document.getElementById('examSel');
              const o = [...s.options].find(x => x.textContent.includes('2026年国家公务员') && x.textContent.includes('地市')) || s.options.find(x => x.value) || s.options[0];
              s.value = o.value; s.dispatchEvent(new Event('change'));
            }""")
            stage = "desktop-release-show"
            try:
                pd.wait_for_function(
                    "() => { const b = document.getElementById('examRelease');"
                    " return !!b && b.style.display !== 'none'; }", timeout=10000)
            except Exception:
                print("DEBUG desktop-release-show:",
                      repr(pd.locator("#examPreview").inner_text()[:200]),
                      repr(pd.locator("#reserveMsg").inner_text()),
                      repr(pd.locator("#reserveList").inner_text()[:200]),
                      repr(pd.input_value("#examSel")), errs[-5:], flush=True)
                raise
            stage = "desktop-release-click"
            pd.locator("#examRelease").click()
            stage = "desktop-release-msg"
            pd.wait_for_function(
                "() => { const m = document.getElementById('reserveMsg');"
                " return !!m && m.textContent.includes('已解除留卷'); }", timeout=10000)
            stage = "desktop-release-list"
            pd.wait_for_function(
                "() => { const l = document.getElementById('reserveList');"
                " return !!l && !l.textContent.includes('有效'); }", timeout=10000)
            pd.close()

            # 4) 手机端：留卷/列表解除/搜题保护提示
            stage = "mobile-open"
            if exam:
                http_post("/api/exam-reservations", {"action": "reserve", "exam": exam})
            pm = browser.new_page(viewport={"width": 390, "height": 844})
            watch(pm)
            pm.add_init_script(INIT_JS)
            pm.goto(BASE + "/m/#/training", wait_until="domcontentloaded", timeout=30000)
            pm.wait_for_selector("#examFold", timeout=20000)
            pm.locator("#examFold summary").click()
            pm.wait_for_selector("#mCatTarget", timeout=8000)
            pm.wait_for_timeout(250)
            pm.select_option("#mCatTarget", "guokao")
            pm.wait_for_timeout(200)
            pm.select_option("#mCatYear", "2026")
            pm.select_option("#mCatPaper", "city")
            pm.wait_for_function(
                "() => [...document.querySelectorAll('#examSel option')].some(o => o.value)", timeout=12000)
            pm.evaluate("""() => {
              const s = document.getElementById('examSel');
              const o = [...s.options].find(x => x.textContent.includes('2026年国家公务员') && x.textContent.includes('地市')) || s.options.find(x => x.value) || s.options[0];
              s.value = o.value; s.dispatchEvent(new Event('change'));
            }""")
            stage = "mobile-preview"
            pm.wait_for_function(
                "() => { const e = document.getElementById('examPreview');"
                " return !!e && e.textContent.includes('留卷排除') && e.textContent.includes('已留卷'); }",
                timeout=10000)
            # 列表解除留卷
            stage = "mobile-release"
            pm.once("dialog", lambda d: d.accept())
            pm.locator(".m-reserve-release").first.click()
            pm.wait_for_function(
                "() => { const l = document.getElementById('reserveList');"
                " return !!l && !l.textContent.includes('有效'); }", timeout=10000)
            pm.wait_for_function(
                "() => { const e = document.getElementById('examPreview');"
                " return !!e && !e.textContent.includes('已留卷'); }", timeout=10000)
            # 手机搜题保护徽标 + 确认提示
            stage = "mobile-search"
            if exam:
                http_post("/api/exam-reservations", {"action": "reserve", "exam": exam})
            if first_id:
                pm.route("**/api/search", lambda route: route.fulfill(
                    status=200, content_type="application/json", body=json.dumps({
                        "items": [{"id": first_id, "title": "留卷保护验证题", "kind": "真题",
                                   "module": "判断推理", "kaodian": "图形推理",
                                   "region": "国考", "year": "2026", "qid": "E2E-RES",
                                   "reserved": True}],
                        "total": 1,
                    }, ensure_ascii=False)))
                pm.evaluate("location.hash = '#/search'")
                pm.wait_for_selector("#srQ", timeout=12000)
                pm.fill("#srQ", "留卷")
                pm.locator("#srGo").click()
                pm.wait_for_selector("#srList .sr-item", timeout=15000)
                if "留卷保护" not in pm.locator("#srList").inner_text():
                    problems.append("手机搜题结果未显示留卷保护提示")
                else:
                    dialog_msg = []

                    def _dismiss(d):
                        dialog_msg.append(d.message)
                        d.dismiss()

                    pm.once("dialog", _dismiss)
                    pm.locator("#srList .sr-item:has-text('留卷保护')").first.click()
                    pm.wait_for_timeout(400)
                    if not dialog_msg or "留卷保护" not in dialog_msg[0]:
                        problems.append(f"手机点击受保护题未弹出提示：{dialog_msg}")
                pm.unroute("**/api/search")
            pm.close()
            code, listed_end = http_get("/api/exam-reservations")
            for it in (listed_end.get("items") or []):
                http_post("/api/exam-reservations", {
                    "action": "release", "exam": it.get("exam"),
                    "version": it.get("version")})
            if errs:
                problems.append("页面 JS 错误：" + "；".join(errs[:3]))
            http_post("/api/settings", {"exam_targets": {
                "primary": "shiye_c", "secondary": "",
                "papers": {"shiye_c": "c"}, "years": {"shiye_c": "2026"}}})
            record(not problems, RES_NAME,
                   "；".join(problems[:6]) if problems else
                   "留卷唯一/幂等/版本、预览与空池留卷原因、模板缺口、开卷快照、交卷幂等/三态/自动解除、"
                   "首答报告、双端留卷管理与搜题/详情保护提示均通过")
        except Exception as e:
            record(False, RES_NAME, f"异常[{stage}]：{e}")

        # ============================================================
        # EXAM-P1-001：地方专题 / 证据对照 / 补写复核 / 失分追溯
        # ============================================================
        TOPIC_NAME = "EXAM-P1-001 同材五问与申论证据对照"
        problems = []
        stage = "init"
        try:
            http_post("/api/settings", {"exam_targets": {
                "primary": "guokao", "secondary": "neimenggu",
                "papers": {"guokao": "city", "neimenggu": "county"}}})
            E_ORIG = ("下周起试行四周。请于周一 18 时前在小程序报量。"
                      "周二到村务栏查看清运时间地点，漏收请找嘎查联络员登记，车队核实后答复。")
            E_REV = ("下周起试行四周。请于周一 18 时前在小程序报量，操作不便可请嘎查联络员代报。"
                     "周二到村务栏查看清运时间地点，漏收请找嘎查联络员登记，车队核实后答复。")
            # 1) 接口：目录/排序/草稿/批改/幂等/修订/待核/自评/历史/失分追溯
            code, tl = http_get("/api/topics")
            if code != 200 or len(tl.get("topics") or []) != 8:
                problems.append(f"专题目录异常：HTTP {code} topics={len(tl.get('topics') or [])}")
            waste = next((t for t in (tl.get("topics") or []) if t.get("id") == "rural_waste"), {})
            wtasks = [k.get("id") for k in (waste.get("tasks") or [])]
            if wtasks[:2] != ["waste-B", "waste-E"]:
                problems.append(f"主攻/第二目标排序异常：{wtasks}")
            code, d1 = http_post("/api/topics/drafts", {
                "task_id": "waste-B", "content": "国考地市半篇", "cursor_pos": 4,
                "selected_paragraph": "p2", "scroll": {"material": 180}})
            code, d2 = http_post("/api/topics/drafts", {
                "task_id": "waste-E", "content": "区考旗县半篇", "cursor_pos": 3,
                "selected_paragraph": "p3", "scroll": {"material": 320}})
            code, g1 = http_get("/api/topics/drafts/waste-B")
            code, g2 = http_get("/api/topics/drafts/waste-E")
            if (not d1.get("ok") or not d2.get("ok")
                    or g1.get("draft", {}).get("content") != "国考地市半篇"
                    or g1.get("draft", {}).get("cursor_pos") != 4
                    or g2.get("draft", {}).get("selected_paragraph") != "p3"):
                problems.append(f"双角色草稿恢复异常：{g1.get('draft')} / {g2.get('draft')}")
            code, r1 = http_post("/api/topics/grade", {
                "task_id": "waste-E", "answer": E_ORIG, "submission_id": "e2e-p1-orig"})
            code, r1b = http_post("/api/topics/grade", {
                "task_id": "waste-E", "answer": E_ORIG, "submission_id": "e2e-p1-orig"})
            if (not r1.get("ok") or r1.get("score") != 7.0
                    or not r1b.get("replayed") or r1b.get("grade_id") != r1.get("grade_id")):
                problems.append(f"E 题原答/幂等异常：{r1.get('score')} / replayed={r1b.get('replayed')}")
            code, r2 = http_post("/api/topics/grade", {
                "task_id": "waste-E", "answer": E_REV, "submission_id": "e2e-p1-rev",
                "parent_submission_id": "e2e-p1-orig", "revised_item_id": "E2"})
            if (not r2.get("ok") or r2.get("score") != 8.5
                    or r2.get("review_scope") != "item" or r2.get("parent_submission_id") != "e2e-p1-orig"):
                problems.append(f"补写修订异常：{r2.get('score')} scope={r2.get('review_scope')}")
            code, pend = http_post("/api/topics/grade", {
                "task_id": "waste-E", "answer": E_ORIG, "submission_id": "e2e-p1-pend",
                "evidence_quotes": {"E2": "材料外编造引文：所有牧户每天上报"}})
            pim = {i.get("item_id"): i for i in (pend.get("items") or [])}
            if (not pend.get("ok") or pend.get("pending_full") != 3.0
                    or pim.get("E2", {}).get("status") != "待核"
                    or not pim.get("E2", {}).get("proposed_quote")):
                problems.append(f"材料外引文待核异常：{pend.get('pending_full')} / {pim.get('E2', {}).get('status')}")
            code, selfr = http_post("/api/topics/grade", {
                "task_id": "waste-E", "answer": E_ORIG, "submission_id": "e2e-p1-self",
                "mode": "self_eval",
                "self_items": {"E1": "命中", "E2": "部分命中", "E3": "缺失", "E4": "命中"}})
            if (not selfr.get("ok") or selfr.get("source_label") != "离线清单自评"
                    or selfr.get("score") != 5.5):
                problems.append(f"离线自评异常：{selfr.get('source_label')} / {selfr.get('score')}")
            code, hist = http_get("/api/topics/history?task_id=waste-E")
            if code != 200 or int(hist.get("total") or 0) < 4:
                problems.append(f"专题历史异常：{hist.get('total')}")
            code, weak = http_get("/api/essay/weak?category=sl_yingyongwen")
            witem = next((w for w in (weak.get("items") or [])
                          if w.get("point_name") == "截止时间和双渠道"), None)
            if not witem:
                problems.append("失分队列未记录 E 题失分点")
            else:
                code, wd = http_get("/api/essay/weak/" + str(witem.get("id")))
                if (wd.get("capability") != "办理渠道" or not wd.get("occurrences")
                        or len(wd.get("rewrite_versions") or []) < 2
                        or not wd.get("retest_tasks")):
                    problems.append(f"失分追溯字段不完整：cap={wd.get('capability')} "
                                    f"occ={len(wd.get('occurrences') or [])} "
                                    f"ver={len(wd.get('rewrite_versions') or [])} "
                                    f"retest={len(wd.get('retest_tasks') or [])}")

            # 2) 桌面端：专题入口/材料与作答/7→8.5/待核/自评/草稿切换恢复
            stage = "desktop-open"
            pd = browser.new_page(viewport={"width": 1440, "height": 900})
            watch(pd)
            pd.add_init_script(INIT_JS)
            pd.goto(BASE + "/index.html#/essay", wait_until="domcontentloaded", timeout=30000)
            pd.wait_for_selector("a[href='#/topics']", timeout=12000)
            pd.locator("a[href='#/topics']").first.click()
            pd.wait_for_selector(".panel", timeout=12000)
            pd.wait_for_function(
                "() => (document.body.innerText || '').includes('同材五问') && (document.body.innerText || '').includes('农村牧区')",
                timeout=12000)
            stage = "desktop-workspace"
            pd.evaluate("location.hash = '#/topics/waste-E'")
            pd.wait_for_selector("#topicAnswer", timeout=12000)
            pd.wait_for_function(
                "() => (document.querySelector('#topicMaterial') || {}).innerText?.includes('每周一')",
                timeout=10000)
            pd.fill("#topicAnswer", E_ORIG)
            pd.locator("#topicGrade").click()
            pd.wait_for_function(
                "() => { const r = document.getElementById('topicResult');"
                " return !!r && r.innerText.includes('7/10') && r.innerText.includes('原创清单 v1'); }",
                timeout=15000)
            stage = "desktop-rewrite"
            pd.locator(".topic-rewrite[data-item='E2']").first.click()
            pd.wait_for_selector("#topicRewriteText", timeout=8000)
            pd.fill("#topicRewriteText", E_REV)
            pd.locator("#topicRewriteSubmit").click()
            pd.wait_for_function(
                "() => { const r = document.getElementById('topicResult');"
                " return !!r && r.innerText.includes('8.5/10') && r.innerText.includes('仅复核受影响项'); }",
                timeout=15000)
            if "1.5" not in pd.locator("#topicResult .topic-item[data-item='E3']").inner_text():
                problems.append("桌面补写结果未保留其他评分项 E3 的 1.5 分")
            stage = "desktop-pending"
            # 通过接口造一条待核记录，再从历史回放查看
            code, pend2 = http_post("/api/topics/grade", {
                "task_id": "waste-E", "answer": E_ORIG, "submission_id": "e2e-p1-pend-ui",
                "evidence_quotes": {"E2": "材料外编造引文：所有牧户每天上报"}})
            pd.evaluate("location.reload()")
            pd.wait_for_selector("#topicAnswer", timeout=15000)
            pd.wait_for_function(
                "() => { const h = document.getElementById('topicHistory');"
                " return !!h && h.innerText.includes('待核'); }", timeout=12000)
            pd.locator("#topicHistory .topic-hist").first.click()
            pd.wait_for_function(
                "() => { const r = document.getElementById('topicResult');"
                " return !!r && r.innerText.includes('待核') && r.innerText.includes('模型原引文'); }",
                timeout=12000)
            stage = "desktop-self"
            pd.locator("#topicSelfEval").click()
            pd.wait_for_selector("#topicSelfSubmit", timeout=8000)
            pd.locator("#topicSelfSubmit").click()
            pd.wait_for_function(
                "() => { const r = document.getElementById('topicResult');"
                " return !!r && r.innerText.includes('离线清单自评'); }", timeout=12000)
            stage = "desktop-draft-switch"
            pd.evaluate("location.hash = '#/topics/waste-B'")
            pd.wait_for_selector("#topicAnswer", timeout=12000)
            pd.fill("#topicAnswer", "桌面国考地市半篇草稿")
            pd.wait_for_timeout(900)
            pd.locator("#topicTaskTabs a[href='#/topics/waste-E']").click()
            pd.wait_for_function(
                "() => location.hash.endsWith('/topics/waste-E') && !!document.getElementById('topicAnswer')",
                timeout=12000)
            pd.wait_for_selector("#topicAnswer", timeout=12000)
            pd.wait_for_function(
                "() => { const a = document.getElementById('topicAnswer');"
                " return !!a && a.value.includes('操作不便可请嘎查联络员代报'); }",
                timeout=10000)
            pd.locator("#topicTaskTabs a[href='#/topics/waste-B']").click()
            pd.wait_for_function(
                "() => location.hash.endsWith('/topics/waste-B') && document.getElementById('topicAnswer') && document.getElementById('topicAnswer').value === '桌面国考地市半篇草稿'",
                timeout=10000)
            pd.close()

            # 3) 手机端：入口/作答/补写/回材料/自评/草稿切换恢复
            stage = "mobile-open"
            pm = browser.new_page(viewport={"width": 390, "height": 844})
            watch(pm)
            pm.add_init_script(INIT_JS)
            pm.goto(BASE + "/m/#/essay", wait_until="domcontentloaded", timeout=30000)
            pm.wait_for_selector("a[href='#/topics']", timeout=15000)
            pm.locator("a[href='#/topics']").first.click()
            pm.wait_for_function(
                "() => (document.body.innerText || '').includes('同材五问') && (document.body.innerText || '').includes('农村牧区')",
                timeout=12000)
            stage = "mobile-workspace"
            pm.evaluate("location.hash = '#/topics/waste-E'")
            pm.wait_for_selector("#mTopicAnswer", timeout=12000)
            pm.fill("#mTopicAnswer", E_ORIG)
            pm.locator("#mTopicGrade").click()
            pm.wait_for_function(
                "() => { const r = document.getElementById('mTopicResult');"
                " return !!r && r.innerText.includes('7/10') && r.innerText.includes('原创清单 v1'); }",
                timeout=15000)
            stage = "mobile-goto-material"
            pm.locator(".m-topic-goto-para").first.click()
            pm.wait_for_function(
                "() => { const m = document.getElementById('mTopicMaterialPanel');"
                " return !!m && m.style.display !== 'none' && !!m.querySelector('.m-topic-para.active'); }",
                timeout=10000)
            pm.locator("#mTopicTabs .tab-chip[data-tab='result']").click()
            stage = "mobile-rewrite"
            pm.locator(".m-topic-rewrite[data-item='E2']").first.click()
            pm.wait_for_selector("#mTopicRewriteText", timeout=8000)
            pm.fill("#mTopicRewriteText", E_REV)
            pm.locator("#mTopicRewriteSubmit").click()
            pm.wait_for_function(
                "() => { const r = document.getElementById('mTopicResult');"
                " return !!r && r.innerText.includes('8.5/10'); }", timeout=15000)
            stage = "mobile-self"
            pm.locator("#mTopicTabs .tab-chip[data-tab='answer']").click()
            pm.locator("#mTopicSelfEval").click()
            pm.wait_for_selector("#mTopicSelfSubmit", timeout=8000)
            pm.locator("#mTopicSelfSubmit").click()
            pm.wait_for_function(
                "() => { const r = document.getElementById('mTopicResult');"
                " return !!r && r.innerText.includes('离线清单自评'); }", timeout=12000)
            stage = "mobile-draft-switch"
            pm.locator("#mTopicTabs .tab-chip[data-tab='answer']").click()
            pm.fill("#mTopicAnswer", "手机区考旗县半篇草稿")
            pm.wait_for_timeout(900)
            pm.locator("#mTopicTasks a[href='#/topics/waste-B']").click()
            pm.wait_for_function(
                "() => location.hash.endsWith('/topics/waste-B') && !!document.getElementById('mTopicAnswer')",
                timeout=12000)
            pm.wait_for_selector("#mTopicAnswer", timeout=12000)
            pm.fill("#mTopicAnswer", "手机国考地市半篇草稿")
            pm.wait_for_timeout(900)
            pm.locator("#mTopicTasks a[href='#/topics/waste-E']").click()
            pm.wait_for_function(
                "() => location.hash.endsWith('/topics/waste-E') && !!document.getElementById('mTopicAnswer')",
                timeout=12000)
            pm.wait_for_function(
                "() => document.getElementById('mTopicAnswer') && document.getElementById('mTopicAnswer').value === '手机区考旗县半篇草稿'",
                timeout=10000)
            pm.close()
            if errs:
                problems.append("页面 JS 错误：" + "；".join(errs[:3]))
            http_post("/api/settings", {"exam_targets": {
                "primary": "shiye_c", "secondary": "",
                "papers": {"shiye_c": "c"}, "years": {"shiye_c": "2026"}}})
            record(not problems, TOPIC_NAME,
                   "；".join(problems[:6]) if problems else
                   "专题目录（首批三专题 + 五个扩展）与主攻/第二目标排序、双角色草稿与光标恢复、E 题 7→8.5 局部补写、"
                   "材料外引文待核、离线自评来源、幂等提交、失分能力/原题/补写版本/复测追溯、"
                   "桌面与手机入口及工作区闭环均通过")
        except Exception as e:
            record(False, TOPIC_NAME, f"异常[{stage}]：{e}")

        # ============================================================
        # EXAM-P1-002：双考日程 / 换题复测 / 分目标周报
        # ============================================================
        DUAL_NAME = "EXAM-P1-002 双考日程复测与分目标周报"
        problems = []
        stage = "init"
        try:
            http_post("/api/settings", {"exam_targets": {
                "primary": "guokao", "secondary": "neimenggu",
                "papers": {"guokao": "city", "neimenggu": "county"},
                "years": {"guokao": "2026", "neimenggu": "2026"},
                "dates": {"guokao": "2027-06-01", "neimenggu": "2027-07-01"}}})
            # 1) 接口：双目标预算排期 / 覆盖 / 独立勾选 / 幂等
            code, gen = http_post("/api/study-plan/generate", {
                "days": 2, "daily_minutes": 45, "idempotency_key": "e2e-p1-002",
                "common_tasks": [],
                "candidates": {
                    "guokao": [{"module": "资料分析", "n": 5, "minutes": 30}],
                    "neimenggu": [{"module": "言语理解", "n": 5, "minutes": 15}],
                }})
            day0 = (gen.get("days") or [{}])[0]
            cov = day0.get("coverage") or {}
            if (code != 200 or not gen.get("tasks") or day0.get("budget") != 45
                    or cov.get("guokao") != 30 or cov.get("neimenggu") != 15
                    or cov.get("total") != 45):
                problems.append(f"双目标预算排期异常：HTTP {code} budget={day0.get('budget')} cov={cov}")
            code, gen_b = http_post("/api/study-plan/generate", {
                "days": 2, "daily_minutes": 45, "idempotency_key": "e2e-p1-002",
                "common_tasks": [],
                "candidates": {
                    "guokao": [{"module": "资料分析", "n": 5, "minutes": 30}],
                    "neimenggu": [{"module": "言语理解", "n": 5, "minutes": 15}],
                }})
            if not gen_b.get("replayed"):
                problems.append("重复生成未幂等返回同一份计划")
            tasks = gen.get("tasks") or []
            if len({t.get("task_id") for t in tasks}) != len(tasks):
                problems.append("任务稳定标识重复")
            tid = tasks[0].get("task_id") if tasks else ""
            code, tg = http_post("/api/study-plan/toggle", {
                "day": tasks[0].get("day"), "module": tasks[0].get("module"),
                "done": True, "task_id": tid})
            if not tg.get("ok"):
                problems.append("task_id 独立勾选失败")
            # 预算预览
            code, pv = http_post("/api/study-plan/preview", {
                "day": day0.get("day"), "daily_minutes": 5})
            if code != 200 or not pv.get("ok"):
                problems.append(f"预算变更预览异常：HTTP {code}")
            # 事件幂等 + 分目标周报
            ev = {"events": [{
                "event_id": "e2e-p1-002-ev1", "kind": "first", "correct": True,
                "target": "guokao", "module": "资料分析", "occurred_at": time.time()}]}
            code, e1 = http_post("/api/plan-events", ev)
            code, e2 = http_post("/api/plan-events", ev)
            if e1.get("inserted") != 1 or e2.get("replayed") != 1:
                problems.append(f"事件幂等异常：{e1.get('inserted')}/{e2.get('replayed')}")
            code, rep = http_get("/api/report/weekly?target=guokao")
            pm = rep.get("plan_metrics") or {}
            if (code != 200 or (pm.get("first_answer") or {}).get("ok") != 1
                    or rep.get("target") != "guokao"):
                problems.append(f"分目标周报异常：{pm.get('first_answer')}")
            code, rt = http_get("/api/study-plan/retest?task_id=waste-E&capability="
                                + urllib.parse.quote("办理渠道"))
            if code != 200 or not rt.get("ok"):
                problems.append(f"申论换材料复测接口异常：HTTP {code}")

            # 2) 桌面端：计划页双目标控件与覆盖提示；周报目标切换
            stage = "desktop-plan"
            pd = browser.new_page(viewport={"width": 1440, "height": 900})
            watch(pd)
            pd.add_init_script(INIT_JS)
            pd.goto(BASE + "/index.html#/plan", wait_until="domcontentloaded", timeout=30000)
            pd.wait_for_selector("#plMinutes", timeout=15000)
            pd.wait_for_function(
                "() => !!document.getElementById('plDate_guokao') && !!document.getElementById('plDate_neimenggu')",
                timeout=10000)
            pd.fill("#plMinutes", "45")
            pd.locator("#plGen").click()
            pd.wait_for_function(
                "() => { const n = document.getElementById('plNotice');"
                " return !!n && n.innerText.includes('今日预算 45 分钟'); }",
                timeout=15000)
            stage = "desktop-report"
            pd.wait_for_timeout(300)
            pd.evaluate("location.hash = '#/report'")
            pd.wait_for_selector("#rpTabs button[data-target='guokao']", timeout=15000)
            pd.wait_for_function(
                "() => (document.body.innerText || '').includes('独立首答正确率')",
                timeout=12000)
            pd.locator("#rpTabs button[data-target='guokao']").click()
            pd.wait_for_function(
                "() => (document.body.innerText || '').includes('1/1（100%）')",
                timeout=12000)
            pd.wait_for_timeout(300)
            pd.close()

            # 3) 手机端：计划页分钟预算；周报先待处理再展开明细
            stage = "mobile-plan"
            pm2 = browser.new_page(viewport={"width": 390, "height": 844})
            watch(pm2)
            pm2.add_init_script(INIT_JS)
            pm2.goto(BASE + "/m/#/plan", wait_until="domcontentloaded", timeout=30000)
            pm2.wait_for_selector("#plMinutes", timeout=15000)
            pm2.fill("#plMinutes", "45")
            pm2.locator("#plGen").click()
            pm2.wait_for_function(
                "() => { const n = document.getElementById('plNotice');"
                " return !!n && n.innerText.includes('今日预算 45 分钟'); }",
                timeout=15000)
            stage = "mobile-report"
            pm2.evaluate("location.hash = '#/report'")
            pm2.wait_for_selector("#mRpTodo", timeout=15000)
            pm2.wait_for_function(
                "() => (document.getElementById('mRpTodo') || {}).innerText?.includes('本周还需处理什么')",
                timeout=10000)
            hidden = pm2.evaluate(
                "() => (document.getElementById('mRpDetail') || {}).style?.display === 'none'")
            if not hidden:
                problems.append("手机周报明细未默认收起")
            pm2.locator("#mRpToggle").click()
            pm2.wait_for_function(
                "() => { const d = document.getElementById('mRpDetail');"
                " return !!d && d.style.display !== 'none' && d.innerText.includes('独立首答正确率'); }",
                timeout=10000)
            pm2.wait_for_timeout(300)
            pm2.close()
            if errs:
                problems.append("页面 JS 错误：" + "；".join(errs[:3]))
            http_post("/api/settings", {"exam_targets": {
                "primary": "shiye_c", "secondary": "",
                "papers": {"shiye_c": "c"}, "years": {"shiye_c": "2026"}}})
            record(not problems, DUAL_NAME,
                   "；".join(problems[:6]) if problems else
                   "双目标 45 分钟预算与覆盖、稳定 task_id 独立勾选、重复生成幂等、"
                   "预算变更预览、事件去重与分目标周报、换材料复测接口、"
                   "桌面双目标计划与周报切换、手机待处理优先与明细展开均通过")
        except Exception as e:
            record(False, DUAL_NAME, f"异常[{stage}]：{e}")

        # ============================================================
        # EXAM-P2-001：面试追问 / 扩展专题 / 年度维护
        # ============================================================
        P2_NAME = "EXAM-P2-001 面试追问与年度专题维护"
        problems = []
        stage = "init"
        try:
            code, sc = http_get("/api/interview/scenarios")
            if code != 200 or len(sc.get("items") or []) != 4:
                problems.append(f"面试情境数量异常：{len(sc.get('items') or [])}")

            # 1) 三轮追问 + 重复提交幂等
            code, st = http_post("/api/interview/session", {"scenario": "gk_general"})
            sid = (st.get("session") or {}).get("sid")
            if code != 200 or not sid or not (st.get("current") or {}).get("question"):
                problems.append(f"会话创建异常：HTTP {code}")
            answers = [
                "今晚先向两个区要报修量和停水时长的原始数据，核对统计口径，再选条件相近的试点对照。",
                "我会说明报修量受渠道畅通程度影响，先按设备条件分组，再看修复时长和回访情况。",
                "我先写清楚可推广的条件和还需要核实的事项，不用单一排名给基层下结论。",
            ]
            for i, ans in enumerate(answers):
                code, st = http_post(f"/api/interview/session/{sid}/answer",
                                     {"round_no": i, "answer": ans,
                                      "submit_key": f"e2e-p2-{i}",
                                      "think_ms": 1200, "answer_ms": 30000 + i * 5000})
                if code != 200:
                    problems.append(f"第 {i + 1} 轮提交失败：HTTP {code}")
            code, hint = http_get(f"/api/interview/session/{sid}/hints")
            if (code != 200 or not hint.get("self_check")
                    or not hint.get("preset_followups") or "reference" in hint):
                problems.append("点评失败降级内容（预置追问/自评清单）异常")
            code, dup = http_post(f"/api/interview/session/{sid}/answer",
                                  {"round_no": 0, "answer": answers[0],
                                   "submit_key": "e2e-p2-0"})
            if not dup.get("replayed"):
                problems.append("重复提交未按同一轮幂等返回")
            code, cur = http_get(f"/api/interview/session/{sid}")
            if (cur.get("session") or {}).get("status") != "finished":
                problems.append("三轮完成后会话未结束")
            if len([r for r in cur.get("rounds") or []
                    if r["kind"] == "answer" and (r.get("answer") or "").strip()]) != 3:
                problems.append("轮次记录不是 3 轮")

            # 2) 评分聚合与重说对照
            for i, (c, lg, e) in enumerate([(70, 80, 90), (80, 80, 80), (90, 80, 70)]):
                http_post(f"/api/interview/session/{sid}/score",
                          {"round_no": i, "content": c, "logic": lg,
                           "express": e, "comment": f"e2e 第{i}轮"})
            code, got = http_get(f"/api/interview/session/{sid}")
            avg = ((got.get("report") or {}).get("scores") or {}).get("avg_total")
            if avg != 80.0:
                problems.append(f"三轮评分均值异常：{avg}")
            code, rt = http_post(f"/api/interview/session/{sid}/retell",
                                 {"round_no": 0,
                                  "answer": "我先登记地址，马上联系车队，半小时内把联系结果回复您。",
                                  "submit_key": "e2e-p2-retell"})
            ch = rt.get("change") or {}
            if not (ch.get("changed") and ch.get("before") and ch.get("after")):
                problems.append("重说未给出前后对照句")
            if rt.get("report", {}).get("scores", {}).get("avg_total") != 80.0:
                problems.append("重说后首次成绩被覆盖")
            r0 = [r for r in got.get("rounds") or []
                  if r["kind"] == "answer" and r["round_no"] == 0]
            if not r0 or r0[0].get("answer_ms") != 30000:
                problems.append("计时用时未随本轮保存")
            code, rts = http_post(f"/api/interview/session/{sid}/score",
                                  {"round_no": 0, "content": 90, "logic": 90,
                                   "express": 80, "comment": "重说点评",
                                   "kind": "retell", "attempt": 1})
            if code != 200:
                problems.append(f"重说评分写入失败：HTTP {code}")
            code, got2 = http_get(f"/api/interview/session/{sid}")
            sc2 = (got2.get("report") or {}).get("scores") or {}
            if sc2.get("retell_graded") != 1 or sc2.get("retell_avg_total") != 87.0:
                problems.append(f"修订表现聚合异常：{sc2.get('retell_avg_total')}")
            if sc2.get("avg_total") != 80.0:
                problems.append("重说评分改动了首次三轮均值")

            # 3) 专题复算 / 示例库自查 / 年度与配置
            code, chk = http_get("/api/topics/sample-check")
            if code != 200 or len(chk.get("pilot") or []) != 3:
                problems.append(f"示例库自查异常：HTTP {code}")
            code, tp = http_get("/api/topics/port_service")
            calc = ((tp.get("topic") or {}).get("calc") or [{}])[0]
            if calc.get("display") != "21 分钟":
                problems.append(f"口岸专题复算异常：{calc.get('display')}")
            code, yr = http_get("/api/exam-year-options?target=guokao&paper=city")
            opt = {o["year"]: o for o in (yr.get("items") or [])}
            if (not opt.get("2027") or opt["2027"].get("sample_year") != "2026"
                    or "题量" not in (opt["2027"].get("unverified_fields") or [])):
                problems.append("缺配比年度未标出待核字段与样本年")
            code, pv = http_get("/api/exam-year-preview?target=guokao&paper=city&year=2027")
            if code != 200 or pv.get("verified") is not False:
                problems.append("年度预览未标注待核")
            if (opt.get("2026") or {}).get("rule", {}).get("agency") != "国家公务员局":
                problems.append("招录规则未登记招录机关")
            code, yd = http_get("/api/exam-year-diff?target=guokao&old=2026&new=2027")
            if code != 200 or (yd.get("changed_count") or 0) < 3:
                problems.append(f"年度变更对照异常：{yd.get('changed_count')}")
            if not ((tp.get("topic") or {}).get("source") or {}).get("authorization"):
                problems.append("地方专题缺少授权范围")
            code, ver = http_post("/api/exam-config/versions", {"note": "e2e-p2"})
            vid = (ver.get("version") or {}).get("id")
            code, back = http_post("/api/exam-config/versions", {"restore": vid})
            if not back.get("ok"):
                problems.append(f"配置版本恢复失败：HTTP {code}")

            # 3b) 纠错记录：新增 → 待提醒 → 标记已提醒
            code, cc = http_post("/api/content-corrections", {
                "old_conclusion": "E2E 旧结论", "new_basis": "E2E 新依据",
                "affected": ["grass-A"], "target_type": "topic",
                "target_id": "grassland", "action_date": "2026-12-29"})
            ccid = (cc.get("item") or {}).get("id")
            if code != 200 or not ccid:
                problems.append(f"纠错记录新增失败：HTTP {code}")
            else:
                code, pend = http_get("/api/content-corrections?pending=1")
                if (pend.get("pending") or 0) < 1:
                    problems.append("纠错记录未计入待提醒")
                code, ack = http_post(f"/api/content-corrections/{ccid}/ack", {})
                if not ack.get("ok"):
                    problems.append(f"纠错标记已提醒失败：HTTP {code}")

            # 4) 桌面：面试页开练 + 逐轮提交 + 结束看参考
            stage = "desktop-interview"
            pv2 = browser.new_page(viewport={"width": 1440, "height": 900})
            watch(pv2)
            pv2.add_init_script(INIT_JS)
            pv2.goto(BASE + "/index.html#/interview", wait_until="domcontentloaded",
                     timeout=30000)
            pv2.wait_for_selector("#ivScen", timeout=15000)
            pv2.select_option("#ivScen", "gk_general")
            pv2.locator("#ivTimerChk").check()
            if "练习时长" not in pv2.locator("#ivSessClock").inner_text():
                problems.append("计时未显示练习时长")
            pv2.locator("#ivSessStart").click()
            pv2.wait_for_selector("#ivSessA", timeout=15000)
            for i, ans in enumerate(answers):
                pv2.fill("#ivSessA", ans)
                pv2.locator("#ivSessGo").click()
                if i < 2:
                    pv2.wait_for_function(
                        "n => ((document.getElementById('ivSessBody') || {}).innerText || '')"
                        ".includes('第 ' + n + ' 轮')", arg=i + 2, timeout=15000)
            pv2.wait_for_function(
                "() => ((document.getElementById('ivSessBody') || {}).innerText || '').includes('自评清单')",
                timeout=15000)
            pv2.wait_for_function(
                "() => ((document.getElementById('ivSessBody') || {}).innerText || '').includes('参考要点')",
                timeout=10000)
            # 重说：保存后出现前后对照与修订表现
            pv2.fill("#ivSessRetell", "我先登记地址，马上联系车队，半小时内把联系结果回复您。")
            pv2.locator("#ivSessRetellGo").click()
            pv2.wait_for_function(
                "() => ((document.getElementById('ivSessBody') || {}).innerText || '').includes('改后：')",
                timeout=15000)
            if "修订表现" not in pv2.locator("#ivSessBody").inner_text():
                problems.append("结束后未列出修订表现")
            pv2.screenshot(path=str(REPO / "logs" / "2026-12-29-exam-p2-001-desktop-interview.png"))

            # 点评失败降级：展示预置追问与自评清单（拦截点评接口返回 500）
            pv2.route("**/api/interview/grade", lambda r: r.fulfill(
                status=500, content_type="text/plain", body="e2e degrade"))
            pv2.locator("#ivSessBody .iv-grade").first.click()
            pv2.wait_for_function(
                "() => ((document.getElementById('ivSessOut') || {}).innerText || '').includes('预置追问')",
                timeout=15000)
            deg = pv2.locator("#ivSessOut").inner_text()
            if "自评清单" not in deg:
                problems.append("点评失败未展示自评清单")
            pv2.screenshot(path=str(REPO / "logs" / "2026-12-29-exam-p2-001-desktop-degrade.png"))
            pv2.unroute("**/api/interview/grade")

            # 设置页：内容纠错记录（已提醒条目可见）
            pv2.goto(BASE + "/index.html#/settings", wait_until="domcontentloaded",
                     timeout=30000)
            pv2.wait_for_function(
                "() => ((document.getElementById('ccList') || {}).innerText || '')"
                ".includes('E2E 旧结论')", timeout=15000)
            if "已提醒" not in pv2.locator("#ccList").inner_text():
                problems.append("设置页纠错记录未显示已提醒状态")

            # 组卷页模板区：年度变更对照按钮
            pv2.goto(BASE + "/index.html#/paper", wait_until="domcontentloaded",
                     timeout=30000)
            pv2.wait_for_selector("#yearDiffBtn", timeout=15000)
            pv2.locator("#yearDiffBtn").click()
            pv2.wait_for_function(
                "() => ((document.getElementById('yearDiffMsg') || {}).innerText || '').includes('→')",
                timeout=15000)
            if errs:
                problems.append("页面 JS 错误：" + "；".join(errs[:3]))
            pv2.close()

            # 5) 手机：同一情境开练并进入第二轮
            stage = "mobile-interview"
            pv3 = browser.new_page(viewport={"width": 390, "height": 844})
            watch(pv3)
            pv3.add_init_script(INIT_JS)
            pv3.goto(BASE + "/m/#/interview", wait_until="domcontentloaded", timeout=30000)
            pv3.wait_for_selector("#ivScen", timeout=15000)
            pv3.select_option("#ivScen", "nm_county")
            pv3.locator("#ivTimerChk").check()
            pv3.locator("#ivSessStart").click()
            pv3.wait_for_selector("#ivSessA", timeout=15000)
            pv3.fill("#ivSessA", "我先登记地址和漏收时间，老人没有智能手机，我请联络员上门说明。")
            pv3.locator("#ivSessGo").click()
            pv3.wait_for_function(
                "() => ((document.getElementById('ivSessBody') || {}).innerText || '').includes('第 2 轮')",
                timeout=15000)
            body3 = pv3.locator("#ivSessBody").inner_text()
            if "已知事实" not in body3:
                problems.append("手机端未展示已知事实披露")
            pv3.fill("#ivSessRetell", "我先登记地址，马上联系车队，半小时内把联系结果回复您。")
            pv3.locator("#ivSessRetellGo").click()
            pv3.wait_for_function(
                "() => ((document.getElementById('ivSessBody') || {}).innerText || '').includes('改后：')",
                timeout=15000)
            pv3.screenshot(path=str(REPO / "logs" / "2026-12-29-exam-p2-001-mobile-interview.png"))
            pv3.close()

            record(not problems, P2_NAME,
                   "；".join(problems[:6]) if problems else
                   "四情境三轮追问、重复提交幂等、三轮均值 80 与重说对照、重说点评 87 分不覆盖首次成绩、"
                   "计时保存、降级预置追问与自评清单、专题 21 分钟复算与授权范围、示例库三专题自查、"
                   "缺配比年度待核字段与样本年、招录规则与年度变更对照、配置版本恢复、纠错记录新增/已提醒、"
                   "桌面计时/重说/降级/纠错/年度对照、手机事实披露与重说、两端截图均通过")
        except Exception as e:
            record(False, P2_NAME, f"异常[{stage}]：{e}")

        browser.close()


# ---------------------------------------------------------------- main

def main():
    global BASE
    if not SRC_DB.is_file():
        print(f"共享题库不存在：{SRC_DB}（先运行 scripts/build_mobile_assets.py）")
        sys.exit(1)

    proc = None
    try:
        print("=" * 64, flush=True)
        print("  启动 goshor_server 子进程（共享库硬链接入临时目录）", flush=True)
        print("=" * 64, flush=True)
        proc, port = start_server()
        BASE = f"http://127.0.0.1:{port}"
        print(f"  端口 {port}，个人数据目录 {TMP}", flush=True)

        print("=" * 64, flush=True)
        print("  HTTP 冒烟：游客/登录/备份导出", flush=True)
        print("=" * 64, flush=True)
        check_http()

        print("=" * 64, flush=True)
        print("  Playwright 无头浏览器：路由/动画/做题流", flush=True)
        print("=" * 64, flush=True)
        check_browser()
    except Exception as e:
        record(False, "E2E 运行环境", str(e))
    finally:
        stop_server(proc)
        cleanup_tmp()

    print("=" * 64, flush=True)
    if failures:
        print(f"  E2E 未通过：{len(failures)} 项失败", flush=True)
        for name in failures:
            print("   -", name, flush=True)
        sys.exit(1)
    print("  E2E 全部通过", flush=True)
    sys.exit(0)


if __name__ == "__main__":
    main()

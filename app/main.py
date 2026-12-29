"""GOSHORE 本地 Web 服务入口。"""
from __future__ import annotations

import datetime
import html
import json
import mimetypes
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlencode

# PWA（功能 3.1）：.webmanifest 需专用 MIME，否则浏览器拒绝安装
mimetypes.add_type("application/manifest+json", ".webmanifest")

from fastapi import FastAPI, HTTPException, Request, UploadFile
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from . import (
    access,
    ai,
    argument,
    attach,
    cube_vision,
    db,
    essay_rubric,
    exam_bank,
    exam_targets,
    formula_drill,
    importer,
    interview,
    interview_flow,
    interview_session,
    kb,
    knowledge,
    logging_setup,
    note_weak,
    ocr,
    plan_service,
    planner,
    share,
    shenlun_notes,
    speedcalc,
    sync_webdav,
    topics_service,
    variant,
    wordfill,
    xingce_notes,
    zy_notes,
)
from .config import (
    BASE_DIR,
    CONTENT_DB_PATH,
    DATA_DIR,
    GOAL_KEYS,
    REMINDER_KEYS,
    SETTINGS_PATH,
    STATIC_DIR,
    SYNC_KEYS,
    SYNC_REMOTE_DEFAULT,
    exam_targets_patch,
    goal_patch,
    load_settings,
    reminder_patch,
    save_settings,
    sync_patch,
    thinking_patch,
)
from .logging_setup import get_logger

# PDF 导出：把上面拼好的打印页交给 Chromium 渲染（可选依赖，缺失时返回 501）
from .pdf_export import PdfUnavailable, html_to_pdf

# 可打印导出页（G5）：与手机端 goshor_server.py 共用同一份拼装逻辑。
# esc/rich_text 也从这里引入，别再在本模块另写一份（会漂移）。
from .print_export import render_html

log = get_logger(__name__)


# 存储残缺（只剩一半库）时记录原因，lifespan 捕获 StorageBroken 时写入，
# 由 /api/health 暴露出去——排查「题库突然空了」时一眼看到真正原因。
_STORAGE_ERROR: dict[str, str] = {}


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 日志要在任何业务代码之前装好：种子/索引/自检的输出都要落盘
    logging_setup.setup_logging(DATA_DIR / "logs")
    try:
        # 全新安装：先把内置示例题库放到位，免得开箱就是「题库 0 道」。
        # 只在老库/新库都不存在时生效，已有数据的用户完全不受影响。
        if db.seed_sample():
            log.info("已放置内置示例题库（可在「导入」里换成自己的题源）")
        # 初始化用的连接必须显式关闭：sqlite3 连接在 GC 时才释放文件句柄，
        # 不关会在每次启动/每个测试用例后留下 ResourceWarning 和悬挂句柄。
        _init_conn = db.connect()
        try:
            db.init_db(_init_conn)
        finally:
            _init_conn.close()
        # 首次启动自动构建索引（库为空时）
        conn = db.connect()
        n = conn.execute("SELECT COUNT(*) c FROM documents").fetchone()["c"]
        conn.close()
        if n == 0:
            # 首次启动的自动建索引是「锦上添花」：用户没配 vault、vault 很大、
            # 或某个文件解析炸了，都不能让整个服务起不来（窗口会白屏）。
            try:
                db.reindex()
            except Exception as e:  # noqa: BLE001
                log.warning("首次建索引跳过：%s", e)
        _startup_selfcheck()
    except db.StorageBroken as e:
        # 存储残缺时**仍然把服务起起来**：窗口能打开、页面能把这条原因显示给
        # 用户（各数据接口会统一返回 503 + 这个说明）。比进程直接退出、窗口
        # 一闪而过好得多——后者用户只会以为软件坏了。
        log.error("%s\n%s\n%s", "=" * 60, e, "=" * 60)
        _STORAGE_ERROR.clear()
        _STORAGE_ERROR.update(msg=str(e))
    yield
    # 退出前给后台掌握度衰减（建议9）一点时间收尾，避免留下半截批次
    try:
        db.wait_decay_bg(2.0)
    except Exception:  # noqa: BLE001  存储残缺时收尾也可能失败
        log.debug("后台衰减收尾失败", exc_info=True)


def _startup_selfcheck() -> None:
    """启动时自检核心数据接口，失败项记 ERROR，但不阻断启动。

    逐项记录（含通过项，DEBUG 级别）——这样「自检覆盖了哪些项」本身是可观测的，
    新增模块（面试 / 时政）有没有被覆盖，看日志即可确认（建议7）。
    """
    checks = [
        ("题库 facets", lambda: db.facets()),
        ("试卷列表 list_exams", lambda: db.list_exams()),
        ("设置 load_settings", lambda: load_settings()),
        # 建议7：新模块（面试 / 时政）的表可访问性，沿用 facets/list_exams 的检查模式。
        # 空表返回 [] 不算失败——这里只验证「表存在且可查询」，不是验证「有没有内容」。
        ("面试题库 list_interview_questions", lambda: db.list_interview_questions()),
        ("面试分类 interview_category_counts", lambda: db.interview_category_counts()),
        ("时政库 list_shizheng", lambda: db.list_shizheng()),
    ]
    ok, fail = 0, 0
    for name, fn in checks:
        try:
            r = fn()
            if r is None:
                raise RuntimeError("返回 None")
            ok += 1
            # 逐项 INFO（与改造前的 print 同粒度）：新增模块有没有被自检覆盖，
            # 看启动日志就能确认，不用翻源码。
            log.info("自检通过 %s", name)
        except Exception as e:
            fail += 1
            log.error("自检失败 %s：%s", name, e)
    if fail == 0:
        log.info("启动自检 %s/%s 通过 · 全部通过", ok, ok + fail)
    else:
        log.error("启动自检 %s/%s 通过 · %s 项失败", ok, ok + fail, fail)


app = FastAPI(title="GOSHORE 上岸", lifespan=lifespan)


@app.exception_handler(db.StorageBroken)
async def _storage_broken_handler(_request: Request, exc: db.StorageBroken):
    """题库库/个人库只剩一半时，给前端一条能读懂的话，而不是 500 栈。

    桌面窗口里会直接渲染这段文字：用户看到的是「content.db 缺失，怎么恢复」，
    而不是「Internal Server Error」。
    """
    return JSONResponse(
        status_code=503,
        content={"ok": False, "storage_broken": True, "detail": str(exc)},
    )

# ---------------- 局域网访问令牌（默认只开本机，--lan 才开放并要令牌） ----------------

_LOGIN_TEMPLATE = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>GOSHORE · 需要访问令牌</title>
<style>
:root{color-scheme:light}*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:grid;place-items:center;background:#f3efe5;
  font-family:"Noto Serif SC","Songti SC",Georgia,serif;color:#2b2b2b}
.card{width:min(92vw,420px);background:#fffdf7;border:1px solid #d8cfbc;border-radius:14px;
  padding:30px 28px;box-shadow:0 18px 45px rgba(70,55,30,.12)}
h1{font-size:20px;margin:0 0 10px}p{line-height:1.7;font-size:14px;color:#5a5245}
label{display:block;font-size:13px;margin:18px 0 6px;color:#6b5f4b}
input{width:100%;padding:11px 12px;border:1px solid #cfc4ae;border-radius:8px;
  background:#fff;font:inherit;font-size:15px}
button{width:100%;margin-top:16px;padding:11px;border:0;border-radius:8px;
  background:#3d5a45;color:#fff;font:inherit;font-size:15px;cursor:pointer}
.err{background:#fbe9e7;color:#9c2f24;border:1px solid #efc4bd;border-radius:8px;
  padding:10px 12px;font-size:13px;margin:14px 0 0}
.hint{font-size:12px;color:#8a7c66;margin-top:14px;line-height:1.6}
code{background:#f0eadc;padding:1px 5px;border-radius:4px}
</style></head><body><main class="card">
<h1>GOSHORE 需要访问令牌</h1>
<p>这个地址在局域网内开放，必须带上启动时生成的访问令牌才能继续。</p>
__ERROR__
<form method="post" action="/login">
  <input type="hidden" name="next" value="__NEXT__">
  <label for="token">访问令牌</label>
  <input id="token" name="token" type="password" autocomplete="current-password"
         autofocus required placeholder="粘贴启动窗口里的令牌">
  <button type="submit">进入工作台</button>
</form>
<p class="hint">令牌在启动 GOSHORE 的控制台窗口里，环境变量名为
<code>GOSHORE_ACCESS_TOKEN</code>。首次用带 <code>?token=</code> 的地址打开后，
浏览器会记住 30 天，不必重复输入。</p>
</main></body></html>"""


def _login_page(next_path: str, error: str = "") -> str:
    err = f'<p class="err">{html.escape(error)}</p>' if error else ""
    return (_LOGIN_TEMPLATE
            .replace("__ERROR__", err)
            .replace("__NEXT__", html.escape(next_path, quote=True)))


def _set_access_cookie(resp, token: str):
    # 局域网是 HTTP，不能加 Secure（否则手机永远收不到 Cookie）；
    # HttpOnly 防脚本读取，SameSite=Lax 挡住跨站写接口的 CSRF。
    resp.set_cookie(
        access.COOKIE_NAME, token, max_age=access.COOKIE_MAX_AGE,
        httponly=True, samesite="lax", path="/",
    )
    resp.headers.setdefault("Cache-Control", "no-store")
    return resp


def _request_is_local(request: Request) -> bool:
    return access.is_loopback(request.client.host if request.client else None)


def _login_next(request: Request) -> str:
    path = request.url.path or "/"
    rest = [(k, v) for k, v in parse_qsl(request.url.query, keep_blank_values=True) if k != "token"]
    return path + (("?" + urlencode(rest)) if rest else "")


def _deny_lan(request: Request):
    """未配置令牌时的失败关闭：局域网请求一律拒绝，而不是默默放行。"""
    msg = ("局域网访问未配置访问令牌。请用 `python run.py --lan` 启动，"
           "程序会自动生成令牌并打印带令牌的手机地址。")
    if request.url.path.startswith("/api/"):
        return JSONResponse({"ok": False, "detail": msg}, status_code=403)
    return HTMLResponse(
        "<!doctype html><meta charset='utf-8'><title>GOSHORE</title>"
        "<body style='font:16px/1.7 serif;padding:8vw;max-width:720px;margin:auto'>"
        "<h1>局域网访问未启用</h1><p>" + html.escape(msg) + "</p></body>",
        status_code=403,
    )


@app.middleware("http")
async def _access_guard(request: Request, call_next):
    """回环请求直接放行；局域网请求必须持有令牌（未配置则失败关闭）。"""
    if _request_is_local(request):
        # 防 DNS rebinding：绑定 127.0.0.1 时，攻击者域名可解析到回环，
        # 浏览器沿用 evil.example 作为 Host，socket 来源却是 127.0.0.1。
        # 只允许 localhost / IP 字面量，拒绝借回环来源绕过令牌。
        if not access.host_header_allowed(request.headers.get("host")):
            return JSONResponse(
                {"ok": False, "detail": "Host 头不是本机地址，已拒绝（防 DNS rebinding）。"},
                status_code=403,
            )
        return await call_next(request)

    expected = access.access_token()
    path = request.url.path
    # 探活与登录页本身不需要令牌；登录页必须能打开才能输入令牌。
    if path in ("/login", "/api/health"):
        return await call_next(request)
    if not expected:
        return _deny_lan(request)

    supplied = request.cookies.get(access.COOKIE_NAME) or request.headers.get("x-goshore-token")
    query_token = request.query_params.get("token")
    if query_token and access.token_matches(query_token, expected):
        # 首次带 ?token= 打开：种 Cookie 后把 token 从地址栏去掉（不留在历史/Referer）。
        target = path
        rest = [(k, v) for k, v in parse_qsl(request.url.query, keep_blank_values=True)
                if k != "token"]
        if rest:
            target += "?" + urlencode(rest)
        if request.method in ("GET", "HEAD"):
            return _set_access_cookie(RedirectResponse(target, status_code=303), expected)
        return _set_access_cookie(JSONResponse({"ok": True}), expected)

    if access.token_matches(supplied, expected):
        return await call_next(request)

    if path.startswith("/api/"):
        return JSONResponse(
            {"ok": False, "detail": "需要访问令牌：请用启动时打印的带 ?token= 地址打开，或用 X-GOSHORE-Token 请求头。"},
            status_code=401,
        )
    return RedirectResponse("/login?next=" + urlencode({"next": _login_next(request)}), status_code=302)


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    nxt = access.safe_next(request.query_params.get("next"))
    if _request_is_local(request) or access.token_matches(request.cookies.get(access.COOKIE_NAME)):
        return RedirectResponse(nxt, status_code=303)
    if not access.access_token():
        return HTMLResponse(
            _login_page(nxt, "服务端没有配置访问令牌；请用 python run.py --lan 启动。"),
            status_code=503,
        )
    return HTMLResponse(_login_page(nxt))


@app.post("/login", response_class=HTMLResponse)
async def login_submit(request: Request):
    form = await request.form()
    nxt = access.safe_next(form.get("next"))
    token = access.access_token()
    if not token:
        return HTMLResponse(_login_page(nxt, "服务端没有配置访问令牌。"), status_code=503)
    candidate = str(form.get("token") or "")
    if not access.token_matches(candidate, token):
        return HTMLResponse(_login_page(nxt, "令牌不正确，请从启动窗口重新复制。"), status_code=401)
    return _set_access_cookie(RedirectResponse(nxt, status_code=303), token)


# 只保留本机开发地址的 CORS；同源页面本来不需要 CORS。
try:
    from fastapi.middleware.cors import CORSMiddleware
    app.add_middleware(
        CORSMiddleware,
        # 不再放行 Origin: null：任意本地 HTML 文件都能借它调用本机写接口。
        # 同源页面不需要 CORS；这里只保留本机开发地址。
        allow_origins=["http://127.0.0.1:8765", "http://localhost:8765"],
        allow_methods=["GET", "POST", "DELETE"],
        allow_headers=["*"],
    )
except ImportError:  # 依赖被裁剪时降级：没有 CORS 只影响本机开发页
    log.warning("CORSMiddleware 不可用，本机开发页跨源请求将被浏览器拦截")

# 响应压缩。题库类接口的 JSON 里全是重复字段名和中文题干，压缩比极高
# （实测 23k 题库：`/api/wrong-book` 3.53MB → 332KB，9.4×；`/api/cards`
# 1.03MB → 350KB；`/api/history` 41KB → 5KB）。手机上这直接决定弱网下
# 是「秒开」还是「转圈十秒」。阈值 1KB 以下不压（头部开销大于收益）。
try:
    from starlette.middleware.gzip import GZipMiddleware
    app.add_middleware(GZipMiddleware, minimum_size=1024)
except ImportError:  # 老版本 Starlette 没有该中间件：功能可用，只是流量变大
    log.warning("GZipMiddleware 不可用，响应将不再压缩（弱网下明显变慢）")


@app.middleware("http")
async def _security_headers(request: Request, call_next):
    """给所有响应补最低限度的浏览器安全头。

    - `X-Frame-Options: DENY`：防点击劫持（令牌 Cookie 在跨站 iframe 里通常
      不会发送，但不能把纵深防御押在 SameSite 上）。
    - `Referrer-Policy: no-referrer`：`?token=` 首次登录即使被重定向，也不把
      地址经 Referer 带给第三方。
    - `X-Content-Type-Options: nosniff`：避免上传/静态文件被嗅探成脚本。
    """
    resp = await call_next(request)
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    return resp


@app.get("/api/health")
def api_health():
    """轻量探活：演示页用它发现本地服务实际使用的端口。

    `storage` 顺带暴露存储形态（split / legacy / broken），排查「题库突然空了」
    时不用再去翻日志：broken 就是 content.db 丢了，不是数据被删。
    """
    try:
        state = db.split_state()
    except Exception:  # noqa: BLE001  探活接口不能因为存储异常而 500
        state = "unknown"
    out = {"ok": True, "app": "goshore", "storage": state}
    if _STORAGE_ERROR.get("msg"):
        out["storage_error"] = _STORAGE_ERROR["msg"]
    return out


# ---------------- 一键拉起模拟器 APP ----------------

_OPEN_APP_LOCK = threading.Lock()
_OPEN_APP = {"state": "idle", "msg": "", "started": 0.0}
_EMULATOR_BOOT_TIMEOUT = 300.0      # 冷启动模拟器最长等待（秒）
_MUMU_BOOT_TIMEOUT = 180.0          # 冷启动 MuMu 模拟器最长等待（秒）
_MUMU_ADB_PORTS = (16384, 7555)     # MuMu 12/15 与 MuMu 6 的 adb 端口
_BAT_TIMEOUT = 180.0                # 安装 APK + 拉起 Activity 的兜底超时


def _first_existing(paths):
    for p in paths:
        if not p:
            continue
        try:
            if Path(p).exists():
                return Path(p)
        except OSError:
            continue
    return None


def _sdk_roots():
    """候选 SDK 根目录：仓库内置 → 环境变量 → 用户默认安装位置。"""
    roots = [BASE_DIR / ".android-sdk"]
    for key in ("ANDROID_SDK_ROOT", "ANDROID_HOME"):
        val = os.environ.get(key)
        if val:
            roots.append(Path(val))
    local = os.environ.get("LOCALAPPDATA")
    if local:
        roots.append(Path(local) / "Android" / "Sdk")
    return roots


def _adb_path():
    found = _first_existing(
        [Path(r"D:\platform-tools-latest-windows\platform-tools\adb.exe")]
        + [r / "platform-tools" / "adb.exe" for r in _sdk_roots()]
    )
    if found:
        return found
    which = shutil.which("adb")
    return Path(which) if which else None


def _emulator_path():
    found = _first_existing([r / "emulator" / "emulator.exe" for r in _sdk_roots()])
    if found:
        return found
    which = shutil.which("emulator")
    return Path(which) if which else None


def _mumu_cli():
    """网易 MuMu 模拟器的命令行工具；装了就能用它拉起安卓实例。"""
    cands = []
    home = os.environ.get("MUMU_HOME")
    if home:
        cands.append(Path(home) / "nx_main" / "mumu-cli.exe")
    for drive in ("C:", "D:", "E:", "F:"):
        for base in ("Program Files", "Program Files (x86)"):
            # 必须带分隔符：Path("D:") / "x" 得到的是盘符相对路径 "D:x"
            cands.append(Path(f"{drive}\\{base}\\Netease\\MuMu\\nx_main\\mumu-cli.exe"))
    return _first_existing(cands)


def _mumu_launch(cli):
    """拉起 MuMu 的 0 号实例（已在运行时不报错）。"""
    try:
        proc = _run([str(cli), "control", "--vmindex", "0", "launch"],
                    timeout=90, cwd=str(cli.parent))
    except Exception:
        return False
    out = (proc.stdout or b"").decode("utf-8", "ignore")
    return '"errcode": 0' in out or proc.returncode == 0


def _mumu_connect(adb, deadline, elapsed):
    """MuMu 启动后逐端口 adb connect，直到设备就绪并开机完成。"""
    while time.time() < deadline:
        for port in _MUMU_ADB_PORTS:
            try:
                _run([str(adb), "connect", f"127.0.0.1:{port}"], timeout=15)
            except (OSError, subprocess.SubprocessError) as e:
                # 端口没起来时 adb connect 必然失败，这是等待循环的正常路径，
                # 但 DEBUG 级别留一行，排查「模拟器一直连不上」时能看出试过哪些端口。
                log.debug("adb connect 127.0.0.1:%s 失败：%s", port, e)
        found = _devices(adb)
        if found and _boot_completed(adb, found[0]):
            return found[0]
        _set_open_state("booting", f"MuMu 模拟器正在启动… 已等待 {elapsed()} 秒")
        time.sleep(4)
    return None


def _run(cmd, timeout=30, **kw):
    return subprocess.run(cmd, capture_output=True, timeout=timeout, **kw)


def _devices(adb):
    """处于 device 状态（已连接且已授权）的序列号列表。"""
    try:
        proc = _run([str(adb), "devices"], timeout=20)
    except Exception:
        return []
    out = (proc.stdout or b"").decode("utf-8", "ignore")
    serials = []
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            serials.append(parts[0])
    return serials


def _boot_completed(adb, serial):
    try:
        proc = _run([str(adb), "-s", serial, "shell", "getprop", "sys.boot_completed"],
                    timeout=15)
        return (proc.stdout or b"").decode("utf-8", "ignore").strip() == "1"
    except Exception:
        return False


def _list_avds(emu):
    try:
        proc = _run([str(emu), "-list-avds"], timeout=25, cwd=str(emu.parent))
        out = (proc.stdout or b"").decode("utf-8", "ignore")
        return [ln.strip() for ln in out.splitlines()
                if ln.strip() and not ln.strip().startswith("INFO")]
    except Exception:
        return []


def _set_open_state(state, msg):
    with _OPEN_APP_LOCK:
        _OPEN_APP["state"] = state
        _OPEN_APP["msg"] = msg


def _apk_path():
    """优先用 dist 下最新的发布 APK，其次退到构建产物。"""
    cands = []
    dist = BASE_DIR / "dist"
    if dist.is_dir():
        try:
            cands.extend(sorted(dist.glob("goshor-*.apk"),
                                key=lambda p: p.stat().st_mtime, reverse=True))
        except OSError:
            pass
    cands.append(BASE_DIR / "android" / "app" / "build" / "outputs" / "apk" / "debug" / "app-debug.apk")
    return _first_existing(cands)


def _launch_apk(adb, serial):
    """装 APK（未安装时）并拉起 MainActivity。"""
    installed = False
    try:
        proc = _run([str(adb), "-s", serial, "shell", "pm", "list", "packages",
                     "com.goshor.app"], timeout=30)
        installed = "com.goshor.app" in (proc.stdout or b"").decode("utf-8", "ignore")
    except (OSError, subprocess.SubprocessError) as e:
        # 查不到就当没装，走安装分支；这是安全的降级方向
        log.debug("查询已安装包失败，按未安装处理：%s", e)
    if not installed:
        apk = _apk_path()
        if apk is None:
            return False, "找不到可安装的 APK（dist/goshor-*.apk 或 app-debug.apk）"
        try:
            _run([str(adb), "-s", serial, "install", "-r", "-d", str(apk)],
                 timeout=_BAT_TIMEOUT)
        except subprocess.TimeoutExpired:
            return False, "APK 安装超时（约 286 MB），请稍后重试"
        except Exception as exc:
            return False, f"APK 安装失败：{exc}"
    try:
        proc = _run([str(adb), "-s", serial, "shell", "am", "start", "-n",
                     "com.goshor.app/.MainActivity"], timeout=60)
    except Exception as exc:
        return False, f"启动 APP 失败：{exc}"
    out = ((proc.stdout or b"") + (proc.stderr or b"")).decode("utf-8", "ignore")
    if "Error" in out or "Exception" in out:
        return False, f"启动 APP 失败：{out.strip()[:120]}"
    return True, "APP 已启动"


def _open_app_worker():
    try:
        _open_app_pipeline()
    except Exception as exc:            # 后台线程不得静默死掉
        _set_open_state("error", f"启动流程异常：{exc}")


def _boot_avd(adb, elapsed):
    """退回 Android SDK 自带模拟器；失败时把原因写进状态并返回 None。"""
    emu = _emulator_path()
    if emu is None:
        _set_open_state("error", "未找到可用的安卓模拟器（MuMu 或 emulator.exe），请先安装其中之一")
        return None
    avds = _list_avds(emu)
    if not avds:
        _set_open_state("error", "没有可用的安卓虚拟设备（AVD），请先在 Android Studio 中创建")
        return None
    avd = avds[0]
    _set_open_state("booting", f"正在启动模拟器「{avd}」，首次启动约需 1-3 分钟…")
    try:
        subprocess.Popen(
            [str(emu), "-avd", avd, "-no-snapshot", "-no-audio",
             "-gpu", "swiftshader_indirect"],
            cwd=str(emu.parent),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
    except Exception as exc:
        _set_open_state("error", f"模拟器启动失败：{exc}")
        return None
    deadline = time.time() + _EMULATOR_BOOT_TIMEOUT
    while time.time() < deadline:
        time.sleep(3)
        found = _devices(adb)
        if found and _boot_completed(adb, found[0]):
            return found[0]
        _set_open_state("booting", f"正在启动模拟器「{avd}」… 已等待 {elapsed()} 秒")
    _set_open_state("error",
                    f"模拟器 {int(_EMULATOR_BOOT_TIMEOUT)} 秒内未完成启动。"
                    "若模拟器窗口一出现即无响应，说明本机 Android Emulator 引擎异常，"
                    "请重装 emulator 包，或改用其他模拟器（如 MuMu）／网页版。")
    return None


def _open_app_pipeline():
    adb = _adb_path()
    if adb is None:
        _set_open_state("error", "未找到 adb，请安装 Android platform-tools")
        return
    try:
        _run([str(adb), "start-server"], timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        # start-server 失败后 _devices() 大概率也拿不到设备，后续会给出
        # 「未检测到设备」的提示；这里记一条便于区分「adb 本身坏了」。
        log.debug("adb start-server 失败：%s", e)

    def elapsed():
        return int(time.time() - _OPEN_APP["started"])

    serials = _devices(adb)
    serial = serials[0] if serials else None

    if not serial:
        # 优先用 MuMu：它比 Android SDK 自带模拟器启动快、兼容性好
        cli = _mumu_cli()
        if cli is not None:
            _set_open_state("booting", "正在启动 MuMu 模拟器…")
            if _mumu_launch(cli):
                serial = _mumu_connect(adb, time.time() + _MUMU_BOOT_TIMEOUT, elapsed)
            if not serial:
                _set_open_state("booting", "MuMu 未能启动，尝试 Android 虚拟设备（AVD）…")
        if not serial:
            serial = _boot_avd(adb, elapsed)
        if not serial:
            return

    _set_open_state("launching", f"设备已就绪（{serial}），正在安装并打开 APP…")
    ok, msg = _launch_apk(adb, serial)
    _set_open_state("done" if ok else "error", msg)


@app.post("/api/open_app")
def api_open_app(request: Request):
    """异步拉起模拟器 + APP。立即返回，进度用 /api/open_app/status 轮询。

    只允许本机触发：这个接口会执行 adb / 启动模拟器，属于本机进程控制；
    即使局域网请求持有访问令牌，也不该让手机端遥控电脑上的模拟器。
    """
    if not _request_is_local(request):
        raise HTTPException(403, "该操作只能在运行服务的电脑上执行")
    with _OPEN_APP_LOCK:
        state = str(_OPEN_APP["state"])
        if state in ("booting", "launching"):
            started = float(_OPEN_APP["started"])
            return {"ok": True, "state": state, "msg": str(_OPEN_APP["msg"]),
                    "elapsed": int(time.time() - started), "reused": True}
        _OPEN_APP["state"] = "booting"
        _OPEN_APP["msg"] = "正在检查设备…"
        _OPEN_APP["started"] = time.time()
    threading.Thread(target=_open_app_worker, daemon=True).start()
    return {"ok": True, "state": "booting", "msg": "正在检查设备…",
            "elapsed": 0, "reused": False}


@app.get("/api/open_app/status")
def api_open_app_status():
    """返回当前拉起进度：idle / booting / launching / done / error。"""
    with _OPEN_APP_LOCK:
        state = str(_OPEN_APP["state"])
        msg = str(_OPEN_APP["msg"])
        started = float(_OPEN_APP["started"])
    return {"ok": state in ("booting", "launching", "idle", "done"),
            "state": state, "msg": msg,
            "elapsed": int(time.time() - started) if started else 0}


# ---------------- 题库 ----------------

@app.get("/api/facets")
def api_facets():
    return db.facets()


class SearchIn(BaseModel):
    q: str = ""
    kind: str = ""
    module: str = ""
    daclass: str = ""
    region: str = ""
    year: str = ""
    page: int = 1
    page_size: int = 20


@app.post("/api/search")
def api_search(b: SearchIn):
    rows, total = db.search_docs(
        q=b.q, kind=b.kind, module=b.module, daclass=b.daclass,
        region=b.region, year=b.year, page=b.page, page_size=b.page_size,
    )
    return {"items": rows, "total": total, "page": b.page}


@app.get("/api/doc/{doc_id}")
def api_doc(doc_id: int):
    d = db.get_doc(doc_id)
    if not d:
        raise HTTPException(404)
    return d


class BatchDocsIn(BaseModel):
    ids: list[int]


@app.post("/api/docs/batch")
def api_docs_batch(b: BatchDocsIn):
    """批量获取题目详情（用于组卷/套卷加载，减少并发请求）"""
    return {"items": db.get_docs_batch(b.ids)}


@app.get("/api/doc-by-qid/{qid}")
def api_doc_by_qid(qid: str):
    did = db.doc_id_by_qid(qid)
    if did is None:
        raise HTTPException(404)
    return {"doc_id": did}


class AnswerIn(BaseModel):
    doc_id: int
    selected: str = ""
    # 三态：true/false 正常判分；null（或省略）= 题库缺正确选项，不计分。
    # 默认 None 而不是 False，避免旧客户端漏传时把“不知道”误判成错。
    correct: bool | None = None
    ms: int = 0
    guessed: bool = False


@app.post("/api/answer")
def api_answer(b: AnswerIn):
    db.add_answer(b.doc_id, b.selected, b.correct, b.ms, b.guessed)
    return {"ok": True}


class BatchAnswerIn(BaseModel):
    items: list[AnswerIn] = []
    session_id: str = ""


@app.post("/api/answer/batch")
def api_answer_batch(b: BatchAnswerIn):
    """考场模式：交卷时一次性落库本卷全部作答（延迟结算，不再一题一判）。

    EXAM-P0-002：支持开卷会话 session_id，实现交卷幂等重试、首答报告与
    交卷成功后自动解除对应版本留卷。
    """
    return db.add_answers_batch(b.items, b.session_id)


class MarkIn(BaseModel):
    doc_id: int
    mark: str = ""


@app.post("/api/mark")
def api_mark(b: MarkIn):
    db.set_mark(b.doc_id, b.mark)
    return {"ok": True}


@app.post("/api/reindex")
def api_reindex():
    return db.reindex()


@app.post("/api/difficulty/tag")
def api_difficulty_tag():
    """手动触发难度批量打标（关键词启发式）。"""
    return db.tag_difficulty_batch()


# ---------------- 图片代理（限定 vault 内） ----------------

# 只放行真正的图片类型：vault 里可能混着 md / json / zip，不能让 /img 变成文件读取器。
_IMG_SUFFIXES = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg", ".avif", ".ico",
})


@app.get("/img")
def api_img(path: str):
    import urllib.parse
    import zipfile
    path = urllib.parse.unquote(path)
    # 只代理图片：vault 里还可能躺着 md 原文与备份，不该经此接口外泄。
    if Path(path).suffix.lower() not in _IMG_SUFFIXES:
        raise HTTPException(403)
    if ".." in path.replace("\\", "/").split("/"):
        raise HTTPException(403)
    raw = (load_settings().get("vault_path") or "").strip()
    if raw:
        vault = Path(raw).resolve()
        if vault.is_dir():
            fp = (vault / path).resolve()
            try:
                fp.relative_to(vault)
            except ValueError:
                raise HTTPException(403)
            if fp.is_file():
                return FileResponse(fp)
    # 未配置 vault 或 vault 里没有时，回退读取随包示例配图压缩包：
    # 干净安装的桌面版也能打开示例库里的图片题，且不向用户目录解压。
    member = path.replace("\\", "/").lstrip("/")
    if member and ".." not in member.split("/"):
        try:
            if db.SAMPLE_IMG_ZIP_PATH.is_file():
                with zipfile.ZipFile(db.SAMPLE_IMG_ZIP_PATH) as zf:
                    try:
                        data = zf.read(member)
                    except KeyError:
                        data = None
                if data is not None:
                    media = mimetypes.guess_type(member)[0] or "application/octet-stream"
                    return Response(content=data, media_type=media)
        except (OSError, zipfile.BadZipFile):
            log.warning("读取示例配图失败：%s", path)
    if not raw:
        raise HTTPException(404, "尚未设置题库源目录")
    if not Path(raw).resolve().is_dir():
        raise HTTPException(404, "题库源目录不存在")
    raise HTTPException(404)


# ---------------- 安卓安装包下载 ----------------

@app.get("/api/app-apk")
def api_app_apk():
    # APK 是程序产物，不是用户数据：DATA_DIR 现在可能落在 LOCALAPPDATA，
    # 不能再用 DATA_DIR.parent 反推程序目录。冻结版 BASE_DIR 是 exe 所在目录：
    # exe 在仓库根时 APK 在 BASE_DIR/dist；本机开发时 exe 本身就在 dist 里，
    # 此时 APK 与 exe 同级，所以两个位置都要找。
    search_dirs = [BASE_DIR / "dist", BASE_DIR]
    # 归档名带日期（goshor-20261021.apk），旧脚本/旧文档仍可能产出 goshor.apk。
    # 两者都接受，取修改时间最新的一个，避免页面上的下载链接因改名而 404。
    candidates = []
    for folder in dict.fromkeys(search_dirs):
        if folder.is_dir():
            candidates.extend(p for p in folder.glob("goshor*.apk") if p.is_file())
    if not candidates:
        raise HTTPException(404, "APK 尚未构建")
    fp = max(candidates, key=lambda p: p.stat().st_mtime)
    return FileResponse(fp, filename=fp.name,
                        media_type="application/vnd.android.package-archive")


# ---------------- AI 讲题 ----------------

class ExplainIn(BaseModel):
    doc_id: int
    mode: str = "deep"            # quick / deep / stuck
    stuck: dict | None = None
    ask: str = ""
    history: list[dict] = []


@app.post("/api/ai/explain")
async def api_explain(b: ExplainIn, request: Request):
    doc = db.get_doc(b.doc_id)
    if not doc:
        raise HTTPException(404)

    stuck_key = ""
    if b.mode == "stuck" and b.stuck:
        stuck_key = json.dumps({"s": b.stuck.get("selected"), "step": b.stuck.get("step")}, ensure_ascii=False, sort_keys=True)

    # 首讲命中缓存直接流式复现（追问不缓存）
    if not b.history:
        cached = db.get_explain_cache(b.doc_id, b.mode, stuck_key)
        if cached:
            async def replay():
                yield f"data: {json.dumps({'type': 'delta', 'text': cached}, ensure_ascii=False)}\n\n"
                yield f"data: {json.dumps({'type': 'done', 'text': ''}, ensure_ascii=False)}\n\n"
            return StreamingResponse(replay(), media_type="text/event-stream")

    if not b.history:
        messages = ai.build_first_messages(doc, b.mode, b.stuck)
    else:
        messages = [{"role": "system", "content": ai.SYSTEM_PROMPT}]
        messages += b.history
        if b.ask:
            messages.append({"role": "user", "content": b.ask})

    # 收集首讲内容用于缓存
    buffer: list[str] = []

    async def gen():
        aborted = False
        async for kind, payload in ai.stream_chat(messages):
            # 前端点「停止」会断开 SSE；这里随即退出，async-for 关闭上游生成器，
            # httpx 连接一起释放，避免用户已经不看了还在计费
            if await request.is_disconnected():
                aborted = True
                break
            if kind == "delta":
                buffer.append(payload)
            yield f"data: {json.dumps({'type': kind, 'text': payload}, ensure_ascii=False)}\n\n"
        # 只缓存讲完的首讲；被中止的半截内容不进缓存
        if not aborted and not b.history and buffer:
            db.set_explain_cache(b.doc_id, b.mode, stuck_key, "".join(buffer))

    return StreamingResponse(gen(), media_type="text/event-stream")


class AskIn(BaseModel):
    messages: list[dict] = []
    # 答疑输入框旁的「深度思考」按钮：按次覆盖设置项，None = 沿用设置
    think: bool | None = None


# 含 3 张压缩图的 JSON 通常 < 6 MB；这里挡住超大请求体，避免在解析阶段
# 就被恶意客户端用几百 MB 的 base64 拖垮本地进程。
ASK_MAX_BODY_BYTES = 24 * 1024 * 1024


@app.post("/api/ai/ask")
async def api_ai_ask(b: AskIn, request: Request):
    """自由提问 AI 答疑：与做题无关，历史存前端 localStorage，服务端不落库。"""
    try:
        length = int(request.headers.get("content-length") or 0)
    except (TypeError, ValueError):
        length = 0
    if length > ASK_MAX_BODY_BYTES:
        raise HTTPException(413, "问题内容过大，请减少图片数量或压缩后重试")
    try:
        msgs, use_vision = ai.normalize_ask_messages(b.messages)
    except ValueError as e:
        raise HTTPException(400, str(e))
    messages = [{"role": "system", "content": ai.ASK_SYSTEM}] + msgs

    # 本机知识底稿：行测/申论方法论（按模块路由）+ 时政（命中关键词才给）
    # + 个人错题本（命中关键词才给）+ 题库家底（问库规模时才给）。拼在最后一条
    # 用户消息尾部，不动 system 前缀，系统提示的缓存命中不受影响。
    blocks = [x for x in (ai.ask_xingce_block(msgs), ai.ask_shenlun_block(msgs),
                          ai.ask_shizheng_block(msgs), ai.ask_wrong_block(msgs),
                          ai.ask_library_block(msgs)) if x]
    # 本机证据：既拼进提示词（模型必须引用），又推给前端折叠块（用户能核对）。
    # 与方法论底稿分开收集——底稿是方法，证据是可核对的实测值。
    evidence: list[dict] = []
    # 题型思考框架：从 知识点综合/ 的整理讲义提炼，放在最前面，先定解题顺序
    frame = ai.ask_thinkframe(msgs)
    if frame:
        blocks.insert(0, frame["text"])
        evidence.append(frame)
    if ai.has_image(msgs):
        graph = ai.ask_graph_block()
        if graph:
            blocks.append(graph)
        # 黑白格九宫格：本机像素转写 + 确定性求解，优先于通用特征统计
        grid = ai.ask_grid_block(msgs)
        if grid:
            blocks.append(grid)
            evidence.append({"title": "黑白格本机像素转写与求解（点开核对）", "text": grid})
        else:
            feat = ai.ask_figfeat_block(msgs)
            if feat:
                blocks.append(feat)
                evidence.append({"title": "图形特征本机像素统计（点开核对）", "text": feat})
    calc = ai.ask_datacalc_block(msgs)
    if calc:
        blocks.append(calc)
        evidence.append({"title": "资料分析本机复算（点开核对算式）", "text": calc})
    mark = ai.ask_textmark_block(msgs)
    if mark:
        blocks.append(mark)
        evidence.append({"title": "言语/逻辑结构标记（点开核对句号）", "text": mark})
    if blocks:
        extra = "\n\n".join(blocks)
        last = messages[-1]
        if isinstance(last.get("content"), str):
            last["content"] = last["content"] + "\n\n" + extra
        elif isinstance(last.get("content"), list):
            last["content"] = last["content"] + [{"type": "text", "text": extra}]

    async def gen():
        # 证据先于回答推送：用户可在模型开口前核对本机算出的东西
        for ev in evidence:
            payload = {"type": "evidence", "title": ev["title"], "text": ev["text"]}
            yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
        async for kind, payload in ai.stream_chat(messages, use_vision=use_vision,
                                                  think_on=b.think):
            # 用户点「停止」断开后立刻收手（见 api_explain 同款说明）
            if await request.is_disconnected():
                break
            if kind == "error":
                # 失败原因落盘：前端只显示一句提示，排查「想了很久然后失败」看日志
                log.warning("答疑失败（看图=%s，深度思考=%s）：%s",
                            use_vision, b.think, str(payload)[:300])
            yield f"data: {json.dumps({'type': kind, 'text': payload}, ensure_ascii=False)}\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream")


# ---------------- AI 答疑会话（保存 / 历史 / 继续 / 导出） ----------------

class AiSessionIn(BaseModel):
    title: str = ""
    messages: list[dict] = []


@app.get("/api/ai/sessions")
def api_ai_sessions():
    return {"items": db.list_ai_sessions()}


@app.get("/api/ai/sessions/{sid}")
def api_ai_session(sid: int):
    it = db.get_ai_session(sid)
    if not it:
        raise HTTPException(404, "会话不存在或已被删除")
    return it


@app.post("/api/ai/sessions")
def api_ai_session_new(b: AiSessionIn):
    return db.create_ai_session(b.title, b.messages)


@app.put("/api/ai/sessions/{sid}")
def api_ai_session_save(sid: int, b: AiSessionIn):
    it = db.save_ai_session(sid, b.messages, b.title or None)
    if not it:
        raise HTTPException(404, "会话不存在或已被删除")
    return it


@app.delete("/api/ai/sessions/{sid}")
def api_ai_session_delete(sid: int):
    if not db.delete_ai_session(sid):
        raise HTTPException(404, "会话不存在或已被删除")
    return {"ok": True}


class GuideIn(BaseModel):
    doc_id: int
    answer: str = ""
    history: list[dict] = []


@app.post("/api/ai/guide")
async def api_ai_guide(b: GuideIn, request: Request):
    """2.5 苏格拉底式引导讲题：连续追问，最多 GUIDE_MAX_ROUNDS 轮后必给解析。"""
    doc = db.get_doc(b.doc_id)
    if not doc:
        raise HTTPException(404)
    round_no = sum(1 for m in b.history if m.get("role") == "assistant") + 1
    force = round_no >= ai.GUIDE_MAX_ROUNDS
    messages = ai.build_guide_messages(doc, b.history, b.answer, round_no, force)
    buffer: list[str] = []

    async def gen():
        aborted = False
        async for kind, payload in ai.stream_chat(messages):
            if await request.is_disconnected():
                aborted = True
                break
            if kind == "delta":
                buffer.append(payload)
            yield _sse({"type": kind, "text": payload})
        if aborted:
            return
        parsed = ai.parse_guide_output("".join(buffer), round_no, force)
        yield _sse({"type": "result", "data": parsed})

    return StreamingResponse(gen(), media_type="text/event-stream")


# ---------------- 附件解析与图片识别 ----------------

# 文件走 base64 JSON 而不是 multipart：安卓端 goshor_server 是手写 HTTP 服务，
# 自己实现 multipart 边界切分不值当，而既有图片上传本来就是 base64 这一套。
# 6 MB 文件 base64 后约 8 MB，这里挡到 12 MB 留余量。
ATTACH_MAX_BODY_BYTES = 12 * 1024 * 1024


class FileExtractIn(BaseModel):
    name: str = ""
    data_url: str = ""


@app.post("/api/file/extract")
def api_file_extract(b: FileExtractIn, request: Request):
    """上传 txt/md/docx/pdf → 纯文本，供 AI 答疑与申论批改使用。

    同步路由：解析是 CPU 活（unzip + XML），走线程池不占事件循环。
    """
    try:
        length = int(request.headers.get("content-length") or 0)
    except (TypeError, ValueError):
        length = 0
    if length > ATTACH_MAX_BODY_BYTES:
        raise HTTPException(413, "文件太大，请控制在 6 MB 以内")
    try:
        return attach.extract(b.name, b.data_url)
    except ValueError as e:
        raise HTTPException(400, str(e))


class OcrIn(BaseModel):
    image: str = ""
    mode: str = "general"


@app.post("/api/ocr")
async def api_ocr(b: OcrIn):
    """图片识别文字：申论手写作答拍照、题目/材料截图。"""
    try:
        return await ocr.recognize(b.image, load_settings(), b.mode)
    except ValueError as e:
        raise HTTPException(400, str(e))


# ---------------- 折纸盒·拍照录题 ----------------

class CubeRecognizeIn(BaseModel):
    image: str = ""


@app.post("/api/cube/recognize")
async def api_cube_recognize(b: CubeRecognizeIn):
    try:
        return await cube_vision.recognize_net(b.image, load_settings())
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:  # 网络/服务端异常兜底
        raise HTTPException(502, f"识别服务调用失败：{e}")


# ---------------- 速算 ----------------

class SpeedIn(BaseModel):
    config: dict = {}
    n: int = 10


@app.post("/api/speed/generate")
def api_speed_generate(b: SpeedIn):
    return {"items": speedcalc.generate(b.config, b.n)}


class SpeedResultIn(BaseModel):
    config: dict = {}
    total: int
    correct: int
    avg_ms: int
    details: list[dict] = []     # [{type, correct, ms}]


@app.post("/api/speed/result")
def api_speed_result(b: SpeedResultIn):
    db.add_speed_round(b.config, b.total, b.correct, b.avg_ms, b.details)
    return {"ok": True}


@app.get("/api/speed/type-stats")
def api_speed_type_stats():
    return {"items": db.speed_type_stats()}


@app.get("/api/speed/history")
def api_speed_history():
    return {"items": db.speed_history()}


# ---------------- 资料分析列式专项 ----------------

class FormulaIn(BaseModel):
    config: dict = {}
    n: int = 10


@app.post("/api/formula/generate")
def api_formula_generate(b: FormulaIn):
    types = b.config.get("types") or []
    n = max(5, min(30, b.n))
    return {"items": formula_drill.generate(types, n)}


class FormulaResultIn(BaseModel):
    config: dict = {}
    total: int
    correct: int
    avg_ms: int
    details: list[dict] = []


@app.post("/api/formula/result")
def api_formula_result(b: FormulaResultIn):
    db.add_formula_round(b.config, b.total, b.correct, b.avg_ms, b.details)
    return {"ok": True}


@app.get("/api/formula/type-stats")
def api_formula_type_stats():
    return {"items": db.formula_type_stats()}


@app.get("/api/formula/history")
def api_formula_history():
    return {"items": db.formula_history()}


# ---------------- 学习数据 ----------------

@app.get("/api/stats")
def api_stats():
    st = load_settings()
    # G2 每日目标：目标值从设置读入，stats 顺带返回今日进度环所需的一切
    out = db.stats_overview(
        int(st.get("daily_goal_questions") or 0),
        int(st.get("daily_goal_minutes") or 0))
    # N3 考试倒计时：顺带带上考试日期与剩余天数，首页一次请求即可渲染横幅
    exam_date = st.get("exam_date", "") or ""
    out["exam_date"] = exam_date
    out["days_left"] = db.exam_days_left(exam_date)
    return out


@app.get("/api/history")
def api_history(limit: int = 100, offset: int = 0):
    """做题历史记录（含题目信息）"""
    return db.answer_history(min(500, limit), offset)


@app.get("/api/time-analysis")
def api_time_analysis():
    """G1 单题用时分析：各模块均时/中位/超时，最慢 Top10，会做但超时清单。"""
    return db.time_analysis()


@app.get("/api/report/weekly")
def api_weekly_report(target: str = "all"):
    """每周学习诊断报告：本周 vs 上周，模块对比/薄弱考点/规则化建议。

    EXAM-P1-002：`target=all|guokao|neimenggu` 切换分目标视图（历史按作答时快照归属）。
    """
    return plan_service.weekly_report_payload(target)


@app.get("/api/wrong-book")
def api_wrong_book(limit: int = 0):
    """错题本列表。`limit<=0`（默认）返回全量，兼容旧前端。"""
    return {"items": db.list_wrong_book(limit)}


class DocIdIn(BaseModel):
    doc_id: int


@app.post("/api/wrong-book/dismiss")
def api_wrong_book_dismiss(b: DocIdIn):
    """把一道题移出错题本。"""
    db.dismiss_wrong_book(b.doc_id)
    return {"ok": True}


@app.post("/api/wrong-book/restore")
def api_wrong_book_restore(b: DocIdIn):
    """把一道题重新放回错题本。"""
    db.restore_wrong_book(b.doc_id)
    return {"ok": True}


@app.get("/api/review/dashboard")
def api_review_dashboard():
    return db.review_dashboard()


@app.get("/api/marks")
def api_marks():
    return {"items": db.list_marks()}


@app.get("/api/my-documents")
def api_my_documents():
    """我的题库：当前账号导入的私有题目。"""
    return {"items": db.list_my_documents()}


@app.delete("/api/my-documents/{doc_id}")
def api_my_document_delete(doc_id: int):
    """从我的题库删除一条私有题目。"""
    if not db.delete_my_document(doc_id):
        raise HTTPException(404, "题目不存在")
    return {"ok": True}


@app.get("/api/kaodian-list")
def api_kaodian_list():
    return {"items": db.kaodian_list()}


@app.get("/api/kaodian-tree")
def api_kaodian_tree(module: str = "判断推理"):
    """判断专项：某模块真题考点两级树（大类/细分，带题数）。"""
    return {"items": db.kaodian_tree(module)}


@app.get("/api/zy/notes")
def api_zy_notes():
    """综应考点知识库：C类综应知识体系静态数据。"""
    return {"ok": True, "data": zy_notes.NOTES}


def _notes_slice(notes: dict, group: str) -> dict:
    """按模块裁剪速查数据（E-3）；group 为空或不存在时返回全量，行为向后兼容。"""
    if not group:
        return notes
    hit = [g for g in notes.get("groups", []) if g.get("key") == group]
    if not hit:
        return notes
    out = {k: v for k, v in notes.items() if k != "groups"}
    out["groups"] = hit
    return out


@app.get("/api/xc/notes")
def api_xc_notes(group: str = ""):
    """O2 行测速查手册：公式 / 规律 / 速算技巧静态数据（与移动端同源）。

    `group` 可选，用于按模块取数（E-3）；不带参数时返回全量。
    """
    return {"ok": True, "data": _notes_slice(xingce_notes.NOTES, group)}


@app.get("/api/sl/notes")
def api_sl_notes(group: str = ""):
    """申论速查手册：五大题型方法与答题框架静态数据（与移动端同源）。"""
    return {"ok": True, "data": _notes_slice(shenlun_notes.NOTES, group)}


@app.get("/api/notes/weak")
def api_notes_weak():
    """速查回流（L-3）：错题与申论扣分点映射到考点，无数据时返回空表。"""
    return {"ok": True, "data": note_weak.build()}


@app.get("/api/kb/modules")
def api_kb_modules():
    """知识点综合：模块列表（政治理论 / 常识·法律 / 常识·文史 …）。"""
    return {"ok": True, "items": kb.modules()}


@app.get("/api/kb/list")
def api_kb_list(q: str = "", module: str = "", page: int = 1, size: int = 20):
    """知识点列表/搜索：标题命中权重高于正文。"""
    items, total = kb.query(q=q, module=module, page=page, size=size)
    return {"ok": True, "items": items, "total": total, "page": page}


@app.get("/api/kb/item/{item_id}")
def api_kb_item(item_id: str):
    it = kb.get(item_id)
    if not it:
        raise HTTPException(404)
    return {"ok": True, "data": it}


class PaperIn(BaseModel):
    module: str = ""
    kaodian: str = ""
    n: int = 10
    trap: bool = False     # 疑点陷阱题集：只抽「确认问题」的题
    target: str = ""       # EXAM-P0 目标卷源范围（guokao / neimenggu / other）
    paper: str = ""
    year: str = ""


def _empty_pool_extra(ids: list) -> dict:
    if ids:
        return {}
    active = db.active_reservation_count()
    if active:
        return {
            "blocked_by_reservations": True,
            "reason": "当前筛选范围可用题已被留卷保护排除，未静默补回受保护题；可在留卷管理解除对应套卷后重试",
            "reservation_active": active,
        }
    return {"blocked_by_reservations": False, "reason": ""}


@app.post("/api/paper")
def api_paper(b: PaperIn):
    n = max(1, min(30, b.n))
    ids = db.random_paper(b.module, b.kaodian, n, trap=b.trap,
                          target=b.target, paper=b.paper, year=b.year)
    # 严格匹配的题池回传前端：题库凑不满时 random_paper 会按「同考点大类 →
    # 同模块 → 全库」补真题，前端据此提示「补了几道、全部取自题库」。
    # strict_pool 不传 trap 的补充口径，只反映用户所选范围的真实题量。
    pool = db.count_paper_pool(b.module, b.kaodian, trap=b.trap,
                               target=b.target, paper=b.paper, year=b.year)
    return {"ids": ids, "requested": n, "returned": len(ids), "strict_pool": pool,
            **_empty_pool_extra(ids)}


@app.post("/api/paper/adaptive")
def api_paper_adaptive(b: PaperIn):
    """自适应组卷：按掌握度加权抽题，弱项优先（功能 1.1）。"""
    ids = db.adaptive_paper(
        b.module, max(1, min(30, b.n)), b.kaodian,
        target=b.target, paper=b.paper, year=b.year)
    return {"ids": ids, **_empty_pool_extra(ids)}


@app.post("/api/paper/sequential")
def api_paper_sequential(b: PaperIn):
    """顺序组卷（功能 1.1 顺序模式）：按题目 id 升序。"""
    ids = db.sequential_paper(
        b.module, b.kaodian, max(1, min(50, b.n)),
        target=b.target, paper=b.paper, year=b.year)
    return {"ids": ids, **_empty_pool_extra(ids)}


# ---------------- 练习草稿（N1 断点续做） ----------------
#
# 4 条路由双端同步：桌面在这里，移动端在 goshor_server.py 的 do_GET/do_POST。
# scope 白名单（'normal'/'exam'）由 db.normalize_draft_scope 统一收口，
# 前端传脏值不会写出新 scope 行。

class PaperDraftIn(BaseModel):
    scope: str = "normal"
    title: str = ""
    # 刻意用宽松的 list 而不是 list[int]：移动端 http.server 那侧没有模型校验，
    # 若这里严格，脏 id 会变成桌面 422 / 手机静默过滤，双端行为不一致。
    # 过滤统一收口在 db._as_int_list()。
    ids: list = []
    state: dict = {}


class DraftScopeIn(BaseModel):
    scope: str = "normal"


@app.get("/api/paper-drafts")
def api_paper_drafts():
    """草稿清单（首页「继续上次」卡片用，只含精简信息）。"""
    return {"items": db.list_unfinished_drafts()}


@app.get("/api/paper-draft/{scope}")
def api_paper_draft_get(scope: str):
    """完整草稿（点「继续」时拉取）。不存在返回 draft=null，前端当无草稿处理。"""
    return {"draft": db.load_paper_draft(scope)}


@app.post("/api/paper-draft/save")
def api_paper_draft_save(b: PaperDraftIn):
    db.save_paper_draft(b.scope, b.title, b.ids, b.state)
    return {"ok": True}


@app.post("/api/paper-draft/clear")
def api_paper_draft_clear(b: DraftScopeIn):
    db.clear_paper_draft(b.scope)
    return {"ok": True}


class NoteIn(BaseModel):
    content: str = ""


@app.get("/api/doc/{doc_id}/note")
def api_doc_note_get(doc_id: int):
    """读取某题笔记（无笔记返回空串）。"""
    return db.get_note(doc_id)


@app.post("/api/doc/{doc_id}/note")
def api_doc_note_set(doc_id: int, b: NoteIn):
    """写入/覆盖某题笔记；content 归一后为空即删除该题笔记。"""
    return db.set_note(doc_id, b.content)


@app.post("/api/note/clear")
def api_note_clear(b: NoteIn):
    """清空全部笔记（G7 数据清空与「我的」页一键清理用）。

    这里复用 NoteIn 只为拿到合适的 body 模型；content 被忽略。
    """
    db.clear_note(0)
    return {"ok": True}


@app.get("/api/notes")
def api_notes(limit: int = 500):
    """全部笔记（集中浏览 + 列表页「有笔记」标记）。"""
    return {"items": db.list_notes(limit), "counts": db.note_counts()}


# ---------------- G7 数据清空与重置 ----------------

class ResetIn(BaseModel):
    scope: str = ""
    # 两步确认的服务端护栏：前端必须显式带上 confirm=true，
    # 否则就算前端漏了二次确认也清不掉数据。
    confirm: bool = False


@app.get("/api/data/reset")
def api_data_reset_scopes():
    """清理范围清单（前端渲染危险区按钮用，含各范围覆盖的表名）。"""
    return {
        "scopes": [
            {"key": k, "tables": list(db.RESET_SCOPES[k])}
            for k in db.RESET_ALLOWED_SCOPES
        ],
        "forbidden": sorted(db.RESET_FORBIDDEN),
    }


@app.post("/api/data/reset")
def api_data_reset(b: ResetIn):
    """按白名单范围清空个人数据；题库 / 导入题 / 卡库内容永不清理。"""
    if not b.confirm:
        raise HTTPException(400, "缺少确认标记，已取消清理")
    r = db.reset_data(b.scope)
    if not r.get("ok"):
        raise HTTPException(400, r.get("error") or "清理失败")
    return r


@app.get("/api/mastery")
def api_mastery(module: str = "", only_practiced: bool = False,
                limit: int = 0, offset: int = 0):
    """考点级掌握度图谱（功能 1.4）。

    limit 语义：不传/0 → 安全默认 MASTERY_PAGE_DEFAULT 条（防新客户端忘传参数
    把 1.45MB 全量拉回来）；>0 → 指定条数；-1 → 显式全量。
    前端默认分页拉取，避免上万行一次性渲染。
    """
    return db.kaodian_mastery_page(module, only_practiced=only_practiced,
                                   limit=limit, offset=offset)


# ---------------- 能力雷达 & 学习计划（功能 2.1） ----------------

class PlanIn(BaseModel):
    exam_date: str = ""      # 'YYYY-MM-DD'，空则按通用 14 天计划
    days: int = 14
    daily_n: int = 30
    # EXAM-P1-002：分钟预算与双考排期（不传 daily_minutes 沿用旧题量方式）
    daily_minutes: int | None = None
    ratio: list[int] | None = None
    targets: dict | None = None
    exam_dates: dict | None = None
    date_sources: dict | None = None
    replace_target: str = ""
    preview: bool = False
    generation_id: str = ""
    idempotency_key: str = ""
    mock_enabled: bool | None = None
    continue_after_exam: bool = False
    common_tasks: list | None = None
    candidates: dict | None = None
    start_day: str = ""


def _weak_kaodian_pool() -> dict[str, list[str]]:
    """薄弱考点池：各模块红/黄考点（题量大的优先），供计划轮换。"""
    pool: dict[str, list[str]] = {}
    for m in planner.MODULE_WEIGHT:
        rows = db.kaodian_mastery(m)
        weak = [r["kaodian"] for r in rows
                if r.get("level") in ("red", "amber") and r.get("total", 0) >= 3]
        pool[m] = weak[:8]
    return pool


@app.get("/api/ability/radar")
def api_ability_radar():
    return {"items": db.ability_radar()}


@app.get("/api/study-plan")
def api_study_plan():
    today = datetime.date.today().isoformat()
    return plan_service.study_plan_payload(load_settings(), today)


@app.post("/api/study-plan/generate")
def api_study_plan_generate(b: PlanIn):
    """生成学习计划：不传 daily_minutes 走旧题量方式；传分钟预算走双考排期。"""
    st = load_settings()
    payload = b.model_dump()
    patch = plan_service.settings_patch_from_payload(payload, st)
    # N3：旧路径仍记住考试日期；新路径日期按目标保存
    exam_date = (b.exam_date or "").strip() or (st.get("exam_date", "") or "")
    if db.exam_days_left(exam_date) is None:
        exam_date = ""
    elif not patch.get("exam_targets"):
        patch["exam_date"] = exam_date
    if patch:
        save_settings(patch)
        st = load_settings()
    res = plan_service.generate(payload, st, legacy_builder=_weak_kaodian_pool)
    if not res.get("legacy"):
        today = datetime.date.today().isoformat()
        res["today"] = today
        res["exam_date"] = exam_date
    return res


class PlanToggleIn(BaseModel):
    day: str
    module: str
    done: bool = True
    task_id: str = ""


@app.post("/api/study-plan/toggle")
def api_study_plan_toggle(b: PlanToggleIn):
    today = datetime.date.today().isoformat()
    if b.task_id:
        ok = db.toggle_plan_task(b.task_id, b.done)
        return {"ok": ok, "summary": db.study_plan_summary(today)}
    choices = db.plan_toggle_choices(b.day, b.module)
    if len(choices) > 1:
        return {"ok": False, "code": "ambiguous",
                "error": "同日同名任务有多项，请选择具体任务",
                "choices": [{"task_id": c["task_id"], "targets": c.get("targets") or [],
                             "kind": c.get("kind"), "minutes": c.get("minutes"),
                             "module": c.get("module")} for c in choices],
                "summary": db.study_plan_summary(today)}
    ok = db.toggle_study_plan(b.day, b.module, b.done)
    return {"ok": ok, "summary": db.study_plan_summary(today)}


class PlanPreviewIn(BaseModel):
    day: str
    daily_minutes: int
    target: str = ""


@app.post("/api/study-plan/preview")
def api_study_plan_preview(b: PlanPreviewIn):
    """时间调小：保留已做/进行中/锁定，预览顺延与超预算停止自动追加。"""
    return plan_service.preview_budget_change(b.day, b.daily_minutes, b.target)


class PlanEventsIn(BaseModel):
    events: list[dict] = []


@app.post("/api/plan-events")
def api_plan_events(b: PlanEventsIn):
    """练习事件幂等写入（按 event_id 去重，跨午夜按本地时间分摊）。"""
    return db.record_plan_events(b.events)


@app.get("/api/study-plan/retest")
def api_plan_retest(origin_doc_id: int = 0, module: str = "", kaodian: str = "",
                    target: str = "", paper: str = "", year: str = "",
                    difficulty: str = "", capability: str = "",
                    task_id: str = "", limit: int = 10):
    """换题复测候选：同能力考点、留卷/历史/材料排除、普通训练单列。"""
    if task_id or capability:
        return plan_service.essay_retest(task_id=task_id, capability=capability)
    return plan_service.retest_candidates(
        origin_doc_id=origin_doc_id, module=module, kaodian=kaodian,
        target=target, paper=paper, year=year, difficulty=difficulty,
        capability=capability, task_id=task_id, limit=limit)


# ---------------- 词语填空 ----------------

class WordfillGenIn(BaseModel):
    category: str = ""      # 成语 / 实词 / 混搭
    difficulty: str = "mid"
    n: int = 1


@app.post("/api/wordfill/generate")
async def api_wordfill_generate(b: WordfillGenIn):
    """AI 生成 n 道词填空，存入题库并返回。"""
    out = []
    for _ in range(max(1, min(5, b.n))):
        q = await wordfill.generate_one(b.category, b.difficulty)
        if q:
            q["difficulty"] = b.difficulty
            q["id"] = db.save_wordfill(q)
            out.append(q)
    return {"items": out, "total": db.wordfill_count()}


class WordfillPracticeIn(BaseModel):
    category: str = ""
    difficulty: str = ""
    n: int = 10


@app.post("/api/wordfill/practice")
async def api_wordfill_practice(b: WordfillPracticeIn):
    """练习题：优先从题库抽，不足则生成。"""
    existing = db.random_wordfill(b.n, b.category, b.difficulty)
    if len(existing) >= b.n:
        return {"items": existing, "generated": 0}
    # 补生成
    need = b.n - len(existing)
    for _ in range(min(need, 5)):
        q = await wordfill.generate_one(b.category, b.difficulty or "mid")
        if q:
            q["difficulty"] = b.difficulty or "mid"
            q["id"] = db.save_wordfill(q)
            existing.append(q)
    return {"items": existing, "generated": need}


class WordfillAnswerIn(BaseModel):
    qid: int
    selected: str
    correct: bool
    ms: int


@app.post("/api/wordfill/answer")
def api_wordfill_answer(b: WordfillAnswerIn):
    db.add_wordfill_answer(b.qid, b.selected, b.correct, b.ms)
    return {"ok": True}


@app.get("/api/wordfill/stats")
def api_wordfill_stats():
    return db.wordfill_stats()


# ---------------- 题库导入 ----------------

class ImportJsonIn(BaseModel):
    text: str
    defaults: dict = {}


@app.post("/api/import/json/preview")
def api_import_json_preview(b: ImportJsonIn):
    """解析自有题库 JSON，返回预览（不入库）。"""
    items, errors = importer.parse_json_bank(b.text)
    out = importer.preview_import(items, b.defaults)
    out["errors"] = errors
    return out


class ImportUrlIn(BaseModel):
    url: str = ""
    text: str = ""
    defaults: dict = {}


@app.post("/api/import/web/preview")
async def api_import_web_preview(b: ImportUrlIn):
    """抓网页或接受粘贴文本，AI 抽取真题，返回预览（不入库）。"""
    try:
        if b.url:
            text = await importer.fetch_url_text(b.url)
            if len(text) < 50:
                return {"items": [], "error": "网页正文过短，可能被反爬；请改用粘贴文本模式"}
        else:
            text = b.text.strip()
    except Exception as e:
        return {"items": [], "error": f"抓取失败：{e}"}
    if not text:
        return {"items": [], "error": "内容为空"}
    items, err = await importer.ai_extract_questions(text)
    out = importer.preview_import(items, b.defaults)
    out["error"] = err
    return out


class ImportFileIn(BaseModel):
    name: str
    data_b64: str
    defaults: dict = {}


@app.post("/api/import/file/preview")
async def api_import_file_preview(b: ImportFileIn):
    """解析上传文件（PDF/Word/Excel/CSV/MD），AI 抽取真题，返回预览（不入库）。"""
    import base64
    if not b.name or not b.data_b64:
        return {"items": [], "error": "文件为空"}
    try:
        data = base64.b64decode(b.data_b64)
    except Exception:
        return {"items": [], "error": "文件数据解码失败"}
    if len(data) > 20 * 1024 * 1024:
        return {"items": [], "error": "文件过大（上限 20MB）"}
    ext = b.name.rsplit(".", 1)[-1].lower() if "." in b.name else ""
    if ext not in ("pdf", "docx", "xlsx", "xls", "csv", "md", "txt", "json"):
        return {"items": [], "error": f"不支持的格式 .{ext}，支持 pdf/docx/xlsx/csv/md/txt/json"}
    try:
        # 解析是纯同步 CPU 活（PDF/Excel 解析、上万行 CSV 切分），直接写在
        # async 路由里会把事件循环钉死：实测 3 万行 CSV 解析期间，并发的
        # `/api/health` 尾延迟从 31ms 拉到 195ms（6.4×），手机端表现就是
        # 「导入时整站卡住」。丢到线程池后尾延迟回到 31ms，端点本身也快 40%
        # （236ms vs 369ms，GZip 等中间件不再排队）。
        text = await run_in_threadpool(importer.extract_text_from_file, b.name, data)
    except Exception as e:
        return {"items": [], "error": f"文件解析失败：{e}"}
    if len(text.strip()) < 20:
        return {"items": [], "error": "文件内容为空或过短"}
    # JSON 文件直接解析，不走 AI
    if ext == "json":
        items, errors = importer.parse_json_bank(text)
        out = importer.preview_import(items, b.defaults)
        out["errors"] = errors
        return out
    fig_items, attach = [], {}
    if ext == "pdf":
        from .pdf_visual import build_figure_items
        try:
            fig_items, attach = await build_figure_items(data, load_settings())
        except Exception:
            fig_items, attach = [], {}  # 图形提取失败不影响文字题流程
    items, err = await importer.ai_extract_questions(text, extra_items=fig_items)
    for it in items:  # 文字题补图（如资料分析图表题，AI 已抽到但缺图）
        tags = attach.get(it.get("no"))
        if tags and "<img" not in it["stem"]:
            it["stem"] += "\n" + "\n".join(tags)
    out = importer.preview_import(items, b.defaults)
    out["error"] = err
    return out


class ImportCommitIn(BaseModel):
    items: list[dict]
    defaults: dict = {}


@app.post("/api/import/commit")
def api_import_commit(b: ImportCommitIn):
    """确认导入：写 md 到 vault 99-自导入/ 并入库。"""
    if not b.items:
        return {"ok": False, "error": "没有可导入的题目"}
    if len(b.items) > 200:
        return {"ok": False, "error": "单次最多导入 200 题"}
    items, errors = [], []
    for i, raw in enumerate(b.items, 1):
        item, err = importer.normalize_item(raw, i)
        if item:
            items.append(item)
        else:
            errors.append(err)
    if not items:
        return {"ok": False, "error": "全部题目校验失败：" + "；".join(errors[:3])}
    result = importer.commit_items(items, b.defaults)
    result["skipped"] = errors + [
        ev.get("message", "") for ev in result.get("skipped_items", [])]
    return result


# ---------------- 疑点复核工作台 ----------------

@app.post("/api/doubts/sync")
def api_doubts_sync():
    return db.sync_doubts()


@app.get("/api/doubts")
def api_doubts(status: str = "", page: int = 1):
    items, total, counts = db.list_doubts(status, page)
    # 附带 doc_id 便于跳题：一次批量查回，避免逐条建连接（30 条 = 30 个连接）
    idmap = db.doc_ids_by_qids([it["qid"] for it in items])
    for it in items:
        it["doc_id"] = idmap.get(str(it["qid"]))
    return {"items": items, "total": total, "counts": counts}


class DoubtStatusIn(BaseModel):
    qid: str
    status: str            # pending / confirmed / dismissed


@app.post("/api/doubt/status")
def api_doubt_status(b: DoubtStatusIn):
    if b.status not in ("pending", "confirmed", "dismissed"):
        raise HTTPException(400, "非法状态")
    db.set_doubt_status(b.qid, b.status)
    return {"ok": True}


@app.post("/api/doubt/recheck/{qid}")
async def api_doubt_recheck(qid: str):
    """AI 独立重算单条疑点，返回结论文本并保存。"""
    items, _, _ = db.list_doubts()
    target = next((x for x in items if x["qid"] == qid), None)
    # list_doubts 分页默认 30，改用直接查询
    if not target:
        conn = db.connect()
        db._ensure_doubt(conn)
        row = conn.execute("SELECT * FROM doubts WHERE qid=?", (qid,)).fetchone()
        conn.close()
        if not row:
            raise HTTPException(404)
        target = dict(row)
    doc_id = db.doc_id_by_qid(qid)
    doc = db.get_doc(doc_id) if doc_id else None

    parts = [
        "你是行测/职测命题质检员，熟悉国考、省考与事业单位C类命题。下面是一道真题及其「疑点描述」，请你独立重算/重读，判断疑点是否成立，给出结论与理由，200 字以内。若题目含图片，你无法读图，只能基于文字与给定解析复核，不得臆断图中内容。",
        f"【疑点描述】{target['descr']}",
    ]
    if doc:
        d = doc["data"]
        if d.get("stem"):
            parts.append(f"【题干】{d['stem'][:800]}")
        if d.get("options"):
            parts.append("【选项】" + "；".join(f"{o['label']}.{o['text']}" for o in d["options"]))
        ans = next((o["label"] for o in d.get("options", []) if o.get("correct")), "")
        if ans:
            parts.append(f"【给定答案】{ans}")
        if d.get("official"):
            import re as _re2
            off = _re2.sub(r"<[^>]+>", "", d["official"])[:600]
            parts.append(f"【官方解析】{off}")
    else:
        parts.append("（题库中未找到原题，仅根据疑点描述判断）")

    messages = [
        {"role": "system", "content": "你是行测/职测命题质检员，独立复核题目疑点，只给结论与依据。"},
        {"role": "user", "content": "\n\n".join(parts)},
    ]
    buf = []
    async for kind, payload in ai.stream_chat(messages):
        if kind == "delta":
            buf.append(payload)
        elif kind == "error":
            return {"ok": False, "error": payload}
    note = "".join(buf).strip()
    if note:
        db.set_doubt_ai(qid, note)
    return {"ok": True, "note": note}


# ---------------- 变式题 ----------------

@app.post("/api/variant/generate/{doc_id}")
async def api_variant_generate(doc_id: int):
    doc = db.get_doc(doc_id)
    if not doc:
        raise HTTPException(404)
    q = await variant.generate_variant(doc)
    if not q:
        return {"ok": False, "error": "生成未通过校验（结构或盲选交叉验证失败），请重试"}
    q["id"] = variant.save_variant(q)
    return {"ok": True, "item": q}


@app.get("/api/variant/list/{doc_id}")
def api_variant_list(doc_id: int):
    return {"items": variant.list_variants(doc_id)}


# ---------------- 变式歼灭闭环 ----------------

class AnnihilateIn(BaseModel):
    doc_id: int


@app.post("/api/annihilate/start")
async def api_annihilate_start(b: AnnihilateIn):
    """归因 + 并发生成 3 道同考点变式题（约 20–60 秒）。"""
    return await variant.start_annihilation(b.doc_id)


@app.post("/api/annihilate/finish")
def api_annihilate_finish(b: AnnihilateIn):
    """连对全部变式后落库歼灭记录。"""
    if not db.get_doc(b.doc_id):
        raise HTTPException(404)
    variant.finish_annihilation(b.doc_id)
    return {"ok": True}


# ---------------- 综应C·论证评价训练器 ----------------

class ArgumentSubmitIn(BaseModel):
    mid: str
    marks: list[dict]
    with_ai: bool = False


class ArgumentQuizCheckIn(BaseModel):
    answers: list[dict]


@app.get("/api/argument/overview")
def api_argument_overview():
    ov = argument.list_materials()
    ov["taxonomy"] = argument._TAXONOMY
    ov["quiz_stats"] = argument.quiz_stats()
    ov["quiz_type_stats"] = argument.quiz_type_stats()
    return ov


@app.get("/api/argument/material/{mid}")
def api_argument_material(mid: str):
    m = argument.get_material(mid)
    if not m:
        raise HTTPException(404)
    return m


@app.post("/api/argument/submit")
async def api_argument_submit(b: ArgumentSubmitIn):
    r = argument.submit(b.mid, b.marks)
    if not r.get("ok"):
        raise HTTPException(400, r.get("error", "判分失败"))
    if b.with_ai:
        r["ai_comments"] = await argument.ai_comment(b.mid, r["detail"])
    return r


@app.post("/api/argument/quiz/draw")
def api_argument_quiz_draw(b: dict):
    # types 兼容字符串（单类型专练）与列表，归一化在 quiz_draw 内
    return argument.quiz_draw(max(1, min(20, int(b.get("n", 5)))),
                              types=b.get("types") or None)


@app.post("/api/argument/quiz/check")
def api_argument_quiz_check(b: ArgumentQuizCheckIn):
    return argument.quiz_check(b.answers)


# ---------------- 设置 ----------------

@app.get("/api/settings")
def api_settings_get():
    s = load_settings()
    s["deepseek_api_key"] = "***" + s["deepseek_api_key"][-4:] if s["deepseek_api_key"] else ""
    # O1：WebDAV 密码 / 同步口令绝不回给前端，只暴露「是否已配置」
    s["sync_has_password"] = bool(s.pop("sync_password", ""))
    s["sync_has_passphrase"] = bool(s.pop("sync_passphrase", ""))
    # 只读展示用：让用户能确认记录到底落在哪个目录（冻结版默认
    # LOCALAPPDATA，便携版/老用户仍可能是 exe 旁边）。不是可写设置项。
    s["data_dir"] = str(DATA_DIR)
    return s


class SettingsIn(BaseModel):
    vault_path: str | None = None
    deepseek_base_url: str | None = None
    deepseek_api_key: str | None = None
    deepseek_model: str | None = None
    ai_thinking: bool | None = None   # AI 深度思考开关（默认开）
    exam_date: str | None = None    # N3 考试日期 'YYYY-MM-DD'，空串=清除
    # N2 学习提醒
    reminder_on: bool | None = None
    reminder_time: str | None = None
    reminder_plan_only: bool | None = None
    # G2 每日目标（0=该项不设目标）
    daily_goal_questions: int | None = None
    daily_goal_minutes: int | None = None
    # EXAM-P0 备考目标（主攻/同时准备/卷别/目标年度）
    exam_targets: dict | None = None


@app.post("/api/settings")
def api_settings_set(b: SettingsIn):
    raw = b.model_dump()
    patch = {k: v for k, v in raw.items() if v is not None}
    if patch.get("deepseek_api_key", "").startswith("***"):
        patch.pop("deepseek_api_key")
    # N3：考试日期只接受空串（清除）或合法 YYYY-MM-DD，脏值不落盘（与移动端同口径）
    if "exam_date" in patch:
        patch["exam_date"] = patch["exam_date"].strip()
        if patch["exam_date"] and db.exam_days_left(patch["exam_date"]) is None:
            patch.pop("exam_date")
    # N2：提醒字段统一归一化（非法时间/开关一律丢弃，与移动端同口径）
    for k in REMINDER_KEYS:
        patch.pop(k, None)
    patch.update(reminder_patch(raw))
    # G2：每日目标同样归一化（0 合法=不设目标，脏值丢弃）
    for k in GOAL_KEYS:
        patch.pop(k, None)
    patch.update(goal_patch(raw))
    # AI 深度思考开关：与手机端共用同一归一化（非法值丢弃）
    patch.pop("ai_thinking", None)
    patch.update(thinking_patch(raw))
    # EXAM-P0 备考目标：归一化后落盘（非法值丢弃）
    patch.pop("exam_targets", None)
    patch.update(exam_targets_patch(raw))
    save_settings(patch)
    return {"ok": True}


@app.get("/api/exam-targets")
def api_exam_targets():
    """备考目标目录 + 当前用户目标（桌面与移动同构）。"""
    st = load_settings()
    return {"catalog": exam_targets.catalog(),
            "current": st.get("exam_targets") or exam_targets.default_targets()}


# ---------------- EXAM-P0-002 个人留卷 / 开卷快照 / 首答报告 ----------------

@app.get("/api/exam-reservations")
def api_exam_reservations(include_released: int = 0):
    return db.list_reservations(bool(include_released))


class ReservationPreviewIn(BaseModel):
    exam: str
    module: str = ""
    kaodian: str = ""
    target: str = ""
    paper: str = ""
    year: str = ""


@app.post("/api/exam-reservations/preview")
def api_exam_reservations_preview(b: ReservationPreviewIn):
    return db.reservation_preview(
        b.exam, module=b.module, kaodian=b.kaodian,
        target=b.target, paper=b.paper, year=b.year)


class ReservationIn(BaseModel):
    action: str = "reserve"       # reserve | release
    exam: str
    version: int | None = None


@app.post("/api/exam-reservations")
def api_exam_reservations_action(b: ReservationIn):
    act = (b.action or "").strip().lower()
    if act == "release":
        return db.release_exam(b.exam, b.version)
    if act == "reserve":
        return db.reserve_exam(b.exam)
    return {"ok": False, "error": "未知操作"}


class ExamSessionOpenIn(BaseModel):
    exam: str = ""
    ids: list = []
    title: str = ""
    reservation: dict | None = None
    legacy: bool = False


@app.post("/api/exam-session/open")
def api_exam_session_open(b: ExamSessionOpenIn):
    return db.open_exam_session(
        b.exam, b.ids, title=b.title, reservation=b.reservation, legacy=b.legacy)


@app.get("/api/exam-session/{session_id}")
def api_exam_session_get(session_id: str):
    s = db.get_exam_session(session_id)
    if not s:
        raise HTTPException(404)
    return s


# ---------------- F6 错因标签 / F7 间隔复习 ----------------

class WrongReasonIn(BaseModel):
    doc_id: int
    reason: str = ""


@app.post("/api/wrong-reason")
def api_wrong_reason(b: WrongReasonIn):
    db.set_wrong_reason(b.doc_id, b.reason)
    return {"ok": True}


@app.get("/api/wrong-reasons")
def api_wrong_reasons():
    return db.wrong_reason_map()


class WrongReasonAiIn(BaseModel):
    doc_id: int


@app.post("/api/wrong-reason/ai-suggest")
async def api_wrong_reason_ai(b: WrongReasonAiIn):
    """AI 结构化归因（错因 2.0）：返回五类错因 + 具体错点 + 考点 + 建议，落库不覆盖手填。"""
    doc = db.get_doc(b.doc_id)
    if not doc:
        raise HTTPException(404)
    d = doc["data"]
    hist = db.get_user_history(b.doc_id)
    correct = next((o["label"] for o in d.get("options") or [] if o.get("correct")), "")
    opts = "\n".join(f"{o['label']}. {o['text']}" for o in d.get("options") or [])
    prompt = ai.build_wrong_reason_prompt(
        str(d.get("stem", "")), opts, correct,
        str(hist.get("last_selected") or ""), hist.get("tries", 0), hist.get("wrongs", 0))
    try:
        raw = await ai.chat_once([{"role": "user", "content": prompt}], temperature=0)
    except RuntimeError as e:
        return {"ok": False, "error": str(e)}
    data = ai.parse_wrong_reason_json(raw)
    if not data:
        # 兜底：AI 未按 JSON 返回时，退化为关键词匹配
        reason = next((r for r in ai.WRONG_CATEGORIES if r in raw), "")
        if reason:
            db.set_wrong_ai(b.doc_id, reason)
        return {"ok": bool(reason), "reason": reason, "category": reason,
                "specific": "", "kaodian": "", "advice": ""}
    db.set_wrong_ai(b.doc_id, data["category"], data["specific"],
                    data["kaodian"], data["advice"])
    return {"ok": True, "reason": data["category"], **data}


@app.get("/api/wrong-reason/ai-map")
def api_wrong_reason_ai_map():
    """AI 结构化归因映射（错因 2.0）。"""
    return {"items": db.wrong_reason_ai_map()}


@app.get("/api/wrong-reason/distribution")
def api_wrong_reason_distribution():
    """错因分布（错因 2.0）。"""
    return {"items": db.wrong_reason_distribution()}


@app.get("/api/reviews")
def api_reviews():
    return {"items": db.due_reviews()}


# ---------------- F9 辨析卡 ----------------

@app.post("/api/cards/import")
def api_cards_import():
    return db.import_cards()


@app.get("/api/cards")
def api_cards(card_type: str = "", category: str = "", module: str = ""):
    return {"items": db.list_cards(card_type, category, module)}


@app.get("/api/cards/facets")
def api_cards_facets():
    return db.card_facets()


class CardReviewIn(BaseModel):
    card_id: str
    level: int = 2      # 0不会 1模糊 2认识


@app.post("/api/card-review")
def api_card_review(b: CardReviewIn):
    db.card_review(b.card_id, b.level)
    return {"ok": True}


@app.get("/api/due-cards")
def api_due_cards():
    return {"items": db.due_cards()}


@app.get("/api/cards/weak")
def api_cards_weak():
    return {"items": db.weak_cards()}


# ---------------- F5 真实配比模考 ----------------

class ExamTemplateIn(BaseModel):
    key: str = "guokao"     # 兼容旧 key：guokao / shiye_c
    target: str = ""        # EXAM-P0：目标 / 卷别 / 练习卷年度
    paper: str = ""
    year: str = ""


@app.post("/api/exam-template")
def api_exam_template(b: ExamTemplateIn):
    if b.target:
        return db.template_paper(target=b.target, paper=b.paper, year=b.year)
    return db.template_paper(key=b.key)


@app.get("/api/exam-year-options")
def api_exam_year_options(target: str = "", paper: str = ""):
    """年度核对：每个年度的状态、待核字段与实际样本年（EXAM-P2-001 C08）。"""
    t = target or "guokao"
    return {
        "target": t, "paper": paper,
        "items": exam_targets.year_options(t, paper),
        "registry": dict(exam_targets.YEAR_STATUS_LABELS),
        "region_note": exam_targets.REGION_NOTE,
    }


@app.get("/api/exam-year-preview")
def api_exam_year_preview(target: str = "", paper: str = "", year: str = ""):
    return exam_targets.paper_preview(target or "guokao", paper, year)


@app.get("/api/exam-year-diff")
def api_exam_year_diff(target: str = "", old: str = "", new: str = ""):
    """年度变更对照：公告更新先制表对照变更项（EXAM-P2-001 §5.2）。"""
    return exam_targets.year_diff(target or "guokao", old, new)


class ContentCorrectionIn(BaseModel):
    old_conclusion: str
    new_basis: str
    affected: list[str] = []
    target_type: str = ""
    target_id: str = ""
    action_date: str = ""
    note: str = ""


@app.get("/api/content-corrections")
def api_content_corrections(pending: int = 0, limit: int = 50):
    """纠错记录：旧结论、新依据、影响题目、处理日期与提醒状态。"""
    return db.list_content_corrections(limit=limit, pending_only=bool(pending))


@app.post("/api/content-corrections")
def api_content_corrections_add(b: ContentCorrectionIn):
    if not b.old_conclusion.strip() or not b.new_basis.strip():
        raise HTTPException(400, "旧结论与新依据均不能为空")
    return {"ok": True, "item": db.add_content_correction(
        b.old_conclusion, b.new_basis, b.affected, b.target_type,
        b.target_id, b.action_date, b.note)}


@app.post("/api/content-corrections/{cid}/ack")
def api_content_corrections_ack(cid: int):
    item = db.ack_content_correction(cid)
    if not item:
        raise HTTPException(404, "纠错记录不存在")
    return {"ok": True, "item": item}


class ExamConfigVersionIn(BaseModel):
    note: str = ""
    restore: int = 0


@app.get("/api/exam-config/versions")
def api_exam_config_versions():
    return {"items": db.list_exam_config_versions()}


@app.post("/api/exam-config/versions")
def api_exam_config_versions_save(b: ExamConfigVersionIn):
    """保存当前目标配置快照；传 restore 时恢复指定快照（C10 恢复旧配置）。"""
    if b.restore:
        ver = db.get_exam_config_version(int(b.restore))
        if not ver:
            raise HTTPException(404, "版本不存在")
        payload = ver.get("payload") or {}
        if payload.get("exam_targets") is None:
            raise HTTPException(400, "该快照不含目标配置")
        norm = exam_targets.normalize_targets(payload.get("exam_targets"))
        save_settings({"exam_targets": norm})
        return {"ok": True, "restored": int(b.restore), "exam_targets": norm}
    settings = load_settings()
    ver = db.exam_config_version_save(
        {"exam_targets": settings.get("exam_targets") or {}}, b.note)
    return {"ok": True, "version": ver}


# ---------------- 就地跳下一题 / 学习时长 ----------------

@app.get("/api/next-doc/{doc_id}")
def api_next_doc(doc_id: int):
    return {"doc_id": db.next_doc_id(doc_id)}


@app.get("/api/study-time")
def api_study_time():
    return db.study_time_stats()


# ---------------- 半月时政 ----------------

def _shizheng_period(now=None) -> tuple[str, str]:
    import datetime
    dt = now or datetime.datetime.now()
    half = "上半月" if dt.day <= 15 else "下半月"
    return f"{dt.year}年{dt.month}月{half}", f"{dt.year}年{dt.month}月"


def _shizheng_recent_periods(n=12) -> list[str]:
    """返回最近 n 个半月期次（含当期），倒序排列。"""
    import datetime
    dt = datetime.datetime.now()
    periods = []
    # 当期
    half = "上半月" if dt.day <= 15 else "下半月"
    periods.append(f"{dt.year}年{dt.month}月{half}")
    # 往期
    year, month = dt.year, dt.month
    for _ in range(n - 1):
        if half == "下半月":
            half = "上半月"
        else:
            half = "下半月"
            month -= 1
            if month == 0:
                month = 12
                year -= 1
        periods.append(f"{year}年{month}月{half}")
    return periods


@app.get("/api/shizheng")
def api_shizheng_list():
    period, month = _shizheng_period()
    recent = _shizheng_recent_periods(12)  # 近半年=12期
    existing = {item["period"] for item in db.list_shizheng()}
    return {
        "items": db.list_shizheng(),
        "current": period,
        "current_exists": db.get_shizheng(period) is not None,
        "recent_periods": recent,
        "missing_periods": [p for p in recent if p not in existing],
    }


class ShizhengGenIn(BaseModel):
    period: str = ""


@app.post("/api/shizheng/generate")
async def api_shizheng_generate(b: ShizhengGenIn):
    period = b.period or _shizheng_period()[0]
    existed = db.get_shizheng(period)
    if existed:
        return {"ok": True, "item": existed, "cached": True}
    m = __import__("re").search(r"(\d{4})年(\d{1,2})月(上|下)半月", period)
    if not m:
        return {"ok": False, "error": "期次格式错误"}
    year, month, half = m.group(1), m.group(2), ("1-15日" if m.group(3) == "上" else "16-月末")
    prompt = (
        f"你是公务员考试时政辅导老师。请整理 {year}年{month}月{half} 的时政常识积累，"
        "面向事业单位/公务员考试考生。若该时段在你的知识截止日期之后，请基于最近一次可确认的时事动态"
        "与长期高频考点（重要会议精神、科技成就、民生政策、纪念日、国际组织等）整理，并在开头注明"
        "「内容基于模型知识整理，考前请以权威时政资料核对」。"
        "输出 Markdown，结构如下：\n"
        "# {期次}时政常识\n"
        "## 一、国内要闻（10-14条，每条一行：**事件**——一句考点式说明）\n"
        "## 二、科技与民生（5-8条）\n"
        "## 三、国际要闻（4-6条）\n"
        "## 四、自测小测（5道单选题，题目后用「答案：X」标注）"
    )
    messages = [{"role": "user", "content": prompt}]
    try:
        content = await ai.chat_once(messages, temperature=0.3)
    except RuntimeError as e:
        return {"ok": False, "error": str(e)}
    if not content.strip():
        return {"ok": False, "error": "生成内容为空，请重试"}
    db.save_shizheng(period, f"{period}时政常识", content)
    return {"ok": True, "item": db.get_shizheng(period)}


@app.post("/api/shizheng/quiz")
async def api_shizheng_quiz(b: ShizhengGenIn):
    """为某期时政生成 10 道自测单选（JSON），存库；已存在直接返回。"""
    import json as _json
    period = b.period or _shizheng_period()[0]
    cached = db.get_shizheng_quiz(period)
    if cached:
        try:
            return {"ok": True, "cached": True, "items": _json.loads(cached)}
        except ValueError as e:
            # 缓存里是坏 JSON：降级为重新生成，但要留痕（否则用户会看到
            # 每次点都重新调模型，却不知道为什么）。
            log.warning("时政自测缓存损坏，重新生成 %s：%s", period, e)
    item = db.get_shizheng(period)
    if not item:
        return {"ok": False, "error": "该期时政尚未生成"}
    prompt = ai.build_shizheng_quiz_prompt(item["content"])
    try:
        out = await ai.chat_once([{"role": "user", "content": prompt}], temperature=0.4)
    except RuntimeError as e:
        return {"ok": False, "error": str(e)}
    items = ai.parse_shizheng_quiz_json(out)
    if not items:
        return {"ok": False, "error": "生成格式异常或解析失败，请重试"}
    db.save_shizheng_quiz(period, _json.dumps(items, ensure_ascii=False))
    return {"ok": True, "cached": False, "items": items}


# ---------------- 备份 / 恢复 ----------------

def _user_db_path() -> Path:
    """当前「个人数据库」的路径：split 模式是 user.db，legacy 是 goshor.db。

    刻意读 `db` 模块里的变量（而不是本模块 import 进来的常量）：测试会把
    `db.DB_PATH` / `db.USER_DB_PATH` monkeypatch 到 tmp_path，本模块的常量不会跟着变。
    """
    return db.USER_DB_PATH if db.split_enabled() else db.DB_PATH


def _replace_db_file(src) -> None:
    """把 src 的内容写进当前个人数据库（走 SQLite 在线备份 API，不换文件）。

    为什么不是 `shutil.copy2` + 删 `-wal`：
    - 只覆盖 `goshor.db`、留着旧 `-wal` → 下次打开时 SQLite 会把旧事务**重放**
      回新库，表现为「恢复了但还是旧数据」；
    - 改成「先删 `-wal` 再覆盖」在 Windows 上会撞 `WinError 32`（库连接还开着，
      文件被占用删不掉），而且中途失败就没有退路。

    用 `Connection.backup()` 把源库页面整份写进目标库，则以上问题都不存在：
    写入走 WAL、对已在运行的服务即时可见，也不需要动文件。

    split 模式下目标换成 user.db：**绝不**碰 content.db（题库是可分发、
    可整体替换的只读文件，恢复个人备份不该改动它）。
    """
    src_conn = db.open_connection(str(src), timeout=15)
    try:
        dst = db.open_connection(_user_db_path(), timeout=15)
        try:
            src_conn.backup(dst)
            dst.commit()
            # 换进来的库可能是旧结构（老备份 / 别人机器上的库）：作废「结构已就绪」
            # 登记，让下一次 connect() 重新走补表 + 补列 + 可写探测。
            db._forget_personal_ready(_user_db_path())
        finally:
            dst.close()
    finally:
        src_conn.close()


def _sha256_file(path) -> str:
    """分块计算文件 SHA256，避免把几百 MB 的库整个读进内存。"""
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as fp:
        for chunk in iter(lambda: fp.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _prune_content_tables_from_user_db() -> None:
    """split 模式下把「旧整库备份」带进 user.db 的题库表清掉。

    升级用户可能导入旧版备份：那份 `goshor.db` 里有 documents / docs_fts /
    shizheng 真实表，恢复后它们会落在 user.db 里。split 模式下这几张表永远被
    TEMP VIEW 遮蔽（读不到），留着只会让 user.db 平白胖几百 MB，之后每次备份/
    同步都把题库重新背一遍。题库的唯一来源是 content.db，所以这里删除并
    VACUUM 收回空间；个人表一律不动。
    """
    import sqlite3
    conn = db.open_connection(_user_db_path(), timeout=15)
    try:
        names = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        dropped = False
        for t in ("documents", "docs_fts", "shizheng"):
            if t in names:
                conn.execute(f'DROP TABLE "{t}"')
                dropped = True
        if dropped:
            conn.commit()
            # 纯空间回收，失败不该让「已经恢复成功」的导入报错
            try:
                conn.execute("VACUUM")
            except sqlite3.Error:
                pass
    except sqlite3.Error:
        # 清理是尽力而为：即便 DROP 没成功（例如库被别的连接锁住），
        # 个人数据也已经恢复完毕，下次导入/下次启动还能再清。
        pass
    finally:
        conn.close()


@app.get("/api/backup/status")
def api_backup_status():
    """备份诊断：当前数据量、上次导出时间与个人库完整性。

    只读接口，不生成备份、不修改任何数据。前端用它告诉用户
    「现在有多少数据可备份、上次备份是什么时候」。
    """
    import sqlite3

    s = load_settings()
    user_path = Path(_user_db_path())
    content_path = Path(CONTENT_DB_PATH) if db.split_enabled() else None
    answers = notes = 0
    integrity = "ok"
    try:
        conn = db.open_connection(user_path, timeout=10)
        try:
            answers = conn.execute("SELECT COUNT(*) FROM answers").fetchone()[0]
            try:
                notes = conn.execute("SELECT COUNT(*) FROM doc_notes").fetchone()[0]
            except sqlite3.Error:
                notes = 0
            check = conn.execute("PRAGMA quick_check(1)").fetchone()
            integrity = "ok" if check and check[0] == "ok" else "error"
        finally:
            conn.close()
    except sqlite3.Error:
        integrity = "error"
    return {
        "ok": integrity == "ok",
        "integrity": integrity,
        "split": bool(db.split_enabled()),
        "data_dir": str(DATA_DIR),
        "content_bytes": content_path.stat().st_size if content_path and content_path.exists() else 0,
        "user_bytes": user_path.stat().st_size if user_path.exists() else 0,
        "answers": answers,
        "notes": notes,
        "last_backup_at": str(s.get("last_backup_at") or ""),
    }


@app.get("/api/backup/export")
def api_backup_export():
    """打包当前个人库 + settings.json + essay_questions.json 为 zip 下载。

    整库已 400MB+，这里做两处必要处理，否则接口会「假死」：
    1. **一致性快照**：用 SQLite 在线备份 API 导出，而不是直接复制主库。
       WAL 模式下未 checkpoint 的已提交事务还留在 -wal 文件里，直接复制
       `goshor.db` 会丢掉最近数据、写入中还可能复制到撕裂的页。
    2. **落盘 + 快压缩**：zip 写入临时文件后用 FileResponse 返回。旧实现把整个
       压缩包堆在 BytesIO 里（实测 430MB→132MB，耗时 60.4s，客户端 120s 超时），
       改 compresslevel=1 后耗时 17.1s（3.5×）、体积 141MB，内存峰值从 130MB+
       降到可忽略。

    两种模式的差异只有「快照源」`db.snapshot_to` 内部处理：legacy 是 goshor.db，
    split 是 user.db（个人数据）。**split 模式的备份里永远不含 content.db**：
    题库几百 MB、可重新分发，把它塞进每次备份/同步既慢，也让「恢复个人数据」变成
    「回滚题库」。zip 内的文件名仍叫 `goshor.db`，这样旧版导入端/手机端不用改。
    """
    import shutil
    import tempfile
    import zipfile

    tmpdir = Path(tempfile.mkdtemp(prefix="goshore_bak_"))
    try:
        snap = tmpdir / "goshor.db"
        try:
            db.snapshot_to(snap)
        except Exception:
            # 极端情况下退回直接复制（至少保证能导出，只是可能缺 WAL 尾部数据）
            shutil.copyfile(_user_db_path(), snap)

        zpath = tmpdir / "backup.zip"
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED,
                             compresslevel=1) as z:
            if snap.exists():
                z.write(snap, "goshor.db")
                # 清单让导入端能发现「传输损坏/半截包」，旧版无清单包仍兼容。
                z.writestr("manifest.json", json.dumps({
                    "format": 1,
                    "app": "goshore",
                    "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
                    "db_bytes": snap.stat().st_size,
                    "db_sha256": _sha256_file(snap),
                    "split": bool(db.split_enabled()),
                }, ensure_ascii=False, indent=2))
            if SETTINGS_PATH.exists():
                z.write(SETTINGS_PATH, "settings.json")
            eq = DATA_DIR / "essay_questions.json"
            if eq.exists():
                z.write(eq, "essay_questions.json")
    except Exception:
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise

    name = f"goshore_backup_{datetime.datetime.now():%Y%m%d_%H%M}.zip"
    try:
        save_settings({"last_backup_at": datetime.datetime.now().isoformat(timespec="seconds")})
    except OSError as e:
        # 时间戳只是「上次备份于」的展示字段，写不进去不该让备份失败
        log.warning("备份时间戳写入设置失败：%s", e)
    return FileResponse(
        zpath, media_type="application/zip", filename=name,
        background=BackgroundTask(shutil.rmtree, tmpdir, ignore_errors=True))


@app.post("/api/backup/import")
async def api_backup_import(file: UploadFile):
    """从备份 zip 恢复（覆盖个人库 / settings / essay 题库），需重启服务生效。

    split 模式下 zip 里那份 `goshor.db` 实际是 user.db 的内容：只覆盖个人库，
    **content.db 不动**（题库不随个人备份走，也不该被旧备份回滚）。
    """
    import shutil
    import tempfile
    import zipfile
    ok_files = []
    try:
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "backup.zip"
            # 落盘和解压都是同步阻塞 IO（备份包可能几百 MB），丢线程池，
            # 否则恢复期间整个服务（含 /api/health）都停在这里。
            await run_in_threadpool(fp.write_bytes, await file.read())
            with zipfile.ZipFile(fp) as z:
                names = z.namelist()
                if "goshor.db" not in names:
                    return {"ok": False, "error": "备份包中缺少 goshor.db"}
                tmp_db = Path(td) / "goshor.db"
                await run_in_threadpool(z.extract, "goshor.db", td)
                # 校验是合法 SQLite 再覆盖

                def _check_db() -> bool:
                    try:
                        chk = db.open_connection(tmp_db)
                        chk.execute("SELECT 1")
                        chk.close()
                        return True
                    except Exception:
                        return False

                if not await run_in_threadpool(_check_db):
                    return {"ok": False, "error": "goshor.db 校验失败"}
                verified = False
                if "manifest.json" in names:
                    try:
                        manifest = json.loads(z.read("manifest.json").decode("utf-8"))
                    except Exception:
                        return {"ok": False, "error": "备份清单损坏"}
                    try:
                        fmt = int(manifest.get("format") or 1)
                    except (TypeError, ValueError):
                        return {"ok": False, "error": "备份清单格式不支持"}
                    if fmt > 1:
                        return {"ok": False,
                                "error": "备份包来自更新版本，请先升级 GOSHORE"}
                    expected = str(manifest.get("db_sha256") or "")
                    if expected and await run_in_threadpool(_sha256_file, tmp_db) != expected:
                        return {"ok": False,
                                "error": "备份包校验失败：数据库与清单不一致，文件可能损坏"}
                    verified = bool(expected)
                # 整库覆盖（SQLite 在线备份 API）同样可能搬几百 MB 页面
                await run_in_threadpool(_replace_db_file, tmp_db)
                ok_files.append("goshor.db")
                if db.split_enabled():
                    # 旧版「整库」备份会把题库表一起写进 user.db，恢复后立刻摘掉
                    # （见 _prune_content_tables_from_user_db 的说明）
                    await run_in_threadpool(_prune_content_tables_from_user_db)
                if "settings.json" in names:
                    await run_in_threadpool(
                        shutil.copy2, Path(td) / "settings.json", SETTINGS_PATH)
                    ok_files.append("settings.json")
                if "essay_questions.json" in names:
                    await run_in_threadpool(
                        shutil.copy2, Path(td) / "essay_questions.json",
                        DATA_DIR / "essay_questions.json")
                    ok_files.append("essay_questions.json")
        return {"ok": True, "restored": ok_files, "verified": verified,
                "note": "请重启服务使恢复生效"}
    except zipfile.BadZipFile:
        return {"ok": False, "error": "不是合法的 zip 备份包"}


# ---------------- O1 多设备加密同步（WebDAV） ----------------
# 明文永不出本机：上传的是「本地备份 zip → 口令派生密钥加密」后的信封，
# 口令只参与本地派生，不随请求发送。冲突策略见 `api_sync_down`。

class SyncConfigIn(BaseModel):
    sync_enabled: bool | None = None
    sync_url: str | None = None
    sync_user: str | None = None
    sync_remote_path: str | None = None
    sync_wifi_only: bool | None = None
    # 写入口令：不填（None）表示保持原值；传空串表示清除
    sync_password: str | None = None
    sync_passphrase: str | None = None


class SyncTestIn(BaseModel):
    """连接测试可临时传地址/账号（未保存也能先测）。"""
    sync_url: str | None = None
    sync_user: str | None = None
    sync_password: str | None = None


class SyncDownIn(BaseModel):
    force: bool = False


def _sync_public(s: dict) -> dict:
    """同步配置的对外视图（与移动端共用 `sync_webdav.public_config`）。"""
    return sync_webdav.public_config(s)


def _sync_remote_path(s: dict) -> str:
    return s.get("sync_remote_path") or SYNC_REMOTE_DEFAULT


def _sync_client(s: dict, **override) -> sync_webdav.WebDAVClient:
    return sync_webdav.WebDAVClient(
        override.get("sync_url") or s.get("sync_url", ""),
        override.get("sync_user", s.get("sync_user", "")),
        override.get("sync_password", s.get("sync_password", "")),
    )


def _sync_ready(s: dict) -> str:
    """返回错误文案；配置齐了返回空串。"""
    if not s.get("sync_url"):
        return "请先填写 WebDAV 地址"
    if not s.get("sync_passphrase"):
        return "请先设置同步口令（上传前用它加密，务必牢记）"
    return ""


def _local_stamp() -> str:
    """本地数据版本戳（个人库 + WAL 一起算，见 `sync_webdav.file_stamp`）。

    split 模式下只算 user.db：content.db 是题库，同步的是个人数据；把题库算进
    版本戳会让「换个题库文件」被误判成「本地数据变了」而触发假冲突。
    """
    return sync_webdav.file_stamp([str(_user_db_path())])


def _settle_local_stamp() -> str:
    """先 checkpoint 再取版本戳。

    上传结束时若 `-wal` 里还有已提交事务，SQLite 会在后续连接关闭时自动
    checkpoint，`-wal` 的 mtime/size 随之变化，刚存下的基准戳立刻“过期”，
    表现为刚上传完就提示「本机有未同步修改」（CI 上偶发）。先把 WAL 落盘
    并截断，再取戳，基准才是稳定的。
    """
    import sqlite3
    try:
        conn = db.open_connection(str(_user_db_path()), timeout=15)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()
    except sqlite3.Error as e:
        # checkpoint 失败只会让基准戳略微偏旧（多一次「有未同步修改」的提示），
        # 不该影响同步本身；但要记下来，否则偶发误报永远查不到原因。
        log.warning("同步前 WAL checkpoint 失败：%s", e)
    return _local_stamp()


def _device_name() -> str:
    return sync_webdav.device_name()


def _sync_pack(tmpdir) -> tuple:
    """打包桌面备份（个人库一致性快照 + settings.json + essay 题库）。

    返回 (zip 路径, 明文字节数)；清单与 `/api/backup/export` 保持一致，
    便于「云端恢复」后与手动导出包互换使用。split 模式下快照源是 user.db，
    不含题库（见 `api_backup_export` 的说明）。
    """
    import shutil
    from pathlib import Path as _P
    td = _P(tmpdir)
    snap = td / "goshor.db"
    try:
        db.snapshot_to(snap)
    except Exception:
        shutil.copyfile(_user_db_path(), snap)
    pairs = [(snap, "goshor.db")]
    if SETTINGS_PATH.exists():
        pairs.append((SETTINGS_PATH, "settings.json"))
    eq = DATA_DIR / "essay_questions.json"
    if eq.exists():
        pairs.append((eq, "essay_questions.json"))
    zp = sync_webdav.build_zip(pairs, td / "backup.zip")
    return zp, zp.stat().st_size


def _http_time_gt(modified: str, last_iso: str) -> bool:
    return sync_webdav.remote_newer(modified, last_iso)


@app.get("/api/sync/config")
def api_sync_config_get():
    return {"ok": True, "config": _sync_public(load_settings())}


@app.post("/api/sync/config")
def api_sync_config_set(b: SyncConfigIn):
    raw = {k: v for k, v in b.model_dump().items() if v is not None}
    save_settings(sync_patch(raw))
    return {"ok": True, "config": _sync_public(load_settings())}


@app.post("/api/sync/test")
def api_sync_test(b: SyncTestIn | None = None):
    s = load_settings()
    ov = {k: v for k, v in (b.model_dump() if b else {}).items() if v}
    try:
        if not (ov.get("sync_url") or s.get("sync_url")):
            return {"ok": False, "error": "请先填写 WebDAV 地址"}
        res = _sync_client(s, **ov).test()
    except sync_webdav.SyncError as e:
        return {"ok": False, "error": str(e)}
    if not res.get("ok"):
        return {"ok": False, "error": res.get("message", "连接测试失败")}
    return {"ok": True, "message": res.get("message", "连接成功"),
            "server": res.get("server", "")}


@app.post("/api/sync/up")
def api_sync_up():
    import shutil
    import tempfile
    s = load_settings()
    err = _sync_ready(s)
    if err:
        return {"ok": False, "error": err}
    remote = _sync_remote_path(s)
    tmpdir = tempfile.mkdtemp(prefix="goshore_sync_")
    try:
        zp, plain_size = _sync_pack(tmpdir)
        blob = sync_webdav.encrypt_bytes(zp.read_bytes(), s["sync_passphrase"])
        cli = _sync_client(s)
        cli.ensure_dirs(remote)
        size = cli.put(remote, blob)
    except sync_webdav.SyncError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:
        return {"ok": False, "error": f"打包备份失败：{e}"}
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    now = datetime.datetime.now().isoformat(timespec="seconds")
    stamp = _settle_local_stamp()
    save_settings({
        "sync_last_at": now, "sync_last_up_at": now,
        "sync_last_size": size, "sync_device": _device_name(),
        # 上传后本机就是云端的内容，重置基准 stamp，避免下次下载误报冲突
        "sync_local_stamp": stamp,
    })
    return {"ok": True, "size": size, "plain_size": plain_size,
            "remote": remote, "at": now, "note": "已加密上传（云端只见密文）"}


@app.get("/api/sync/remote")
def api_sync_remote():
    s = load_settings()
    if not s.get("sync_url"):
        return {"ok": False, "error": "请先填写 WebDAV 地址"}
    remote = _sync_remote_path(s)
    try:
        st = _sync_client(s).stat(remote)
    except sync_webdav.SyncError as e:
        return {"ok": False, "error": str(e)}
    if st is None:
        return {"ok": True, "exists": False, "remote": remote,
                "message": "云端还没有备份，请先在本机上传"}
    return {"ok": True, "exists": True, "remote": remote, "size": st["size"],
            "modified": st["modified"], "etag": st["etag"],
            "last_at": s.get("sync_last_at", ""),
            "local_changed": bool(s.get("sync_local_stamp")
                                  and _local_stamp() != s.get("sync_local_stamp"))}


@app.post("/api/sync/down")
def api_sync_down(b: SyncDownIn):
    import json as _json
    import shutil
    import tempfile
    s = load_settings()
    err = _sync_ready(s)
    if err:
        return {"ok": False, "error": err}
    remote = _sync_remote_path(s)
    try:
        cli = _sync_client(s)
        st = cli.stat(remote)
        if st is None:
            return {"ok": False, "error": "云端还没有备份，请先在本机上传"}
        # 冲突：本机自上次同步后又写了新数据，且云端也在此后更新过 → 需二次确认
        local_changed = bool(s.get("sync_local_stamp")
                             and _local_stamp() != s.get("sync_local_stamp"))
        if local_changed and _http_time_gt(st.get("modified", ""),
                                           s.get("sync_last_at", "")) and not b.force:
            return {"ok": False, "conflict": True, "size": st["size"],
                    "modified": st["modified"],
                    "error": "检测到冲突：本机自上次同步后又有新数据，云端同期也更新了。"
                             "继续将用云端覆盖本机，请确认后再试。"}
        blob = cli.get(remote)
    except sync_webdav.SyncError as e:
        return {"ok": False, "error": str(e)}
    if blob is None:
        return {"ok": False, "error": "云端还没有备份，请先在本机上传"}
    try:
        raw = sync_webdav.decrypt_bytes(blob, s["sync_passphrase"])
    except sync_webdav.SyncError as e:
        # 解不开就绝不落盘，避免「解出一堆乱码再覆盖本地」
        return {"ok": False, "error": str(e)}

    tmpdir = tempfile.mkdtemp(prefix="goshore_restore_")
    restored = []
    try:
        zp = Path(tmpdir) / "backup.zip"
        zp.write_bytes(raw)
        import zipfile
        try:
            with zipfile.ZipFile(zp) as z:
                names = z.namelist()
                if "goshor.db" not in names:
                    return {"ok": False, "error": "云端备份包中缺少 goshor.db"}
                z.extract("goshor.db", tmpdir)
                chk = db.open_connection(Path(tmpdir) / "goshor.db")
                chk.execute("SELECT 1")
                chk.close()
                restored.append("goshor.db")
                if "settings.json" in names:
                    z.extract("settings.json", tmpdir)
                    restored.append("settings.json")
                if "essay_questions.json" in names:
                    z.extract("essay_questions.json", tmpdir)
                    restored.append("essay_questions.json")
        except zipfile.BadZipFile:
            return {"ok": False, "error": "云端数据不是合法的备份包（口令是否用错？）"}

        # 本机的同步凭据不能被云端那份覆盖：DPAPI 密文跨机器解不开，
        # 覆盖后用户会「既连不上云、又丢了本地密钥」。先留好，落盘后回填。
        keep = {"sync_local_stamp": s.get("sync_local_stamp", "")}
        try:
            keep_disk = _json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        except Exception:
            keep_disk = {}
        for k in SYNC_KEYS + ("sync_local_stamp", "sync_last_at",
                              "sync_last_up_at", "sync_last_down_at",
                              "sync_last_size", "sync_device"):
            if k in s:
                keep[k] = s[k]
        for enc in ("sync_password_enc", "sync_passphrase_enc"):
            if keep_disk.get(enc):
                keep[enc] = keep_disk[enc]

        _replace_db_file(Path(tmpdir) / "goshor.db")
        if "settings.json" in restored:
            merged = _json.loads(
                (Path(tmpdir) / "settings.json").read_text(encoding="utf-8"))
            merged.update(keep)
            SETTINGS_PATH.write_text(
                _json.dumps(merged, ensure_ascii=False, indent=2),
                encoding="utf-8")
        else:
            save_settings(keep)
        if "essay_questions.json" in restored:
            shutil.copy2(Path(tmpdir) / "essay_questions.json",
                         DATA_DIR / "essay_questions.json")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    now = datetime.datetime.now().isoformat(timespec="seconds")
    save_settings({"sync_last_at": now, "sync_last_down_at": now,
                   "sync_last_size": len(blob),
                   "sync_local_stamp": _local_stamp()})
    return {"ok": True, "restored": restored, "size": len(blob), "at": now,
            "note": "已从云端恢复，请重启服务使数据生效"}


# ---------------- 申论 / 综应知识 ----------------

@app.get("/api/knowledge/essay")
def api_knowledge_essay():
    return knowledge.ESSAY_KNOWLEDGE


# ---------------- 申论 / 综应 AI 批改 ----------------

@app.get("/api/essay/rubrics")
def api_essay_rubrics():
    return {"items": [
        {"key": k, "name": v["name"], "hint": v["hint"], "default_score": v["default_score"]}
        for k, v in essay_rubric.RUBRICS.items()
    ]}


class EssayGradeIn(BaseModel):
    category: str
    question: str
    material: str = ""
    answer: str
    reference: str = ""       # 参考答案（真题库带出），空则 AI 自拟要点
    total_score: int = 0      # 0 = 用题型默认满分


def _sse(obj: dict) -> str:
    return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"


def resolve_grade_reference(b: EssayGradeIn) -> tuple[str, str, dict | None]:
    """决定本次批改用哪份「参考答案」，返回 `(reference, origin, hit)`。

    优先级（设计文档 4.2）：
      1. 考生自己贴/题库带出的参考答案 → origin="user"，最高优先，永不覆盖；
      2. 命中本地真题库且**高置信** → origin="exam_bank"，用固定的子项级采分点；
      3. 都没有 → origin="ai_generated"，由模型自拟要点。

    中等置信（关键词重叠 1–2 个）刻意**不用**：认错卷子时给一份别题的子项清单，
    比让模型自拟更糟（模型会照单判定，分数反而更偏）。
    """
    user_ref = (b.reference or "").strip()
    if user_ref:
        return user_ref, "user", None
    try:
        hit = exam_bank.match(b.question, b.material, b.category)
    except exam_bank.ExamBankError:
        # 题库文件不合规只影响「有没有参考答案」，不该让整次批改失败
        hit = None
    if hit and hit.get("confidence") == "high":
        ref = exam_bank.build_reference(hit["exam_id"], hit["q_no"])
        if ref.strip():
            return ref, "exam_bank", hit
    return "", "ai_generated", hit


@app.post("/api/essay/grade")
async def api_essay_grade(b: EssayGradeIn):
    """批改 2.0：结构化 JSON（要点命中表 + 四维评分 + 改写示范），解析失败降级为纯文本。"""
    r = essay_rubric.RUBRICS.get(b.category)
    if not r:
        raise HTTPException(400, "未知题型")
    if not b.question.strip() or not b.answer.strip():
        raise HTTPException(400, "题目与作答均不能为空")
    total = b.total_score if 10 <= b.total_score <= 100 else r["default_score"]

    reference, ref_origin, hit = resolve_grade_reference(b)
    if ref_origin == "exam_bank" and hit:
        # 真题库的分值是这道题的权威口径（同一套卷 15/20/25/40 分都有）。
        # 不覆盖 total 的话，子项之和与「满分 X 分」互相打架，模型会按 total
        # 重新分摊分值，等于把固定清单又改回浮动清单。
        total = max(1, int(round(float(hit.get("full_score") or total))))

    # 无真题且无用户参考时：优先复用同题同材料缓存过的固定评分要点；
    # 缓存缺失则在本次请求内先由题目+材料生成一次，再按固定要点批改。
    rubric_cached = False
    cache_key = ""
    if ref_origin == "ai_generated" and b.material.strip():
        cache_key = essay_rubric.rubric_cache_key(
            b.category, total, b.question, b.material)
        cached = db.get_essay_rubric(cache_key)
        if cached:
            reference = cached
            rubric_cached = True

    buffer: list[str] = []

    async def gen():
        nonlocal reference, rubric_cached
        if ref_origin == "ai_generated" and not reference and b.material.strip():
            yield _sse({"type": "phase", "text": "正在根据题目与材料拟定固定评分要点…"})
            try:
                raw_rubric = await ai.chat_once(
                    essay_rubric.build_rubric_messages(
                        b.category, total, b.question, b.material), 0.2)
            except RuntimeError as e:
                log.warning("固定评分要点生成失败，回落 AI 自拟：%s", e)
                raw_rubric = ""
            rubric_points = essay_rubric.parse_rubric_json(raw_rubric, total)
            if rubric_points:
                reference = essay_rubric.render_rubric_reference(rubric_points)
                rubric_cached = True
                try:
                    db.save_essay_rubric(cache_key, reference)
                except sqlite3.Error as e:
                    log.warning("固定评分要点缓存失败：%s", e)
        messages = essay_rubric.build_grade_messages(
            b.category, total, b.question, b.material, b.answer, reference)
        yield _sse({"type": "phase", "text": "正在拆解得分点并逐条评分…"})
        async for kind, payload in ai.stream_chat_with_temp(messages, 0.2):
            if kind == "delta":
                buffer.append(payload)
            elif kind == "error":
                yield _sse({"type": "error", "text": payload})
                return
        raw = "".join(buffer).strip()
        parsed = essay_rubric.parse_grade_json(raw)
        if parsed:
            parsed["score"] = max(0.0, min(float(total), float(parsed.get("score") or 0)))
            essay_rubric.enrich_dims(parsed, b.category, total)
            md_text = essay_rubric.render_grade_markdown(parsed, total)
            gid = db.save_essay_grade(
                b.category, b.question, b.answer, total, md_text,
                score=parsed["score"], level=parsed.get("level", ""),
                points_json=json.dumps(parsed["points"], ensure_ascii=False),
                dims_json=json.dumps(parsed["dims"], ensure_ascii=False),
                rewrite_json=json.dumps(parsed["rewrite"], ensure_ascii=False),
                source=ref_origin)
            # L3：失分点入复习队列。批改记录已落库，这一步失败不能吞掉结果，
            # 否则用户白等一次模型调用。
            try:
                db.record_essay_weak_points(gid, b.category, parsed.get("points"))
            except (sqlite3.Error, ValueError) as e:
                # 失分点入队失败不影响本次批改结果的返回，但要让用户/日志
                # 能看到「这次没进复习队列」。
                log.warning("作文失分点入复习队列失败 gid=%s：%s", gid, e)
            ev = {"type": "result", "data": parsed, "total": total,
                  "reference_origin": ref_origin,
                  "rubric_cached": bool(rubric_cached)}
            if ref_origin == "exam_bank" and hit:
                ev["reference_exam"] = {
                    "exam_id": hit["exam_id"],
                    "exam_full_name": hit.get("exam_full_name", ""),
                    "q_no": hit["q_no"],
                }
            yield _sse(ev)
            yield _sse({"type": "saved", "text": str(gid)})
        elif raw:
            gid = db.save_essay_grade(
                b.category, b.question, b.answer, total, raw, source=ref_origin)
            yield _sse({"type": "fallback", "text": raw,
                        "reference_origin": ref_origin})
            yield _sse({"type": "saved", "text": str(gid)})
        else:
            yield _sse({"type": "error", "text": "批改未返回内容，请重试"})

    return StreamingResponse(gen(), media_type="text/event-stream")


@app.get("/api/essay/weak")
def api_essay_weak(category: str = "", due_only: bool = False, limit: int = 100):
    """L3：申论薄弱采分点复习队列（按失分次数排序）。"""
    return {
        "items": db.list_essay_weak_points(category, due_only, limit),
        "summary": db.essay_weak_summary(),
    }


@app.get("/api/essay/weak/{wid}")
def api_essay_weak_detail(wid: int):
    """失分点复习详情：题目、原答、关联批改；批改缺失时带可读提示。"""
    item = db.get_essay_weak_detail(wid)
    if not item:
        raise HTTPException(404, "失分点不存在")
    return item


class EssayWeakReviewIn(BaseModel):
    id: int
    passed: bool
    rewrite: str = ""


@app.post("/api/essay/weak/review")
def api_essay_weak_review(b: EssayWeakReviewIn):
    """提交失分点补写与自评，按结果更新艾宾浩斯排期。"""
    item = db.review_essay_weak_point(b.id, b.passed, b.rewrite)
    if not item:
        raise HTTPException(404, "失分点不存在")
    return {"ok": True, "item": item, "summary": db.essay_weak_summary()}


@app.get("/api/essay/trend")
def api_essay_trend(category: str = "", limit: int = 30):
    """历史提分曲线：按题型（可选）返回历次批改得分率。"""
    return {"items": db.essay_score_trend(category, limit)}


# ---------------- EXAM-P1-001：内蒙古地方专题（同材五问） ----------------

@app.get("/api/topics")
def api_topics():
    return topics_service.topic_list(load_settings())


class TopicDraftIn(BaseModel):
    task_id: str
    topic_id: str = ""
    content: str = ""
    cursor_pos: int = 0
    selected_paragraph: str = ""
    panel: str = "answer"
    scroll: dict = {}


@app.get("/api/topics/drafts/{task_id}")
def api_topic_draft_get(task_id: str):
    return topics_service.get_draft(task_id)


@app.post("/api/topics/drafts")
def api_topic_draft_save(b: TopicDraftIn):
    return topics_service.save_draft(b.model_dump())


class TopicGradeIn(BaseModel):
    task_id: str
    answer: str = ""
    submission_id: str = ""
    mode: str = "local"
    self_items: dict = {}
    evidence_quotes: dict = {}
    parent_submission_id: str = ""
    revised_item_id: str = ""
    hint_used: bool = False
    force_full_review: bool = False


@app.post("/api/topics/grade")
def api_topic_grade(b: TopicGradeIn):
    return topics_service.grade_topic(b.model_dump())


class TopicEvidenceIn(BaseModel):
    material_id: str = ""
    task_id: str = ""
    quote: str = ""
    paragraph_id: str = ""


@app.post("/api/topics/verify-evidence")
def api_topic_verify_evidence(b: TopicEvidenceIn):
    return topics_service.verify_evidence(b.model_dump())


@app.get("/api/topics/grades/{gid}")
def api_topic_grade_detail(gid: int):
    out = topics_service.grade_detail(gid)
    if not out:
        raise HTTPException(404, "批改记录不存在")
    return out


@app.get("/api/topics/history")
def api_topic_history(task_id: str = "", topic_id: str = "", limit: int = 50):
    return topics_service.topic_history(task_id, topic_id, limit)


@app.get("/api/topics/sample-check")
def api_topics_sample_check():
    return topics_service.sample_check()


@app.get("/api/topics/{topic_id}")
def api_topic_detail(topic_id: str):
    out = topics_service.topic_detail(topic_id, load_settings())
    if not out:
        raise HTTPException(404, "专题不存在")
    return out


# ---------------- 面试模块（功能 2.3） ----------------

class InterviewGradeIn(BaseModel):
    qid: int = 0
    category: str = ""
    question: str
    answer: str
    think_ms: int = 0
    answer_ms: int = 0
    # EXAM-P2-001：可选会话标识与轮次；带上时点评结果直接写回该轮
    sid: str = ""
    round_no: int = -1
    kind: str = "answer"
    attempt: int = 1


@app.get("/api/interview/questions")
def api_interview_questions(category: str = ""):
    return {
        "items": db.list_interview_questions(category),
        "counts": db.interview_category_counts(),
        "categories": interview.CATEGORIES,
        "hints": interview.CATEGORY_HINT,
        "think_seconds": interview.THINK_SECONDS,
        "answer_seconds": interview.ANSWER_SECONDS,
    }


@app.get("/api/interview/question/{qid}")
def api_interview_question(qid: int):
    q = db.get_interview_question(qid)
    if not q:
        raise HTTPException(404)
    return q


@app.get("/api/interview/stats")
def api_interview_stats():
    return db.interview_stats()


@app.get("/api/interview/logs")
def api_interview_logs():
    return {"items": db.list_interview_logs()}


@app.get("/api/interview/log/{lid}")
def api_interview_log(lid: int):
    it = db.get_interview_log(lid)
    if not it:
        raise HTTPException(404)
    return it


@app.post("/api/interview/grade")
async def api_interview_grade(b: InterviewGradeIn):
    """AI 模拟考官：内容/逻辑/表达三维点评（结构化 JSON，失败降级纯文本）。"""
    if not b.question.strip() or not b.answer.strip():
        raise HTTPException(400, "题目与作答均不能为空")
    category = b.category or "综合分析"
    q = db.get_interview_question(b.qid) if b.qid else None
    messages = interview.build_grade_messages(
        category, b.question, b.answer, (q or {}).get("reference", ""))

    buffer: list[str] = []

    async def gen():
        yield _sse({"type": "phase", "text": "模拟考官正在点评…"})
        async for kind, payload in ai.stream_chat_with_temp(messages, 0.3):
            if kind == "delta":
                buffer.append(payload)
            elif kind == "error":
                yield _sse({"type": "error", "text": payload})
                return
        raw = "".join(buffer).strip()
        parsed = interview.parse_grade_json(raw)
        if parsed:
            md_text = interview.render_grade_markdown(parsed)
            gid = db.save_interview_log(
                b.qid, category, b.answer, parsed["content"], parsed["logic"],
                parsed["express"], md_text, b.think_ms, b.answer_ms)
            if b.sid and b.round_no >= 0:
                try:
                    db.score_interview_round(
                        b.sid, int(b.round_no), parsed["content"],
                        parsed["logic"], parsed["express"],
                        parsed.get("summary", ""), kind=b.kind or "answer",
                        attempt=int(b.attempt or 1))
                except Exception:      # 会话写入失败不影响点评返回
                    pass
            yield _sse({"type": "result", "data": parsed})
            yield _sse({"type": "saved", "text": str(gid)})
        elif raw:
            gid = db.save_interview_log(
                b.qid, category, b.answer, 0, 0, 0, raw, b.think_ms, b.answer_ms)
            yield _sse({"type": "fallback", "text": raw})
            yield _sse({"type": "saved", "text": str(gid)})
        else:
            yield _sse({"type": "error", "text": "点评未返回内容，请重试"})

    return StreamingResponse(gen(), media_type="text/event-stream")


# ---------------- 面试追问会话（EXAM-P2-001） ----------------

class InterviewSessionIn(BaseModel):
    scenario: str
    sid: str = ""


class InterviewAnswerIn(BaseModel):
    round_no: int = 0
    answer: str
    submit_key: str = ""
    think_ms: int = 0
    answer_ms: int = 0


class InterviewScoreIn(BaseModel):
    round_no: int = 0
    content: float = 0
    logic: float = 0
    express: float = 0
    comment: str = ""
    kind: str = "answer"
    attempt: int = 1


class InterviewRetellIn(BaseModel):
    round_no: int = 0
    answer: str = ""
    submit_key: str = ""


def _iv_call(fn, *args):
    try:
        return fn(*args)
    except interview_flow.FlowError as e:
        raise HTTPException(e.status, str(e))


@app.get("/api/interview/scenarios")
def api_interview_scenarios():
    return {
        "items": interview_session.scenario_list(),
        "rounds_planned": interview_session.ROUNDS_PLANNED,
        "weights": interview_session.SCORE_WEIGHTS,
        "version": interview_session.SCENARIO_VERSION,
    }


@app.post("/api/interview/session")
def api_interview_session_start(b: InterviewSessionIn):
    return _iv_call(interview_flow.start, b.scenario, b.sid)


@app.get("/api/interview/sessions")
def api_interview_sessions():
    return db.list_interview_sessions()


@app.get("/api/interview/session/{sid}")
def api_interview_session_get(sid: str):
    return _iv_call(interview_flow.get, sid)


@app.post("/api/interview/session/{sid}/answer")
def api_interview_session_answer(sid: str, b: InterviewAnswerIn):
    return _iv_call(interview_flow.answer, sid, b.round_no, b.answer,
                    b.submit_key, b.think_ms, b.answer_ms)


@app.get("/api/interview/session/{sid}/hints")
def api_interview_session_hints(sid: str):
    """点评失败时的降级内容：预置追问与自评清单。"""
    return _iv_call(interview_flow.hints, sid)


@app.post("/api/interview/session/{sid}/score")
def api_interview_session_score(sid: str, b: InterviewScoreIn):
    return _iv_call(interview_flow.score, sid, b.round_no, b.content, b.logic,
                    b.express, b.comment, b.kind, b.attempt)


@app.post("/api/interview/session/{sid}/retell")
def api_interview_session_retell(sid: str, b: InterviewRetellIn):
    return _iv_call(interview_flow.retell, sid, b.round_no, b.answer, b.submit_key)


@app.post("/api/interview/session/{sid}/finish")
def api_interview_session_finish(sid: str):
    return _iv_call(interview_flow.finish, sid)


@app.get("/api/essay/history")
def api_essay_history():
    items = db.list_essay_grades()
    # 列表只带总分摘要（结果第一行），不返回全文
    for it in items:
        first = (it["result"] or "").split("\n", 1)[0][:60]
        it["summary"] = first
        it.pop("result", None)
        it.pop("answer", None)
    return {"items": items}


@app.get("/api/essay/history/{gid}")
def api_essay_history_detail(gid: int):
    it = db.get_essay_grade(gid)
    if not it:
        raise HTTPException(404)
    return it


# ---------------- 申论 / 综应 真题库 ----------------

_ESSAY_Q_PATH = DATA_DIR / "essay_questions.json"


def _load_essay_questions() -> list[dict]:
    if not _ESSAY_Q_PATH.exists():
        return []
    try:
        return json.loads(_ESSAY_Q_PATH.read_text(encoding="utf-8"))
    except Exception:
        return []


@app.get("/api/essay/questions")
def api_essay_questions():
    """真题列表（不含材料/答案正文，减小传输）。"""
    return {"items": [
        {"id": q["id"], "exam": q.get("exam", ""), "category": q.get("category", ""),
         "title": q.get("title", ""), "total_score": q.get("total_score", 0),
         "has_reference": bool(q.get("reference"))}
        for q in _load_essay_questions()
    ]}


@app.get("/api/essay/question/{qid}")
def api_essay_question_detail(qid: str):
    for q in _load_essay_questions():
        if q["id"] == qid:
            return q
    raise HTTPException(404)


# ---------------- 真题套卷 ----------------

@app.get("/api/exams")
def api_exams(target: str = "", year: str = "", paper: str = "",
              subject: str = "", status: str = "", q: str = "",
              limit: int = 600, offset: int = 0):
    """真题套卷目录：筛选在截断前完成，保留卷名别名与年度/卷别元数据。"""
    res = db.list_exams_filtered(
        limit=max(1, min(2000, limit)), target=target, year=year,
        paper=paper, subject=subject, status=status, q=q,
        offset=max(0, offset))
    res["filters"] = {"target": target, "year": year, "paper": paper,
                      "subject": subject, "status": status, "q": q}
    return res


class ExamPaperIn(BaseModel):
    exam: str


@app.post("/api/exam-paper")
def api_exam_paper(b: ExamPaperIn):
    ids = db.exam_paper_ids(b.exam)
    n = len(ids)
    meta = db.exam_paper_meta(b.exam)
    if meta.get("target") in ("guokao", "neimenggu") and meta.get("subject") == "行测":
        minutes = 120 if n else 0
    else:
        minutes = max(10, round(n * 0.89)) if n else 0
    pv = db.reservation_preview(b.exam)
    return {
        "ids": ids, "minutes": minutes, "name": b.exam,
        "origin": "paper", "source_label": "原卷 · 真题套卷",
        "reserved_self": pv.get("reserved_self"),
        "overlaps": pv.get("overlaps", []),
        **meta,
    }


# ---------------- C类职测智能组卷 ----------------

# 事业单位联考C类《职测》规格：100题/90分钟/满分150
# 模块顺序与分值：常识20×1、言语25×1.6、数量分析15×2（数量5+资料10）、判断30×1.5、综合分析10×1.5
_CE_SPEC = [
    ("常识判断", 20, 1.0, None, None),
    ("言语理解", 25, 1.6, None, None),
    ("数量关系", 5, 2.0, None, None),
    ("资料分析", 10, 2.0, None, "material"),   # 按整篇材料抽
    ("判断推理", 30, 1.5, None, [
        ("图形推理", 5), ("定义判断", 10), ("类比推理", 5), ("逻辑判断", 10),
    ]),
    ("综合分析", 10, 1.5, ["策略制定", "实验设计"], None),
]


@app.post("/api/ce-paper")
def api_ce_paper():
    """按C类职测规格智能组卷。模块内按真实卷面顺序排列。"""
    import random
    conn = db.connect()
    try:
        cur = conn.cursor()
        protect_sql, protect_args = db.reservation_protect_sql(conn)
        ids: list[int] = []
        weights: dict[int, float] = {}
        short: list[str] = []

        def _take_from(where_sql: str, args: tuple, n: int) -> list[int]:
            rows = cur.execute(
                f"SELECT id FROM documents WHERE {where_sql}{protect_sql}",
                tuple(args) + protect_args).fetchall()
            pool = [r[0] for r in rows]
            random.shuffle(pool)
            return pool[:n]

        for module, n, score, kd_filter, sub_spec in _CE_SPEC:
            taken: list[int] = []
            if sub_spec == "material":
                # 资料分析：按整篇材料抽（同材料小题连续），凑满 n 题
                fp_rows = cur.execute(
                    "SELECT material_fp FROM documents "
                    "WHERE module='资料分析' AND material_fp!=''"
                    f"{protect_sql} "
                    "GROUP BY material_fp HAVING COUNT(*)>=5 "
                    "ORDER BY RANDOM()", protect_args).fetchall()
                for (fp,) in fp_rows:
                    if len(taken) >= n:
                        break
                    sub = cur.execute(
                        "SELECT id FROM documents WHERE material_fp=?"
                        f"{protect_sql} ORDER BY id LIMIT 5",
                        (fp,) + protect_args).fetchall()
                    taken.extend(r[0] for r in sub)
                taken = taken[:n]
            elif sub_spec:
                # 判断推理：按真实卷面顺序（图推→定义→类比→逻辑）分大类抽
                for top_kd, sub_n in sub_spec:
                    sub = _take_from(
                        "module=? AND kaodian LIKE ?", (module, top_kd + "%"), sub_n)
                    taken.extend(sub)
                    if len(sub) < sub_n:
                        short.append(f"{top_kd}（{len(sub)}/{sub_n}）")
            elif kd_filter:
                # 综合分析：策略制定/实验设计按材料组抽取（同材料小题连续）
                # 真实卷面：91-95策略制定（1组材料5题），96-100实验设计（1组材料5题）
                # 题库材料组3-4题/组，策略2组+实验2组凑满10题
                for kd in kd_filter:
                    fp_rows = cur.execute(
                        "SELECT material_fp FROM documents "
                        "WHERE module=? AND kaodian=? AND material_fp!=''"
                        f"{protect_sql} "
                        "GROUP BY material_fp ORDER BY RANDOM() LIMIT 2",
                        (module, kd) + protect_args).fetchall()
                    for (fp,) in fp_rows:
                        if len(taken) >= n:
                            break
                        sub = cur.execute(
                            "SELECT id FROM documents WHERE material_fp=?"
                            f"{protect_sql} ORDER BY id",
                            (fp,) + protect_args).fetchall()
                        taken.extend(r[0] for r in sub)
                # 单题补满（实验设计有4道单题）
                if len(taken) < n:
                    placeholders = ",".join("?" * len(kd_filter))
                    single_rows = cur.execute(
                        f"SELECT id FROM documents WHERE module=? AND kaodian IN ({placeholders}) "
                        "AND (material_fp='' OR material_fp IS NULL)"
                        f"{protect_sql} ORDER BY RANDOM()",
                        (module, *kd_filter) + protect_args).fetchall()
                    taken.extend(r[0] for r in single_rows)
                taken = taken[:n]
            else:
                taken = _take_from("module=?", (module,), n)

            if len(taken) < n:
                msg = f"{module}（{len(taken)}/{n}）"
                if protect_sql:
                    msg += " · 部分题被留卷排除"
                short.append(msg)
            ids.extend(taken)
            for i in taken:
                weights[i] = score

        return {
            "ids": ids,
            "weights": weights,
            "minutes": 90,
            "full_score": 150,
            "name": "事业单位C类·职测智能组卷",
            "short": short,
            "blocked_by_reservations": bool(protect_sql and not ids),
        }
    finally:
        conn.close()


# ---------------- 辨析卡进度 ----------------

@app.get("/api/cards/progress")
def api_cards_progress():
    return db.cards_progress()


# ---------------- 题库导出（打印为 PDF） ----------------

# 导出页是一次性拼成整页 HTML，题数越多内存/渲染越慢：2000 题约 1 万字/题，
# 已经够打印一本小册子；再往上建议分卷导出。
EXPORT_LIMIT_MAX = 2000
# doc_ids 导出（错题本勾选）上限：SQLite 变量上限 999，分批查询兜底
EXPORT_DOCID_MAX = 200

@app.get("/api/export/print")
def api_export_print(
    q: str = "", kind: str = "真题", module: str = "", daclass: str = "",
    region: str = "", year: str = "", exam: str = "",   # exam：整卷导出（一套真题全部题）
    limit: int = 100, with_answer: int = 1,
    full: int = 0,          # 1=导出当前筛选条件的全部题（内部批量取，突破 500 上限）
    doc_ids: str = "",  # 逗号分隔的 doc_id 列表（用于单题/多题/错题本导出）
    heading: str = "",  # G5：自定义大标题（如「错题本导出」），留空用「题库导出」
):
    limit = max(1, min(EXPORT_LIMIT_MAX, limit))

    # 统一「先批量取题、再拼装」：原先逐题调 db.get_doc（每题新建连接 + 查 marks/
    # answers），100 题要 16.3s；改成一次 IN 查询后 0.31s（53×）。
    if doc_ids:
        try:
            ids = [int(x) for x in doc_ids.split(",") if x.strip().isdigit()][:EXPORT_DOCID_MAX]
        except ValueError:
            ids = []
        brief = db.get_docs_brief(ids)
        picked = [brief[i] for i in ids if i in brief]   # 保持传入顺序
        total = len(picked)
    elif exam:
        # 整卷导出：按模块顺序取该套全部题，不受 limit 限制（一套卷动辄 100+ 题）
        ids = db.exam_paper_ids(exam)[:EXPORT_LIMIT_MAX]
        brief = db.get_docs_brief(ids)
        picked = [brief[i] for i in ids if i in brief]
        total = len(picked)
    elif full:
        # 全量导出：分页取完筛选结果（单页 500，最多 EXPORT_LIMIT_MAX 题）
        ids = []
        page = 1
        total = 0
        while len(ids) < EXPORT_LIMIT_MAX:
            rows, total = db.search_docs(
                q=q, kind=kind, module=module, daclass=daclass,
                region=region, year=year, page=page, page_size=500,
            )
            if not rows:
                break
            ids.extend(r["id"] for r in rows)
            if len(rows) < 500:
                break
            page += 1
        ids = ids[:EXPORT_LIMIT_MAX]
        brief = db.get_docs_brief(ids)
        picked = [brief[i] for i in ids if i in brief]
    else:
        rows, total = db.search_docs(
            q=q, kind=kind, module=module, daclass=daclass,
            region=region, year=year, page=1, page_size=limit,
        )
        brief = db.get_docs_brief([r["id"] for r in rows])
        picked = [brief[r["id"]] for r in rows if r["id"] in brief]

    items = []
    for d in picked:
        data = d["data"]
        answer = next((o["label"] for o in (data.get("options") or []) if o.get("correct")), "")
        items.append({
            "title": d["title"], "module": d["module"], "exam": d["exam"],
            "stem": data.get("stem", ""),
            # 资料分析等题的「给定材料」：不带上就只剩孤零零的问题，整卷没法做
            "material": data.get("material") or "",
            "options": data.get("options") or [],
            "answer": answer, "analysis": data.get("official") or data.get("reasoning") or "",
        })

    if doc_ids:
        title_suffix = f"指定 {len(items)} 题"
    elif exam:
        title_suffix = f"整卷 · {len(items)} 题"
    elif full:
        title_suffix = f"共 {total} 题（全量已导出 {len(items)} 题）"
    else:
        title_suffix = f"{total} 题（本次 {len(items)} 题）"
    export_heading = heading or ("考试卷导出" if exam else "题库导出")
    # 拼装逻辑与手机端共用（app/print_export.py），题干里的图片标签靠 rich_text 保留
    html = render_html(items, with_answer=bool(with_answer),
                       heading=export_heading, title_suffix=title_suffix,
                       subtitle=exam.strip())
    from fastapi.responses import HTMLResponse
    return HTMLResponse(html)


@app.get("/api/export/pdf")
def api_export_pdf(
    request: Request,
    q: str = "", kind: str = "真题", module: str = "", daclass: str = "",
    region: str = "", year: str = "", exam: str = "",
    limit: int = 100, with_answer: int = 1, full: int = 0,
    doc_ids: str = "", heading: str = "",
):
    """与 /api/export/print 同参数，但直接返回 PDF 文件（导出面板的默认格式）。

    内容复用打印页拼装逻辑，避免两套导出漂移；本机没装 Playwright/Chromium 时
    抛 501，前端据此自动退回「可打印网页」。
    """
    page = api_export_print(
        q=q, kind=kind, module=module, daclass=daclass, region=region,
        year=year, exam=exam, limit=limit, with_answer=with_answer,
        full=full, doc_ids=doc_ids, heading=heading,
    )
    try:
        pdf = html_to_pdf(page.body.decode("utf-8"), str(request.base_url))
    except PdfUnavailable as e:
        raise HTTPException(501, f"{e}；可改用「可打印网页」导出")

    # 文件名按「整卷名 / 自定义标题 / 模块」取名，去掉 Windows 不允许的字符
    stem = (exam or heading or module or q or "题库导出").strip()
    stem = re.sub(r'[\\/:*?"<>|\s]+', "", stem)[:60] or "题库导出"
    headers = {
        "Content-Disposition":
            "attachment; filename=\"goshore-export.pdf\"; "
            f"filename*=UTF-8''{quote(stem + '.pdf')}",
    }
    return Response(content=pdf, media_type="application/pdf", headers=headers)


# ---------------- 题单分享与好友 PK（功能 3.3） ----------------

class ShareCreateIn(BaseModel):
    ids: list[int] = []
    title: str = ""
    author: str = ""
    note: str = ""
    result: dict | None = None


@app.post("/api/share/create")
def api_share_create(b: ShareCreateIn, request: Request):
    """把一组题编码成自包含分享码（只含题号，不含题目内容与个人数据）。"""
    code = share.encode_set(b.ids, b.title, b.author, b.result)
    if not code:
        raise HTTPException(400, "题目列表为空，无法生成分享码")
    title = (b.title or "").strip()[:40]
    author = (b.author or "").strip()[:16]
    db.save_shared_set(code, title, b.ids[:200], author, (b.note or "").strip()[:80])
    base = str(request.base_url).rstrip("/")
    return {
        "ok": True, "code": code, "title": title,
        "count": len(b.ids), "author": author,
        "url": share.share_url(base, code),
        "url_mobile": share.share_url(base, code, mobile=True),
    }


class ShareOpenIn(BaseModel):
    code: str = ""


@app.post("/api/share/open")
def api_share_open(b: ShareOpenIn):
    """解析分享码；只保留本地题库中真实存在的题，并回报缺失数量。"""
    code = (b.code or "").strip()
    data = share.decode_set(code)
    if not data:
        raise HTTPException(400, "分享码无效或已损坏")
    items = db.get_docs_batch(data["ids"])
    found = [d["id"] for d in items]
    try:
        db.bump_shared_set_play(code)
    except sqlite3.Error as e:
        # 播放计数只用于「热门分享」排序，失败不该影响打开分享码
        log.warning("分享码播放计数失败：%s", e)
    return {
        "ok": True,
        "title": data["title"],
        "author": data.get("author", ""),
        "result": data.get("result"),
        "ids": found,
        "missing": len(data["ids"]) - len(found),
        "total": len(data["ids"]),
    }


@app.get("/api/share/list")
def api_share_list():
    """本机创建过的分享题单（便于二次分发）。"""
    return {"items": db.list_shared_sets()}


class PkSubmitIn(BaseModel):
    code: str = ""
    who: str = ""
    total: int = 0
    ok: int = 0
    ms: int = 0


@app.post("/api/pk/submit")
def api_pk_submit(b: PkSubmitIn):
    """提交本次成绩并返回该题单 PK 榜（正确率优先、用时次之）。"""
    code = (b.code or "").strip()
    if not code:
        raise HTTPException(400, "缺少题单分享码")
    rid = db.save_pk_record(code, (b.who or "").strip()[:16], b.total, b.ok, b.ms)
    return {
        "ok": True, "id": rid,
        "best": db.pk_best(code),
        "records": db.list_pk_records(code, limit=20),
    }


@app.get("/api/pk/{code}")
def api_pk_list(code: str):
    return {"records": db.list_pk_records(code, limit=50), "best": db.pk_best(code)}


# ---------------- 移动端在局域网访问时的账号占位 ----------------
# 桌面版本质是单用户本机模式（data/user.db），没有账号体系；账号相关接口只存在于
# Android 内置服务（android/.../goshor_server.py）。但 run.py --lan 打印的手机地址
# 正是 /m/，而 /m/ 启动第一件事就是请求 /api/auth/me——缺了它，手机一打开就是
# 「启动失败：404」。这里返回固定的游客身份，登录/注册明确拒绝并提示原因。
_GUEST_ME = {"uid": 0, "username": None, "isGuest": True}


@app.get("/api/auth/me")
def api_auth_me():
    return _GUEST_ME


@app.get("/api/auth/profiles")
def api_auth_profiles():
    # 桌面版没有多账号，登录页的「本机已有账号」区域保持为空
    return {"items": []}


@app.post("/api/auth/logout")
def api_auth_logout():
    # 「以游客身份继续」走这里：桌面版本来就是游客单库
    return _GUEST_ME


@app.post("/api/auth/login")
def api_auth_login():
    raise HTTPException(403, "桌面版为单用户模式，请以游客身份继续")


@app.post("/api/auth/register")
def api_auth_register():
    raise HTTPException(403, "桌面版为单用户模式，无需注册")


app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")

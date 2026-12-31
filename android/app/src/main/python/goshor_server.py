"""GOSHORE 安卓独立版 · 内置本地服务器

标准库 http.server 实现（不依赖 FastAPI，启动快、体积小），
复用桌面端 app.db / app.formula_drill 核心逻辑，保证做题规则一致。
由 Java 端通过 Chaquopy 调用 start()，返回监听端口。
"""
from __future__ import annotations

import asyncio
import json
import mimetypes
import posixpath
import sqlite3
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from app import accounts, ai, argument, attach, config, db, essay_rubric, exam_targets, formula_drill, importer, interview, interview_flow, interview_session, kb, knowledge, note_weak, ocr, plan_service, planner, print_export, share, shenlun_notes, speedcalc, sync_webdav, topics_service, variant, wordfill, xingce_notes, zy_notes

# 运行路径（Java 注入）
_DB_PATH: Path = Path("")
_IMG_DIR: Path = Path("")
_WEB_DIR: Path = Path("")
_USERS_DIR: Path = Path("")

_lock = threading.Lock()  # 串行化写操作，手机单用户场景足够


def _today_str() -> str:
    """本地日期 YYYY-MM-DD（学习计划按本地日切分）。"""
    import datetime as _dt
    return _dt.date.today().isoformat()

# 端点已退役的模型名 → 当前可用名。手机端设置是独立的
# users/data_<uid>.settings.json，不能只改桌面 config.DEFAULTS。
_MOBILE_MODEL_ALIASES = {
    "deepseek-v4.1-flash-20261017": "deepseek-flash",
    "deepseek-chat": "deepseek-flash",
}


def _normalize_mobile_model(s: dict) -> None:
    for key in ("deepseek_model", "deepseek_vision_model"):
        value = s.get(key)
        if isinstance(value, str):
            s[key] = _MOBILE_MODEL_ALIASES.get(value.strip(), value)


_MOBILE_SETTINGS_DEFAULTS = {
    "deepseek_base_url": "https://api.deepseek.com",
    "deepseek_api_key": "",
    "deepseek_model": "deepseek-flash",
    # AI 深度思考开关（与桌面 config.DEFAULTS 同口径，默认开）
    "ai_thinking": True,
    # N3 考试倒计时：'YYYY-MM-DD'，空则首页不显示横幅
    "exam_date": "",
    # N2 学习提醒：开关 / 每日提醒时间 'HH:mm' / 仅当天计划未完成时提醒
    "reminder_on": False,
    "reminder_time": "20:00",
    "reminder_plan_only": False,
    # G2 每日目标：题量 / 专注分钟（0 表示该项不设目标）
    "daily_goal_questions": 30,
    "daily_goal_minutes": 30,
    # EXAM-P0 备考目标（与桌面 config.DEFAULTS 同口径，旧用户默认事业单位 C 类）
    "exam_targets": exam_targets.default_targets(),
    # O1 多设备加密同步（WebDAV）——与桌面 config.DEFAULTS 同口径
    "sync_enabled": False,
    "sync_url": "",
    "sync_user": "",
    "sync_remote_path": "goshore/backup.gsync",
    "sync_wifi_only": False,
    "sync_last_at": "",
    "sync_last_up_at": "",
    "sync_last_down_at": "",
    "sync_last_size": 0,
    "sync_device": "",
    "sync_local_stamp": "",
}


def _mobile_load_settings() -> dict:
    """按身份读取手机端设置（users/data_<uid>.settings.json）。"""
    uid = accounts.get_session()
    p = _USERS_DIR / f"data_{uid}.settings.json"
    s = dict(_MOBILE_SETTINGS_DEFAULTS)
    if p.exists():
        try:
            s.update(json.loads(p.read_text(encoding="utf-8")))
        except Exception:
            pass
    _normalize_mobile_model(s)
    s["exam_targets"] = exam_targets.normalize_targets(s.get("exam_targets"))
    return s


def _run_async(coro):
    """在请求线程中运行协程（每线程独立事件循环）。"""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _empty_pool_extra(ids):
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


# wordfill / ai / importer 模块复用手机端设置读取（替代桌面 config.load_settings）
wordfill.load_settings = _mobile_load_settings
ai.load_settings = _mobile_load_settings
importer.load_settings = _mobile_load_settings


def _mobile_image_exists(rel: str) -> bool:
    try:
        if not _IMG_DIR:
            return False
        root = _IMG_DIR.resolve()
        fp = (root / rel).resolve()
        fp.relative_to(root)
        return fp.is_file()
    except (OSError, ValueError):
        return False


importer.image_exists = _mobile_image_exists


def _mobile_save_settings(patch: dict) -> None:
    """按身份合并写入手机端设置（原子替换）。"""
    uid = accounts.get_session()
    p = _USERS_DIR / f"data_{uid}.settings.json"
    s = _mobile_load_settings()
    s.update(patch)
    _normalize_mobile_model(s)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(s, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    tmp.replace(p)


# ---------------- DeepSeek 连通性验证 ----------------

async def _settings_test() -> dict:
    """保存设置后用最小请求（1 token）验证 Key 连通性，返回明确失败原因。"""
    import httpx
    s = _mobile_load_settings()
    key = s.get("deepseek_api_key") or ""
    if not key:
        return {"ok": False, "error": "尚未填写 API Key"}
    payload = {
        "model": s.get("deepseek_model") or "deepseek-flash",
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 1,
        "stream": False,
    }
    url = (s.get("deepseek_base_url") or "https://api.deepseek.com"
           ).rstrip("/") + "/chat/completions"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(20.0)) as client:
            r = await client.post(
                url, json=payload,
                headers={"Authorization": f"Bearer {key}"})
    except Exception as e:
        return {"ok": False,
                "error": f"网络连接失败（{e.__class__.__name__}），请检查接口地址与网络"}
    if r.status_code == 200:
        return {"ok": True}
    if r.status_code in (401, 403):
        return {"ok": False, "error": "Key 无效或未授权（401），请重新复制完整 Key"}
    if r.status_code == 404:
        return {"ok": False, "error": "接口地址有误（404），请核对接口地址"}
    if r.status_code == 429:
        return {"ok": False, "error": "账户额度不足或被限流（429），请到平台充值/稍后再试"}
    return {"ok": False,
            "error": f"API 返回 {r.status_code}：{r.text[:120]}"}


# ---------------- 备份 / 恢复（整包：accounts.db + 全部 data_*.db） ----------------

_BACKUP_FMT = 2  # 备份格式版本：2 = 整包（含账号库，可整包还原）


def _users_data_dbs() -> list:
    """users 目录下全部个人库文件 data_<uid>.db（排除临时文件）。"""
    return sorted(p for p in _USERS_DIR.glob("data_*.db")
                  if not p.name.endswith((".restore", ".tmp", ".new")))


def _checkpoint_file(p: Path) -> None:
    """把单个 sqlite 文件的 WAL 全部落回主库，保证单文件可整体复制。"""
    try:
        c = sqlite3.connect(str(p))
        try:
            c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            c.close()
    except Exception:
        pass


def _mobile_backup_export(include_key: bool) -> dict:
    """整包备份：accounts.db + 全部 data_*.db + 各账号设置 + manifest.json。

    恢复时整包还原，账号密码原样可用，无需重新注册。
    """
    import datetime, zipfile
    acc_db = _USERS_DIR / "accounts.db"
    if acc_db.exists():
        _checkpoint_file(acc_db)
    for p in _users_data_dbs():
        _checkpoint_file(p)
    meta = {
        "app": "goshore-mobile",
        "fmt": _BACKUP_FMT,
        "exported_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "include_key": include_key,
        "accounts": accounts.profiles(),
    }
    out_dir = _USERS_DIR / "exports"
    out_dir.mkdir(parents=True, exist_ok=True)
    name = f"goshore_backup_{datetime.datetime.now():%Y%m%d_%H%M}.zip"
    out = out_dir / name
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json",
                   json.dumps(meta, ensure_ascii=False, indent=2))
        if acc_db.exists():
            z.write(acc_db, "accounts.db")
        for p in _users_data_dbs():
            z.write(p, p.name)
            sp = _USERS_DIR / (p.stem + ".settings.json")
            if sp.exists():
                try:
                    s = json.loads(sp.read_text(encoding="utf-8"))
                except Exception:
                    s = {}
                if not include_key:
                    s.pop("deepseek_api_key", None)
                z.writestr(sp.name,
                           json.dumps(s, ensure_ascii=False, indent=2))
    return {"ok": True, "path": str(out), "name": name,
            "size": out.stat().st_size, "accounts": len(meta["accounts"])}


def _mobile_backup_status() -> dict:
    """备份诊断：各账号个人库体积、作答数、最近一次导出时间。"""
    import datetime
    total_bytes = answers = notes = 0
    integrity = "ok"
    for p in _users_data_dbs():
        total_bytes += p.stat().st_size
        try:
            c = sqlite3.connect(str(p), timeout=10)
            try:
                answers += c.execute("SELECT COUNT(*) FROM answers").fetchone()[0]
                try:
                    notes += c.execute("SELECT COUNT(*) FROM doc_notes").fetchone()[0]
                except sqlite3.Error:
                    pass
            finally:
                c.close()
        except sqlite3.Error:
            integrity = "error"
    exports = sorted((_USERS_DIR / "exports").glob("goshore_backup_*.zip"),
                     key=lambda p: p.stat().st_mtime)
    last = ""
    if exports:
        last = datetime.datetime.fromtimestamp(
            exports[-1].stat().st_mtime).isoformat(timespec="seconds")
    return {
        "ok": integrity == "ok",
        "integrity": integrity,
        "user_bytes": total_bytes,
        "answers": answers,
        "notes": notes,
        "accounts": len(accounts.profiles()),
        "last_backup_at": last,
    }


def _mobile_backup_import(data_b64: str) -> dict:
    """恢复备份：整包格式（manifest.json/accounts.db）优先；兼容旧版单账号包。"""
    import base64, io, zipfile
    try:
        raw = base64.b64decode(data_b64)
    except Exception:
        return {"ok": False, "error": "备份数据解码失败"}
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile:
        return {"ok": False, "error": "不是合法的 zip 备份包"}
    with zf:
        names = set(zf.namelist())
        if "accounts.db" in names:
            return _restore_full(zf, names)
        if "data.db" in names:
            return _restore_legacy(zf, names)
        return {"ok": False, "error": "备份包中缺少 accounts.db / data.db"}


def _restore_full(zf, names: set) -> dict:
    """整包还原：覆盖 users 目录下账号库与全部个人库，恢复后需重新登录。"""
    import re as _re
    # 1) 读出全部库文件并逐个校验（全部通过才动现有数据）
    payload = {}
    for n in sorted(names):
        if n == "accounts.db" or _re.fullmatch(r"data_\d+\.db", n):
            payload[n] = zf.read(n)
    settings = {}
    for n in sorted(names):
        if _re.fullmatch(r"data_\d+\.settings\.json", n):
            settings[n] = zf.read(n)
    tmps = []
    err = None
    for n, b in payload.items():
        tmp = _USERS_DIR / ("restore_" + n)
        tmp.write_bytes(b)
        tmps.append(tmp)
        try:
            chk = sqlite3.connect(f"file:{tmp.as_posix()}?mode=ro", uri=True)
            try:
                integ = chk.execute("PRAGMA integrity_check").fetchone()[0]
            finally:
                chk.close()
            if integ != "ok":
                err = f"{n} 校验失败，备份已损坏"
        except Exception as e:
            err = f"备份校验失败：{e}"
        if err:
            break
    if err:
        for t in tmps:
            t.unlink(missing_ok=True)
        return {"ok": False, "error": err}

    # 2) 替换 users 目录下的账号库与个人库（含 WAL/SHM 残留）
    with _lock:
        try:
            victims = [_USERS_DIR / "accounts.db"] + _users_data_dbs()
            for p in victims:
                for ext in ("", "-wal", "-shm"):
                    f = Path(str(p) + ext) if ext else p
                    f.unlink(missing_ok=True)
            for n in payload:
                (_USERS_DIR / ("restore_" + n)).replace(_USERS_DIR / n)
            for n, b in settings.items():
                (_USERS_DIR / n).write_bytes(b)
            # 会话失效：回到游客，恢复后用原账号密码直接登录
            accounts.set_session(0)
            db.set_user(0)
        except Exception as e:
            return {"ok": False, "error": f"写入恢复文件失败：{e}"}
        finally:
            for t in tmps:
                t.unlink(missing_ok=True)

    total_answers = 0
    for n in payload:
        if not n.startswith("data_"):
            continue
        try:
            c = sqlite3.connect(str(_USERS_DIR / n))
            try:
                total_answers += c.execute(
                    "SELECT COUNT(*) FROM answers").fetchone()[0]
            finally:
                c.close()
        except Exception:
            pass
    accs = accounts.profiles()
    return {"ok": True, "accounts": accs, "answers": total_answers,
            "restored": sorted(payload) + sorted(settings)}


def _restore_legacy(zf, names: set) -> dict:
    """旧版单账号备份（data.db + settings.json）：恢复到当前登录账号。"""
    uid = accounts.get_session()
    dbp = _USERS_DIR / f"data_{uid}.db"
    setp = _USERS_DIR / f"data_{uid}.settings.json"
    db_bytes = zf.read("data.db")
    settings_bytes = (zf.read("settings.json")
                      if "settings.json" in names else None)

    # 先落临时文件并校验 SQLite
    tmp = dbp.with_name(dbp.name + ".restore")
    tmp.write_bytes(db_bytes)
    chk = sqlite3.connect(f"file:{tmp.as_posix()}?mode=rw", uri=True)
    try:
        integ = chk.execute("PRAGMA integrity_check").fetchone()[0]
        ans_n = chk.execute("SELECT COUNT(*) FROM answers").fetchone()[0]
    finally:
        chk.close()
    if integ != "ok":
        tmp.unlink(missing_ok=True)
        return {"ok": False, "error": "备份数据库校验失败"}

    # 覆盖个人库，清掉旧 WAL/SHM
    for ext in ("-wal", "-shm"):
        p = Path(str(dbp) + ext)
        if p.exists():
            p.unlink()
    tmp.replace(dbp)
    restored = ["data.db"]

    # 设置：备份无 Key 时保留当前 Key
    if settings_bytes:
        try:
            inc = json.loads(settings_bytes.decode("utf-8"))
        except Exception:
            inc = None
        if isinstance(inc, dict):
            cur = _mobile_load_settings()
            keep_key = cur.get("deepseek_api_key", "")
            cur.update(inc)
            if "deepseek_api_key" not in inc:
                cur["deepseek_api_key"] = keep_key
            setp.write_text(
                json.dumps(cur, ensure_ascii=False, indent=2),
                encoding="utf-8")
            restored.append("settings.json")

    # 恢复后统计（新连接读新库）
    conn = db.connect()
    try:
        counts = {t: conn.execute(f"SELECT COUNT(*) c FROM {t}").fetchone()["c"]
                  for t in ("answers", "marks", "review_plan", "cards",
                            "essay_grades", "doubts")}
    finally:
        conn.close()
    return {"ok": True, "restored": restored,
            "answers": ans_n, "counts": counts}


# ---------------- O1 多设备加密同步（WebDAV，与桌面同构） ----------------
# 复用本机已有的整包备份能力：上传 = 导出 zip → 口令派生密钥加密 → PUT；
# 下载 = GET → 解密 → 走 `_mobile_backup_import` 还原。明文不出本机。

def _now_iso() -> str:
    import datetime
    return datetime.datetime.now().isoformat(timespec="seconds")


def _mobile_local_stamp() -> str:
    """本地数据版本戳（账号库 + 全部个人库，含各自 -wal）。

    与桌面同口径：只看主库 mtime 会漏判 WAL 里的新数据，见
    `sync_webdav.file_stamp`。
    """
    files = [str(_USERS_DIR / "accounts.db")] + [str(p) for p in _users_data_dbs()]
    return sync_webdav.file_stamp(files)


def _mobile_sync_ready(s: dict) -> str:
    if not s.get("sync_url"):
        return "请先填写 WebDAV 地址"
    if not s.get("sync_passphrase"):
        return "请先设置同步口令（上传前用它加密，务必牢记）"
    return ""


def _mobile_sync_client(s: dict, **ov) -> "sync_webdav.WebDAVClient":
    return sync_webdav.WebDAVClient(
        ov.get("sync_url") or s.get("sync_url", ""),
        ov.get("sync_user", s.get("sync_user", "")),
        ov.get("sync_password", s.get("sync_password", "")),
    )


def _mobile_sync_test(b: dict) -> dict:
    s = _mobile_load_settings()
    ov = {k: b[k] for k in ("sync_url", "sync_user", "sync_password")
          if isinstance(b.get(k), str) and b[k]}
    if not (ov.get("sync_url") or s.get("sync_url")):
        return {"ok": False, "error": "请先填写 WebDAV 地址"}
    try:
        res = _mobile_sync_client(s, **ov).test()
    except sync_webdav.SyncError as e:
        return {"ok": False, "error": str(e)}
    if not res.get("ok"):
        return {"ok": False, "error": res.get("message", "连接测试失败")}
    return {"ok": True, "message": res.get("message", "连接成功"),
            "server": res.get("server", "")}


def _mobile_sync_remote() -> dict:
    s = _mobile_load_settings()
    if not s.get("sync_url"):
        return {"ok": False, "error": "请先填写 WebDAV 地址"}
    remote = s.get("sync_remote_path") or config.SYNC_REMOTE_DEFAULT
    try:
        st = _mobile_sync_client(s).stat(remote)
    except sync_webdav.SyncError as e:
        return {"ok": False, "error": str(e)}
    if st is None:
        return {"ok": True, "exists": False, "remote": remote,
                "message": "云端还没有备份，请先在本机上传"}
    return {"ok": True, "exists": True, "remote": remote, "size": st["size"],
            "modified": st["modified"], "etag": st["etag"],
            "last_at": s.get("sync_last_at", ""),
            "local_changed": bool(s.get("sync_local_stamp")
                                  and _mobile_local_stamp() != s.get("sync_local_stamp"))}


def _mobile_sync_up() -> dict:
    s = _mobile_load_settings()
    err = _mobile_sync_ready(s)
    if err:
        return {"ok": False, "error": err}
    remote = s.get("sync_remote_path") or config.SYNC_REMOTE_DEFAULT
    # include_key=False：云端包只放学习数据；DeepSeek Key 换机后重填一次即可，
    # 不把长期有效的第三方 Key 放进任何可上传的包（与手动导出默认一致）。
    res = _mobile_backup_export(False)
    if not res.get("ok"):
        return res
    try:
        blob = sync_webdav.encrypt_bytes(Path(res["path"]).read_bytes(),
                                         s["sync_passphrase"])
        cli = _mobile_sync_client(s)
        cli.ensure_dirs(remote)
        size = cli.put(remote, blob)
    except sync_webdav.SyncError as e:
        return {"ok": False, "error": str(e)}
    now = _now_iso()
    _mobile_save_settings({
        "sync_last_at": now, "sync_last_up_at": now, "sync_last_size": size,
        "sync_device": sync_webdav.device_name(),
        "sync_local_stamp": _mobile_local_stamp(),
    })
    return {"ok": True, "size": size, "plain_size": res.get("size", 0),
            "remote": remote, "at": now, "note": "已加密上传（云端只见密文）"}


def _write_sync_state_all(state: dict) -> None:
    """把同步状态写进 users 目录下每个账号设置。

    恢复整包后会话被重置为游客（见 `_restore_full`），此时按当前 uid 写
    会落到游客设置上、用户登录后又读到旧状态，所以逐个账号写一遍。
    """
    files = sorted(_USERS_DIR.glob("data_*.settings.json"))
    if not files:
        _mobile_save_settings(state)
        return
    for p in files:
        try:
            cur = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            cur = {}
        cur.update(state)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        tmp.replace(p)


def _mobile_sync_down(force: bool) -> dict:
    import base64
    s = _mobile_load_settings()
    err = _mobile_sync_ready(s)
    if err:
        return {"ok": False, "error": err}
    remote = s.get("sync_remote_path") or config.SYNC_REMOTE_DEFAULT
    try:
        cli = _mobile_sync_client(s)
        st = cli.stat(remote)
        if st is None:
            return {"ok": False, "error": "云端还没有备份，请先在本机上传"}
        # 冲突：本机自上次同步后又写了新数据，且云端也在此后更新过 → 需二次确认
        local_changed = bool(s.get("sync_local_stamp")
                             and _mobile_local_stamp() != s.get("sync_local_stamp"))
        if (local_changed and not force
                and sync_webdav.remote_newer(st.get("modified", ""),
                                             s.get("sync_last_at", ""))):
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

    res = _mobile_backup_import(base64.b64encode(raw).decode("ascii"))
    if not res.get("ok"):
        return res
    now = _now_iso()
    # 整包还原会带上云端那份账号设置里的同步配置（同账号同配置，符合预期）；
    # 这里只刷新「上次同步」状态，供下次上传/下载做冲突判断。
    _write_sync_state_all({
        "sync_last_at": now, "sync_last_down_at": now,
        "sync_last_size": len(blob),
        "sync_local_stamp": _mobile_local_stamp(),
    })
    return {"ok": True, "size": len(blob), "at": now, "need_login": True,
            "restored": res.get("restored"), "accounts": res.get("accounts"),
            "note": "已从云端恢复，请重新登录账号"}


# ---------------- 题库热更新 ----------------

# 「检查更新」拉取的 GitHub Releases 地址（最新发行版）
_UPDATE_RELEASES_API = (
    "https://api.github.com/repos/2936341939/GOSHORE/releases/latest")


def _shared_db_meta() -> dict:
    """只读打开共享题库，读 bank_meta 版本信息（无该表视为 v1 出厂版）。"""
    info = {"version": 1, "docs": 0, "date": ""}
    if not _DB_PATH.exists():
        return info
    uri = _DB_PATH.resolve().as_uri() + "?mode=ro"
    c = sqlite3.connect(uri, uri=True)
    try:
        info["docs"] = c.execute(
            "SELECT COUNT(*) FROM documents").fetchone()[0]
        has = c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='bank_meta'").fetchone()
        if has:
            for k, v in c.execute("SELECT key, value FROM bank_meta"):
                if k == "version":
                    info["version"] = int(v)
                elif k == "date":
                    info["date"] = v
    finally:
        c.close()
    return info


def _mobile_update_apply(data_b64: str) -> dict:
    """选择题库更新包：校验 → 旧库改名 .bak → 写入新库 + 解压增量图片。

    校验规则：manifest 版本 > 当前版本；新库可打开、完整性通过且题数正常
    （与 manifest.docs 一致）。任何一步失败都不动现有题库。
    """
    import base64, io, zipfile
    try:
        raw = base64.b64decode(data_b64)
    except Exception:
        return {"ok": False, "error": "更新包数据解码失败"}
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile:
        return {"ok": False, "error": "不是合法的 zip 更新包"}
    with zf:
        names = zf.namelist()
        if "manifest.json" not in names or "goshor.db" not in names:
            return {"ok": False, "error": "更新包缺少 manifest.json 或 goshor.db"}
        try:
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            new_ver = int(manifest["version"])
        except Exception:
            return {"ok": False, "error": "manifest.json 解析失败"}
        cur = _shared_db_meta()
        if new_ver <= cur["version"]:
            return {"ok": False,
                    "error": f"更新包 v{new_ver} 不高于当前题库 "
                             f"v{cur['version']}，无需更新"}
        # 新库先落临时文件，校验通过后再替换
        tmp = _DB_PATH.with_name(_DB_PATH.name + ".new")
        tmp.write_bytes(zf.read("goshor.db"))
        try:
            c = sqlite3.connect(f"file:{tmp.as_posix()}?mode=ro", uri=True)
            try:
                integ = c.execute("PRAGMA integrity_check").fetchone()[0]
                docs = c.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
            finally:
                c.close()
        except Exception as e:
            tmp.unlink(missing_ok=True)
            return {"ok": False, "error": f"新题库无法打开：{e}"}
        if integ != "ok" or docs <= 0:
            tmp.unlink(missing_ok=True)
            return {"ok": False, "error": "新题库校验失败（文件损坏或无题目）"}
        if manifest.get("docs") is not None and int(manifest["docs"]) != docs:
            tmp.unlink(missing_ok=True)
            return {"ok": False,
                    "error": f"题数与 manifest 不符（{docs} ≠ "
                             f"{manifest['docs']}），更新包不可信"}
        # 旧库改名 .bak 留后路，再写入新库
        bak = _DB_PATH.with_name(_DB_PATH.name + ".bak")
        try:
            bak.unlink(missing_ok=True)
            if _DB_PATH.exists():
                _DB_PATH.rename(bak)
            tmp.replace(_DB_PATH)
        except Exception as e:
            tmp.unlink(missing_ok=True)
            return {"ok": False, "error": f"替换题库失败：{e}"}
        # 解压增量图片（防路径穿越）
        n_img = 0
        img_root = _IMG_DIR.resolve()
        for n in names:
            if not n.startswith("img/") or n.endswith("/"):
                continue
            out = (_IMG_DIR / n[4:]).resolve()
            try:
                out.relative_to(img_root)
            except ValueError:
                continue
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(zf.read(n))
            n_img += 1
    return {"ok": True, "version": new_ver, "docs": docs, "images": n_img,
            "date": manifest.get("date", ""), "need_restart": True}


def _mobile_update_check() -> dict:
    """拉 GitHub Releases 最新题库更新包版本号，与本地比对。"""
    import re as _re
    import urllib.request
    cur = _shared_db_meta()
    try:
        req = urllib.request.Request(
            _UPDATE_RELEASES_API,
            headers={"User-Agent": "goshore-mobile",
                     "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return {"ok": False, "current": cur,
                "error": "检查失败（网络不可达），可在「导入 → 题库更新」"
                         "手动选择更新包"}
    latest, url = 0, ""
    for a in data.get("assets", []):
        m = _re.search(r"goshor-update-v(\d+)\.zip", a.get("name", ""))
        if m and int(m.group(1)) > latest:
            latest = int(m.group(1))
            url = a.get("browser_download_url", "")
    if not latest:  # 没有标准命名资产时退而用 tag 号
        m = _re.search(r"v(\d+)", data.get("tag_name", ""))
        if m:
            latest = int(m.group(1))
    if not latest:
        return {"ok": False, "current": cur,
                "error": "未在 Releases 中找到题库更新包，可手动选择更新包"}
    return {"ok": True, "current": cur, "latest": latest,
            "has_update": latest > cur["version"], "url": url}


def configure(db_path: str, img_dir: str, web_dir: str) -> None:
    global _DB_PATH, _IMG_DIR, _WEB_DIR
    _DB_PATH = Path(db_path)
    _IMG_DIR = Path(img_dir)
    _WEB_DIR = Path(web_dir)
    db.enable_mobile()
    db.DB_PATH = _DB_PATH  # db.connect() 读这个模块级变量
    db.MOBILE_CARDS_DIR = str(_WEB_DIR / "cards")
    kb.configure(_WEB_DIR / "kb.json")


# ---------------- 综应：时政期次 / 真题库 ----------------

def _shizheng_period(now=None):
    import datetime
    dt = now or datetime.datetime.now()
    half = "上半月" if dt.day <= 15 else "下半月"
    return f"{dt.year}年{dt.month}月{half}", f"{dt.year}年{dt.month}月"


def _shizheng_recent_periods(n=12):
    """最近 n 个半月期次（含当期），倒序。"""
    import datetime
    dt = datetime.datetime.now()
    periods = []
    half = "上半月" if dt.day <= 15 else "下半月"
    periods.append(f"{dt.year}年{dt.month}月{half}")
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


def _shizheng_overview() -> dict:
    period, _ = _shizheng_period()
    recent = _shizheng_recent_periods(12)
    existing = {it["period"] for it in db.list_shizheng()}
    return {
        "items": db.list_shizheng(),
        "current": period,
        "current_exists": db.get_shizheng(period) is not None,
        "recent_periods": recent,
        "missing_periods": [p for p in recent if p not in existing],
    }


def _load_essay_questions() -> list:
    p = _WEB_DIR / "m" / "essay_questions.json"
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return []


# ---------------- 词语填空：免 Key 预置题降级 ----------------

_WORDFILL_SEED: list | None = None


def _load_wordfill_seed() -> list:
    """读取随包预置词填题（m/wordfill_seed.json），带缓存；加载时做结构校验并规范化空格占位。"""
    global _WORDFILL_SEED
    if _WORDFILL_SEED is None:
        items = []
        try:
            data = json.loads(
                (_WEB_DIR / "m" / "wordfill_seed.json").read_text(encoding="utf-8"))
            for raw in data.get("items", []):
                it = dict(raw)
                # _structural_check 返回空串为通过，同时会把占位统一为【　】
                if not wordfill._structural_check(it):
                    items.append(it)
        except Exception:
            items = []
        _WORDFILL_SEED = items
    return _WORDFILL_SEED


def _wordfill_qid_by_passage(passage: str) -> int:
    """按文段查个人库已有词填题 id（预置题去重落库用）。"""
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT id FROM wordfill_questions WHERE passage=? LIMIT 1",
            (passage,)).fetchone()
        return row["id"] if row else 0
    finally:
        conn.close()


def _wordfill_recent_qids(limit: int = 100) -> set:
    """本机最近作答过的词填题 qid 集合（避免短期重复抽题）。"""
    conn = db.connect()
    try:
        return {r["qid"] for r in conn.execute(
            "SELECT qid FROM wordfill_answers ORDER BY id DESC LIMIT ?",
            (limit,)).fetchall()}
    finally:
        conn.close()


def _wordfill_seed_pick(category: str, difficulty: str, n: int) -> list[dict]:
    """免 Key 模式抽题：按类型/难度过滤预置题，避开最近做过的，落库取稳定 id 后返回。"""
    import random
    pool = _load_wordfill_seed()
    if not pool:
        return []
    recent = _wordfill_recent_qids(100)

    def match(it, cat, diff):
        return ((not cat or it.get("category") == cat)
                and (not diff or it.get("difficulty") == diff))

    cands = [it for it in pool if match(it, category, difficulty)]
    if len(cands) < n:
        cands = [it for it in pool if match(it, category, "")]  # 放宽难度
    if len(cands) < n:
        cands = list(pool)                                      # 再放宽类型
    random.shuffle(cands)

    fresh, done = [], []
    for it in cands:
        qid = _wordfill_qid_by_passage(it["passage"])
        if not qid:
            q = dict(it)
            q["verified"] = False  # 预置题未走 AI 盲选复核
            qid = db.save_wordfill(q)
        q = dict(it)
        q["id"] = qid
        (done if qid in recent else fresh).append(q)
        if len(fresh) >= n:
            break
    out = fresh[:n]
    if len(out) < n:  # 新题不够时用最近做过的补齐，保证题量
        out += done[:n - len(out)]
    return out


def _rubric_points(rubric: str) -> list[str]:
    """从评分细则文本抽出编号给分规则行，作为对照自评的勾选维度。"""
    import re
    pts = []
    for line in (rubric or "").splitlines():
        line = line.strip()
        if re.match(r"^\d+[\.、]", line):
            pts.append(re.sub(r"^\d+[\.、]\s*", "", line))
    return pts[:10]


# ---------------- HTTP 处理 ----------------


def _notes_slice(notes: dict, group: str) -> dict:
    """按模块裁剪速查数据（E-3），与桌面端 app/main.py 同名同义。"""
    if not group:
        return notes
    hit = [g for g in notes.get("groups", []) if g.get("key") == group]
    if not hit:
        return notes
    out = {k: v for k, v in notes.items() if k != "groups"}
    out["groups"] = hit
    return out


class _Handler(BaseHTTPRequestHandler):
    server_version = "GOSHORE/1.0"

    def log_message(self, *a):
        pass  # 静默，避免刷屏

    # ---- 响应工具 ----

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _err(self, code, msg=""):
        self._json({"detail": msg or ("error %d" % code)}, code)

    def _html(self, markup: str, code=200):
        """直接返回 HTML 字符串（可打印导出页用，与桌面端同构）。"""
        body = (markup or "").encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        raw = self.rfile.read(n)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    # ---- GET ----

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path, qs = parsed.path, urllib.parse.parse_qs(parsed.query)
        q = lambda k, d="": qs.get(k, [d])[0]
        db.set_user(accounts.get_session())

        try:
            if path == "/api/auth/me":
                self._json(accounts.me())
            elif path == "/api/auth/profiles":
                self._json({"items": accounts.profiles()})
            elif path == "/api/stats":
                _st = _mobile_load_settings()
                # G2 每日目标：与桌面端同构，stats 顺带返回今日进度环数据
                out = db.stats_overview(
                    int(_st.get("daily_goal_questions") or 0),
                    int(_st.get("daily_goal_minutes") or 0))
                # N3 考试倒计时：与桌面端同构，一次请求带回考试日期与剩余天数
                exam_date = _st.get("exam_date", "") or ""
                out["exam_date"] = exam_date
                out["days_left"] = db.exam_days_left(exam_date)
                self._json(out)
            elif path == "/api/facets":
                self._json(db.facets())
            elif path == "/api/time-analysis":
                # G1 单题用时分析：与桌面端同构
                self._json(db.time_analysis())
            elif path == "/api/exams":
                try:
                    _lim = int(q("limit", "600") or 600)
                    _off = int(q("offset", "0") or 0)
                except ValueError:
                    _lim, _off = 600, 0
                res = db.list_exams_filtered(
                    limit=max(1, min(2000, _lim)), target=q("target"),
                    year=q("year"), paper=q("paper"), subject=q("subject"),
                    status=q("status"), q=q("q"), offset=max(0, _off))
                res["filters"] = {"target": q("target"), "year": q("year"),
                                  "paper": q("paper"), "subject": q("subject"),
                                  "status": q("status"), "q": q("q")}
                self._json(res)
            elif path == "/api/exam-targets":
                _st = _mobile_load_settings()
                self._json({"catalog": exam_targets.catalog(),
                            "current": _st.get("exam_targets")
                            or exam_targets.default_targets()})
            elif path == "/api/exam-reservations":
                self._json(db.list_reservations(
                    q("include_released", "0") in ("1", "true", "True")))
            elif path.startswith("/api/exam-session/"):
                sid = urllib.parse.unquote(path.rsplit("/", 1)[1])
                sess = db.get_exam_session(sid)
                if sess:
                    self._json(sess)
                else:
                    self._err(404)
            elif path == "/api/kaodian-list":
                self._json({"items": db.kaodian_list()})
            elif path == "/api/kaodian-tree":
                self._json({"items": db.kaodian_tree(q("module", "判断推理"))})
            elif path == "/api/mastery":
                try:
                    _lim = int(q("limit", "0") or 0)
                except ValueError:
                    _lim = 0
                try:
                    _off = int(q("offset", "0") or 0)
                except ValueError:
                    _off = 0
                self._json(db.kaodian_mastery_page(
                    q("module"),
                    only_practiced=q("only_practiced") in ("1", "true", "True"),
                    limit=_lim, offset=_off))
            elif path == "/api/ability/radar":
                self._json({"items": db.ability_radar()})
            elif path == "/api/interview/scenarios":
                self._json({
                    "items": interview_session.scenario_list(),
                    "rounds_planned": interview_session.ROUNDS_PLANNED,
                    "weights": interview_session.SCORE_WEIGHTS,
                    "version": interview_session.SCENARIO_VERSION})
            elif path == "/api/interview/sessions":
                self._json(db.list_interview_sessions())
            elif path.startswith("/api/interview/session/"):
                rest = path[len("/api/interview/session/"):].strip("/")
                if rest.endswith("/hints"):
                    sid = rest[:-len("/hints")].strip("/")
                    try:
                        self._json(interview_flow.hints(sid))
                    except interview_flow.FlowError as e:
                        self._err(e.status, str(e))
                elif not rest or "/" in rest:
                    self._err(404)
                else:
                    try:
                        self._json(interview_flow.get(rest))
                    except interview_flow.FlowError as e:
                        self._err(e.status, str(e))
            elif path == "/api/topics/sample-check":
                self._json(topics_service.sample_check())
            elif path == "/api/exam-year-options":
                _t = q("target") or "guokao"
                self._json({
                    "target": _t, "paper": q("paper"),
                    "items": exam_targets.year_options(_t, q("paper")),
                    "registry": dict(exam_targets.YEAR_STATUS_LABELS),
                    "region_note": exam_targets.REGION_NOTE})
            elif path == "/api/exam-year-preview":
                self._json(exam_targets.paper_preview(
                    q("target") or "guokao", q("paper"), q("year")))
            elif path == "/api/exam-config/versions":
                self._json({"items": db.list_exam_config_versions()})
            elif path == "/api/exam-year-diff":
                self._json(exam_targets.year_diff(
                    q("target") or "guokao", q("old"), q("new")))
            elif path == "/api/content-corrections":
                self._json(db.list_content_corrections(
                    limit=int(q("limit") or 50),
                    pending_only=q("pending") in ("1", "true", "True")))
            elif path == "/api/interview/questions":
                self._json({
                    "items": db.list_interview_questions(q("category")),
                    "counts": db.interview_category_counts(),
                    "categories": interview.CATEGORIES,
                    "hints": interview.CATEGORY_HINT,
                    "think_seconds": interview.THINK_SECONDS,
                    "answer_seconds": interview.ANSWER_SECONDS})
            elif path == "/api/interview/stats":
                self._json(db.interview_stats())
            elif path == "/api/interview/logs":
                self._json({"items": db.list_interview_logs()})
            elif path.startswith("/api/interview/log/"):
                try:
                    lid = int(path.rsplit("/", 1)[1])
                except ValueError:
                    self._err(404)
                else:
                    it = db.get_interview_log(lid)
                    if not it:
                        self._err(404)
                    else:
                        self._json(it)
            elif path.startswith("/api/interview/question/"):
                try:
                    qid = int(path.rsplit("/", 1)[1])
                except ValueError:
                    self._err(404)
                else:
                    it = db.get_interview_question(qid)
                    if not it:
                        self._err(404)
                    else:
                        self._json(it)
            elif path == "/api/study-plan":
                today = _today_str()
                payload = plan_service.study_plan_payload(
                    _mobile_load_settings(), today)
                self._json({"exam_date": payload.get("exam_date", ""), **payload})
            elif path == "/api/study-plan/retest":
                if q("task_id") or q("capability"):
                    self._json(plan_service.essay_retest(
                        task_id=q("task_id"), capability=q("capability")))
                else:
                    self._json(plan_service.retest_candidates(
                        origin_doc_id=int(q("origin_doc_id") or 0),
                        module=q("module"), kaodian=q("kaodian"),
                        target=q("target"), paper=q("paper"), year=q("year"),
                        difficulty=q("difficulty"), capability=q("capability"),
                        limit=int(q("limit") or 10)))
            elif path == "/api/study-time":
                # 与桌面端同构（桌面首页 / 周报都会读它）；此前漏注册，
                # 桌面页在移动服务上会 404 —— 顺带补齐。
                self._json(db.study_time_stats())
            elif path == "/api/zy/notes":
                self._json({"ok": True, "data": zy_notes.NOTES})
            elif path == "/api/xc/notes":
                # O2 行测速查手册：与桌面端共用同一份静态数据；group 可选（E-3）
                self._json({"ok": True, "data": _notes_slice(xingce_notes.NOTES, q("group"))})
            elif path == "/api/sl/notes":
                # 申论速查手册：与桌面端共用同一份静态数据；group 可选
                self._json({"ok": True, "data": _notes_slice(shenlun_notes.NOTES, q("group"))})
            elif path == "/api/notes/weak":
                # 速查回流（L-3）：错题与申论扣分点映射到考点
                self._json({"ok": True, "data": note_weak.build()})
            elif path == "/api/kb/modules":
                # 知识点综合：PDF 批量整理成果，与桌面端 /api/kb/* 同构
                self._json({"ok": True, "items": kb.modules()})
            elif path == "/api/kb/list":
                page = int(q("page") or 1)
                items, total = kb.query(q=q("q"), module=q("module"), page=page,
                                        size=int(q("size") or 20))
                self._json({"ok": True, "items": items, "total": total, "page": page})
            elif path.startswith("/api/kb/item/"):
                it = kb.get(path[len("/api/kb/item/"):])
                if not it:
                    self._err(404)
                else:
                    self._json({"ok": True, "data": it})
            elif path == "/api/wrong-book":
                self._json({"items": db.list_wrong_book()})
            elif path == "/api/marks":
                self._json({"items": db.list_marks()})
            elif path == "/api/my-documents":
                self._json({"items": db.list_my_documents()})
            elif path == "/api/reviews":
                self._json({"items": db.due_reviews()})
            elif path == "/api/review/dashboard":
                self._json(db.review_dashboard())
            elif path == "/api/wrong-reasons":
                self._json(db.wrong_reason_map())
            elif path == "/api/wrong-reason/ai-map":
                self._json({"items": db.wrong_reason_ai_map()})
            elif path == "/api/wrong-reason/distribution":
                self._json({"items": db.wrong_reason_distribution()})
            elif path == "/api/cards":
                self._json({"items": db.list_cards(
                    q("card_type"), q("category"), q("module"))})
            elif path == "/api/cards/facets":
                self._json(db.card_facets())
            elif path == "/api/cards/progress":
                self._json(db.cards_progress())
            elif path == "/api/cards/weak":
                self._json({"items": db.weak_cards()})
            elif path == "/api/due-cards":
                self._json({"items": db.due_cards()})
            elif path == "/api/settings":
                s = _mobile_load_settings()
                key = s.get("deepseek_api_key") or ""
                s["deepseek_api_key"] = ("***" + key[-4:]) if key else ""
                # O1：WebDAV 密码 / 同步口令绝不回给前端，只暴露「是否已配置」
                s["sync_has_password"] = bool(s.pop("sync_password", ""))
                s["sync_has_passphrase"] = bool(s.pop("sync_passphrase", ""))
                self._json(s)
            elif path == "/api/sync/config":
                self._json({"ok": True, "config": sync_webdav.public_config(
                    _mobile_load_settings())})
            elif path == "/api/sync/remote":
                self._json(_mobile_sync_remote())
            elif path == "/api/argument/overview":
                ov = argument.list_materials()
                ov["taxonomy"] = argument._TAXONOMY
                ov["quiz_stats"] = argument.quiz_stats()
                ov["quiz_type_stats"] = argument.quiz_type_stats()
                self._json(ov)
            elif path.startswith("/api/argument/material/"):
                m = argument.get_material(path.rsplit("/", 1)[-1])
                if m:
                    self._json(m)
                else:
                    self._json({"error": "not found"}, 404)
            elif path.startswith("/api/doc/") and not path.endswith("/note"):
                # 注意：必须排除 /api/doc/{id}/note（G3 笔记有独立分支，见下方），
                # 否则这里会把 "note" 当 doc_id 解析失败而 404，导致笔记读不出来。
                try:
                    doc_id = int(path.rsplit("/", 1)[1])
                except ValueError:
                    self._err(404)
                else:
                    doc = db.get_doc(doc_id)
                    if not doc:
                        self._err(404)
                    else:
                        self._json(doc)
            elif path == "/api/doubts":
                items, total, counts = db.list_doubts(
                    q("status"), int(q("page") or "1"))
                idmap = db.doc_ids_by_qids([it["qid"] for it in items])
                for it in items:
                    it["doc_id"] = idmap.get(str(it["qid"]))
                self._json({"items": items, "total": total, "counts": counts})
            elif path == "/api/history":
                self._json(db.answer_history(
                    min(500, int(q("limit") or "100")),
                    int(q("offset") or "0")))
            elif path == "/api/report/weekly":
                self._json(plan_service.weekly_report_payload(
                    q("target") or "all"))
            elif path == "/api/speed/type-stats":
                self._json({"items": db.speed_type_stats()})
            elif path == "/api/speed/history":
                self._json({"items": db.speed_history()})
            elif path == "/api/wordfill/stats":
                self._json(db.wordfill_stats())
            elif path == "/api/knowledge/essay":
                self._json(knowledge.ESSAY_KNOWLEDGE)
            elif path == "/api/essay/rubrics":
                self._json({"items": [
                    {"key": k, "name": v["name"], "hint": v["hint"],
                     "default_score": v["default_score"],
                     "points": _rubric_points(v["rubric"])}
                    for k, v in essay_rubric.RUBRICS.items()]})
            elif path == "/api/essay/history":
                items = db.list_essay_grades()
                for it in items:
                    it["summary"] = (it.get("result") or "").split("\n", 1)[0][:60]
                    it.pop("result", None)
                    it.pop("answer", None)
                self._json({"items": items})
            elif path == "/api/essay/trend":
                cat = (q.get("category", [""])[0] or "")
                try:
                    lim = int(q.get("limit", ["30"])[0])
                except (TypeError, ValueError):
                    lim = 30
                self._json({"items": db.essay_score_trend(cat, lim)})
            elif path.startswith("/api/essay/history/"):
                try:
                    gid = int(path.rsplit("/", 1)[1])
                except ValueError:
                    self._err(404)
                else:
                    it = db.get_essay_grade(gid)
                    if not it:
                        self._err(404)
                    else:
                        self._json(it)
            elif path == "/api/essay/weak":
                # L3：申论薄弱采分点复习队列（与桌面 /api/essay/weak 同构）
                try:
                    lim = int(q("limit", "100") or 100)
                except ValueError:
                    lim = 100
                self._json({
                    "items": db.list_essay_weak_points(
                        q("category"), q("due_only") in ("1", "true", "True"), lim),
                    "summary": db.essay_weak_summary(),
                })
            elif path.startswith("/api/essay/weak/"):
                try:
                    wid = int(path.rsplit("/", 1)[1])
                except ValueError:
                    self._err(404)
                else:
                    it = db.get_essay_weak_detail(wid)
                    if not it:
                        self._err(404, "失分点不存在")
                    else:
                        self._json(it)
            elif path == "/api/topics":
                self._json(topics_service.topic_list(_mobile_load_settings()))
            elif path == "/api/topics/history":
                try:
                    lim = int(q("limit", "50") or 50)
                except ValueError:
                    lim = 50
                self._json(topics_service.topic_history(
                    q("task_id"), q("topic_id"), lim))
            elif path.startswith("/api/topics/grades/"):
                try:
                    gid = int(path.rsplit("/", 1)[1])
                except ValueError:
                    self._err(404)
                else:
                    out = topics_service.grade_detail(gid)
                    if not out:
                        self._err(404, "批改记录不存在")
                    else:
                        self._json(out)
            elif path.startswith("/api/topics/drafts/"):
                tid = urllib.parse.unquote(path.rsplit("/", 1)[1])
                self._json(topics_service.get_draft(tid))
            elif path.startswith("/api/topics/"):
                tid = urllib.parse.unquote(path.rsplit("/", 1)[1])
                out = topics_service.topic_detail(tid, _mobile_load_settings())
                if not out:
                    self._err(404, "专题不存在")
                else:
                    self._json(out)
            elif path == "/api/essay/questions":
                self._json({"items": [
                    {"id": q["id"], "exam": q.get("exam", ""),
                     "category": q.get("category", ""), "title": q.get("title", ""),
                     "total_score": q.get("total_score", 0),
                     "has_reference": bool(q.get("reference"))}
                    for q in _load_essay_questions()]})
            elif path.startswith("/api/essay/question/"):
                qid = urllib.parse.unquote(path.rsplit("/", 1)[1])
                q = next((x for x in _load_essay_questions() if x["id"] == qid), None)
                if q is None:
                    self._err(404)
                else:
                    self._json(q)
            elif path == "/api/shizheng":
                self._json(_shizheng_overview())
            # 分享/PK 的读取接口必须是 GET：两端前端 `api()` 助手都是
            # 「不传 body 即 GET」，所以 api("/api/share/list")、api(`/api/pk/<code>`)
            # 发出去的都是 GET。此前这两条只注册在 do_POST 分支里，导致移动端
            # 「我分享过的」与 PK 榜单**永远为空**（前端 catch 把 404 吞了，静默失败）。
            elif path == "/api/share/list":
                self._json({"items": db.list_shared_sets()})
            elif path.startswith("/api/pk/"):
                _pkcode = urllib.parse.unquote(path[len("/api/pk/"):])
                self._json({"records": db.list_pk_records(_pkcode, limit=50),
                            "best": db.pk_best(_pkcode)})
            # N1 断点续做：草稿清单与完整草稿（与桌面端 /api/paper-drafts 同构）
            elif path == "/api/paper-drafts":
                self._json({"items": db.list_unfinished_drafts()})
            elif path.startswith("/api/paper-draft/"):
                _dscope = urllib.parse.unquote(path[len("/api/paper-draft/"):])
                self._json({"draft": db.load_paper_draft(_dscope)})
            # G3 题目自由笔记：读单题笔记 / 全部笔记（与桌面端同构）
            elif path.startswith("/api/doc/") and path.endswith("/note"):
                _nid = path[len("/api/doc/"):-len("/note")].strip("/")
                try:
                    _ndoc = int(urllib.parse.unquote(_nid))
                except ValueError:
                    _ndoc = 0
                self._json(db.get_note(_ndoc))
            elif path == "/api/notes":
                self._json({"items": db.list_notes(),
                            "counts": db.note_counts()})
            # G7 数据清空与重置：范围清单（与桌面端同构）
            elif path == "/api/data/reset":
                self._json({
                    "scopes": [
                        {"key": k, "tables": list(db.RESET_SCOPES[k])}
                        for k in db.RESET_ALLOWED_SCOPES
                    ],
                    "forbidden": sorted(db.RESET_FORBIDDEN),
                })
            # G5 错题/多题导出：可打印页面（与桌面端 /api/export/print 同构，
            # 拼装逻辑共用 app/print_export.py；APP 内取到 HTML 后走系统分享/打印）
            elif path == "/api/export/print":
                _ids = []
                for _x in (q("doc_ids") or "").split(","):
                    _x = _x.strip()
                    if _x.isdigit():
                        _ids.append(int(_x))
                _ids = _ids[:200]
                _brief = db.get_docs_brief(_ids)
                _items = []
                for _i in _ids:
                    _d = _brief.get(_i)
                    if not _d:
                        continue
                    _data = _d.get("data") or {}
                    _opts = _data.get("options") or []
                    _ans = next((o.get("label", "") for o in _opts
                                 if o.get("correct")), "")
                    _items.append({
                        "title": _d.get("title", ""), "module": _d.get("module", ""),
                        "exam": _d.get("exam", ""), "stem": _data.get("stem", ""),
                        # 资料分析等题的给定材料（与桌面导出同口径，缺了材料整题没法做）
                        "material": _data.get("material") or "",
                        "options": _opts, "answer": _ans,
                        "analysis": _data.get("official") or _data.get("reasoning") or "",
                    })
                self._html(print_export.render_html(
                    _items, with_answer=q("with_answer", "1") != "0",
                    heading=q("heading") or "题库导出",
                    title_suffix=("指定 %d 题" % len(_items)) if _ids else ""))
            elif path == "/api/update/current":
                self._json({"ok": True, **_shared_db_meta()})
            elif path == "/api/update/check":
                self._json(_mobile_update_check())
            elif path == "/api/backup/download":
                self._serve_backup(q("name"))
            elif path == "/api/backup/status":
                self._json(_mobile_backup_status())
            elif path == "/img":
                self._serve_img(q("path"))
            else:
                self._serve_static(path)
        except BrokenPipeError:
            pass
        except Exception as e:
            try:
                self._err(500, str(e))
            except Exception:
                pass

    # ---- DELETE ----

    def do_DELETE(self):
        path = urllib.parse.urlparse(self.path).path
        db.set_user(accounts.get_session())
        try:
            if path.startswith("/api/my-documents/"):
                try:
                    doc_id = int(path.rsplit("/", 1)[1])
                except ValueError:
                    self._err(404, "题目不存在")
                else:
                    if db.delete_my_document(doc_id):
                        self._json({"ok": True})
                    else:
                        self._err(404, "题目不存在")
            else:
                self._err(404, "not found")
        except BrokenPipeError:
            pass
        except Exception as e:
            try:
                self._err(500, str(e))
            except Exception:
                pass

    # ---- POST ----

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        b = self._read_json()
        db.set_user(accounts.get_session())
        try:
            if path == "/api/auth/register":
                self._json(accounts.register(
                    b.get("username", ""), b.get("password", ""),
                    bool(b.get("migrateGuest"))))
            elif path == "/api/auth/login":
                self._json(accounts.login(b.get("username", ""), b.get("password", "")))
            elif path == "/api/auth/logout":
                self._json(accounts.logout())
            elif path == "/api/paper":
                _pn = max(1, min(30, int(b.get("n", 10))))
                _t, _p, _y = (b.get("target", ""), b.get("paper", ""),
                              b.get("year", ""))
                ids = db.random_paper(
                    b.get("module", ""), b.get("kaodian", ""), _pn,
                    target=_t, paper=_p, year=_y)
                # 与桌面 /api/paper 同构：题库凑不满时 db 层已按
                # 「同考点大类 → 同模块 → 全库」补真题（不 AI 生成），
                # 这里回传严格题池，前端可提示「补足了多少道」。
                self._json({"ids": ids, "requested": _pn, "returned": len(ids),
                            "strict_pool": db.count_paper_pool(
                                b.get("module", ""), b.get("kaodian", ""),
                                target=_t, paper=_p, year=_y),
                            **_empty_pool_extra(ids)})
            elif path == "/api/paper/adaptive":
                ids = db.adaptive_paper(
                    b.get("module", ""), max(1, min(30, int(b.get("n", 15)))),
                    b.get("kaodian", ""), target=b.get("target", ""),
                    paper=b.get("paper", ""), year=b.get("year", ""))
                self._json({"ids": ids, **_empty_pool_extra(ids)})
            elif path == "/api/paper/sequential":
                ids = db.sequential_paper(
                    b.get("module", ""), b.get("kaodian", ""),
                    max(1, min(50, int(b.get("n", 10)))),
                    target=b.get("target", ""), paper=b.get("paper", ""),
                    year=b.get("year", ""))
                self._json({"ids": ids, **_empty_pool_extra(ids)})
            elif path == "/api/exam-paper":
                exam = str(b.get("exam", ""))
                ids = db.exam_paper_ids(exam)
                n = len(ids)
                meta = db.exam_paper_meta(exam)
                if meta.get("target") in ("guokao", "neimenggu") and meta.get("subject") == "行测":
                    minutes = 120 if n else 0
                else:
                    minutes = max(10, round(n * 0.89)) if n else 0
                pv = db.reservation_preview(exam)
                self._json({"ids": ids, "minutes": minutes, "name": exam,
                            "origin": "paper", "source_label": "原卷 · 真题套卷",
                            "reserved_self": pv.get("reserved_self"),
                            "overlaps": pv.get("overlaps", []),
                            **meta})
            elif path == "/api/exam-template":
                if b.get("target"):
                    res = db.template_paper(target=str(b.get("target", "")),
                                            paper=str(b.get("paper", "")),
                                            year=str(b.get("year", "")))
                else:
                    res = db.template_paper(key=str(b.get("key", "guokao")))
                self._json(res)
            elif path == "/api/exam-reservations":
                act = str(b.get("action", "reserve") or "").strip().lower()
                if act == "release":
                    ver = b.get("version")
                    self._json(db.release_exam(str(b.get("exam", "")), ver))
                elif act == "reserve":
                    self._json(db.reserve_exam(str(b.get("exam", ""))))
                else:
                    self._json({"ok": False, "error": "未知操作"})
            elif path == "/api/exam-reservations/preview":
                self._json(db.reservation_preview(
                    str(b.get("exam", "")), module=str(b.get("module", "")),
                    kaodian=str(b.get("kaodian", "")),
                    target=str(b.get("target", "")),
                    paper=str(b.get("paper", "")),
                    year=str(b.get("year", ""))))
            elif path == "/api/exam-session/open":
                self._json(db.open_exam_session(
                    str(b.get("exam", "")), b.get("ids", []) or [],
                    title=str(b.get("title", "")),
                    reservation=b.get("reservation"),
                    legacy=bool(b.get("legacy"))))
            elif path == "/api/docs/batch":
                self._json({"items": db.get_docs_batch(b.get("ids", []))})
            elif path == "/api/answer":
                with _lock:
                    info = db.add_answer(int(b["doc_id"]), b.get("selected", ""),
                                         db._tri_bool(b.get("correct")),
                                         int(b.get("ms", 0)),
                                         bool(b.get("guessed")))
                self._json({"ok": True, "annihilated": bool(info.get("annihilated"))})
            elif path == "/api/answer/batch":
                # 考场模式：交卷时一次性落库本卷全部作答（延迟结算）
                # EXAM-P0-002：保留三态（None 不误判错），支持 session_id 幂等重试
                with _lock:
                    res = db.add_answers_batch(
                        b.get("items", []) or [], str(b.get("session_id", "")))
                self._json(res)
            elif path == "/api/focus/add":
                with _lock:
                    total = db.add_focus(int(b.get("seconds", 0)))
                self._json({"ok": True, "today_total": total})
            elif path == "/api/wrong-reason":
                with _lock:
                    db.set_wrong_reason(int(b["doc_id"]), b.get("reason", ""))
                self._json({"ok": True})
            elif path == "/api/wrong-book/dismiss":
                db.dismiss_wrong_book(int(b["doc_id"]))
                self._json({"ok": True})
            elif path == "/api/wrong-book/restore":
                db.restore_wrong_book(int(b["doc_id"]))
                self._json({"ok": True})
            elif path == "/api/wrong-reason/ai-suggest":
                self._json(_run_async(self._wrong_reason_ai(b)))
            elif path == "/api/annihilate/start":
                self._json(_run_async(variant.start_annihilation(int(b["doc_id"]))))
            elif path == "/api/annihilate/finish":
                with _lock:
                    variant.finish_annihilation(int(b["doc_id"]))
                self._json({"ok": True})
            elif path == "/api/argument/overview":
                ov = argument.list_materials()
                ov["taxonomy"] = argument._TAXONOMY
                ov["quiz_stats"] = argument.quiz_stats()
                ov["quiz_type_stats"] = argument.quiz_type_stats()
                self._json(ov)
            elif path.startswith("/api/argument/material/"):
                m = argument.get_material(path.rsplit("/", 1)[-1])
                if m:
                    self._json(m)
                else:
                    self._json({"error": "not found"}, 404)
            elif path == "/api/argument/submit":
                marks = b.get("marks", [])
                r = argument.submit(str(b.get("mid", "")), marks)
                if r.get("ok") and b.get("with_ai"):
                    r["ai_comments"] = _run_async(
                        argument.ai_comment(str(b.get("mid", "")), r["detail"]))
                self._json(r)
            elif path == "/api/argument/quiz/draw":
                # types 兼容字符串（单类型专练）与列表，归一化在 quiz_draw 内
                self._json(argument.quiz_draw(
                    max(1, min(20, int(b.get("n", 5)))),
                    types=b.get("types") or None))
            elif path == "/api/argument/quiz/check":
                self._json(argument.quiz_check(b.get("answers", [])))
            elif path == "/api/cards/import":
                with _lock:
                    r = db.import_cards()
                self._json(r)
            elif path == "/api/difficulty/tag":
                with _lock:
                    r = db.tag_difficulty_batch()
                self._json(r)
            elif path == "/api/card-review":
                with _lock:
                    db.card_review(str(b["card_id"]), int(b.get("level", 2)))
                self._json({"ok": True})
            elif path == "/api/formula/generate":
                types = (b.get("config") or {}).get("types") or []
                n = max(5, min(30, int(b.get("n", 5))))
                self._json({"items": formula_drill.generate(types, n)})
            elif path == "/api/formula/result":
                with _lock:
                    db.add_formula_round(b.get("config", {}), int(b["total"]),
                                         int(b["correct"]), int(b["avg_ms"]),
                                         b.get("details", []))
                self._json({"ok": True})
            elif path == "/api/speed/generate":
                self._json({"items": speedcalc.generate(
                    b.get("config", {}), int(b.get("n", 10)))})
            elif path == "/api/speed/result":
                with _lock:
                    db.add_speed_round(b.get("config", {}), int(b["total"]),
                                       int(b["correct"]), int(b["avg_ms"]),
                                       b.get("details", []))
                    rec = None
                    if b.get("best_key") and b.get("round_ms"):
                        rec = db.speed_best_check(
                            str(b["best_key"]), int(b["round_ms"]))
                self._json({"ok": True, "record": rec})
            elif path == "/api/wordfill/generate":
                self._json(_run_async(self._wordfill_generate(b)))
            elif path == "/api/wordfill/practice":
                self._json(_run_async(self._wordfill_practice(b)))
            elif path == "/api/wordfill/answer":
                with _lock:
                    db.add_wordfill_answer(
                        int(b["qid"]), b.get("selected", ""),
                        bool(b.get("correct")), int(b.get("ms", 0)))
                self._json({"ok": True})
            elif path == "/api/study-plan/generate":
                self._json(self._study_plan_generate(b))
            elif path == "/api/study-plan/preview":
                self._json(plan_service.preview_budget_change(
                    str(b.get("day") or ""), int(b.get("daily_minutes") or 0),
                    str(b.get("target") or "")))
            elif path == "/api/study-plan/toggle":
                today = _today_str()
                tid = str(b.get("task_id") or "")
                if tid:
                    ok = db.toggle_plan_task(tid, bool(b.get("done", True)))
                    self._json({"ok": ok, "summary": db.study_plan_summary(today)})
                else:
                    choices = db.plan_toggle_choices(
                        str(b.get("day") or ""), str(b.get("module") or ""))
                    if len(choices) > 1:
                        self._json({
                            "ok": False, "code": "ambiguous",
                            "error": "同日同名任务有多项，请选择具体任务",
                            "choices": [{"task_id": c["task_id"],
                                         "targets": c.get("targets") or [],
                                         "kind": c.get("kind"),
                                         "minutes": c.get("minutes"),
                                         "module": c.get("module")} for c in choices],
                            "summary": db.study_plan_summary(today)})
                    else:
                        ok = db.toggle_study_plan(
                            str(b.get("day") or ""), str(b.get("module") or ""),
                            bool(b.get("done", True)))
                        self._json({"ok": ok, "summary": db.study_plan_summary(today)})
            elif path == "/api/plan-events":
                with _lock:
                    res = db.record_plan_events(b.get("events") or [])
                self._json(res)
            elif path == "/api/exam-config/versions":
                restore = int(b.get("restore") or 0)
                if restore:
                    ver = db.get_exam_config_version(restore)
                    payload = (ver or {}).get("payload") or {}
                    if not ver or payload.get("exam_targets") is None:
                        self._err(404, "版本不存在或缺少目标配置")
                    else:
                        norm = exam_targets.normalize_targets(
                            payload.get("exam_targets"))
                        _mobile_save_settings({"exam_targets": norm})
                        self._json({"ok": True, "restored": restore,
                                    "exam_targets": norm})
                else:
                    st = _mobile_load_settings()
                    self._json({"ok": True, "version": db.exam_config_version_save(
                        {"exam_targets": st.get("exam_targets") or {}},
                        str(b.get("note") or ""))})
            elif path == "/api/interview/session":
                try:
                    self._json(interview_flow.start(
                        str(b.get("scenario") or ""), str(b.get("sid") or "")))
                except interview_flow.FlowError as e:
                    self._err(e.status, str(e))
            elif path.startswith("/api/interview/session/") and path.endswith(
                    ("/answer", "/score", "/retell", "/finish")):
                rest = path[len("/api/interview/session/"):]
                sid, _, action = rest.rpartition("/")
                try:
                    if action == "answer":
                        out = interview_flow.answer(
                            sid, int(b.get("round_no") or 0),
                            str(b.get("answer") or ""),
                            str(b.get("submit_key") or ""),
                            int(b.get("think_ms") or 0),
                            int(b.get("answer_ms") or 0))
                    elif action == "score":
                        out = interview_flow.score(
                            sid, int(b.get("round_no") or 0),
                            float(b.get("content") or 0),
                            float(b.get("logic") or 0),
                            float(b.get("express") or 0),
                            str(b.get("comment") or ""),
                            str(b.get("kind") or "answer"),
                            int(b.get("attempt") or 1))
                    elif action == "retell":
                        out = interview_flow.retell(
                            sid, int(b.get("round_no") or 0),
                            str(b.get("answer") or ""),
                            str(b.get("submit_key") or ""))
                    else:
                        out = interview_flow.finish(sid)
                    self._json(out)
                except interview_flow.FlowError as e:
                    self._err(e.status, str(e))
            elif path == "/api/content-corrections":
                if not str(b.get("old_conclusion") or "").strip() or \
                        not str(b.get("new_basis") or "").strip():
                    self._err(400, "旧结论与新依据均不能为空")
                else:
                    self._json({"ok": True, "item": db.add_content_correction(
                        str(b.get("old_conclusion") or ""),
                        str(b.get("new_basis") or ""),
                        b.get("affected") or [],
                        str(b.get("target_type") or ""),
                        str(b.get("target_id") or ""),
                        str(b.get("action_date") or ""),
                        str(b.get("note") or ""))})
            elif path.startswith("/api/content-corrections/") and \
                    path.endswith("/ack"):
                try:
                    cid = int(path[len("/api/content-corrections/"):-4])
                except ValueError:
                    self._err(404)
                else:
                    item = db.ack_content_correction(cid)
                    if not item:
                        self._err(404, "纠错记录不存在")
                    else:
                        self._json({"ok": True, "item": item})
            elif path == "/api/interview/grade":
                self._interview_grade(b)
            elif path == "/api/topics/drafts":
                with _lock:
                    res = topics_service.save_draft(b)
                self._json(res)
            elif path == "/api/topics/grade":
                with _lock:
                    res = topics_service.grade_topic(b)
                self._json(res)
            elif path == "/api/topics/verify-evidence":
                self._json(topics_service.verify_evidence(b))
            elif path == "/api/essay/grade":
                self._essay_grade(b)
            elif path == "/api/essay/self-grade":
                self._json(self._essay_self_grade(b))
            elif path == "/api/essay/weak/review":
                try:
                    wid = int(b.get("id") or 0)
                except (TypeError, ValueError):
                    wid = 0
                raw_passed = b.get("passed")
                passed = raw_passed is True or str(raw_passed).strip().lower() in (
                    "1", "true", "yes")
                if wid <= 0:
                    self._err(400, "缺少失分点 id")
                else:
                    item = db.review_essay_weak_point(
                        wid, passed, str(b.get("rewrite") or ""))
                    if not item:
                        self._err(404, "失分点不存在")
                    else:
                        self._json({"ok": True, "item": item,
                                    "summary": db.essay_weak_summary()})
            elif path == "/api/ai/ask":
                self._ai_ask(b)
            elif path == "/api/ai/guide":
                self._ai_guide(b)
            elif path == "/api/file/extract":
                try:
                    self._json(attach.extract(b.get("name", ""), b.get("data_url", "")))
                except ValueError as e:
                    self._err(400, str(e))
            elif path == "/api/ocr":
                try:
                    self._json(_run_async(ocr.recognize(
                        b.get("image", ""), _mobile_load_settings(),
                        b.get("mode", "general"))))
                except ValueError as e:
                    self._err(400, str(e))
            elif path == "/api/share/create":
                self._json(self._share_create(b))
            elif path == "/api/share/open":
                self._json(self._share_open(b))
            elif path == "/api/share/list":
                self._json({"items": db.list_shared_sets()})
            elif path == "/api/pk/submit":
                self._json(self._pk_submit(b))
            elif path.startswith("/api/pk/"):
                code = urllib.parse.unquote(path[len("/api/pk/"):])
                self._json({"records": db.list_pk_records(code, limit=50),
                            "best": db.pk_best(code)})
            elif path == "/api/shizheng/generate":
                self._json(_run_async(self._shizheng_generate(b)))
            elif path == "/api/shizheng/quiz":
                self._json(_run_async(self._shizheng_quiz(b)))
            elif path == "/api/search":
                rows, total = db.search_docs(
                    q=b.get("q", ""), kind=b.get("kind", ""),
                    module=b.get("module", ""), daclass=b.get("daclass", ""),
                    region=b.get("region", ""), year=b.get("year", ""),
                    page=int(b.get("page", 1)),
                    page_size=int(b.get("page_size", 20)))
                self._json({"items": rows, "total": total,
                            "page": int(b.get("page", 1))})
            elif path == "/api/doubts/sync":
                with _lock:
                    r = db.sync_doubts()
                self._json(r)
            elif path == "/api/doubt/status":
                status = b.get("status", "")
                if status not in ("pending", "confirmed", "dismissed"):
                    self._err(400, "非法状态")
                else:
                    with _lock:
                        db.set_doubt_status(b.get("qid", ""), status)
                    self._json({"ok": True})
            elif path.startswith("/api/doubt/recheck/"):
                qid = urllib.parse.unquote(path.rsplit("/", 1)[1])
                self._json(_run_async(self._doubt_recheck(qid)))
            elif path == "/api/import/json/preview":
                items, errors = importer.parse_json_bank(b.get("text", ""))
                out = importer.preview_import(items, b.get("defaults") or {})
                out["errors"] = errors
                self._json(out)
            elif path == "/api/import/web/preview":
                self._json(_run_async(self._import_web_preview(b)))
            elif path == "/api/import/commit":
                raw_items = b.get("items") or []
                if not raw_items:
                    self._json({"ok": False, "error": "没有可导入的题目"})
                elif len(raw_items) > 200:
                    self._json({"ok": False,
                                "error": "单次最多导入 200 题"})
                else:
                    items, errors = [], []
                    for i, raw in enumerate(raw_items, 1):
                        item, err = importer.normalize_item(raw, i)
                        if item:
                            items.append(item)
                        else:
                            errors.append(err)
                    if not items:
                        self._json({"ok": False,
                                    "error": "全部题目校验失败："
                                             + "；".join(errors[:3])})
                    else:
                        with _lock:
                            r = db.mobile_commit_items(
                                items, b.get("defaults") or {})
                        r["skipped"] = errors + [
                            ev.get("message", "")
                            for ev in r.get("skipped_items", [])]
                        self._json(r)
            elif path == "/api/settings":
                patch = {}
                for k in ("deepseek_base_url", "deepseek_model",
                          "deepseek_api_key", "exam_date"):
                    if k in b and isinstance(b[k], str):
                        v = b[k].strip()
                        if k == "deepseek_api_key" and v.startswith("***"):
                            continue
                        # N3：考试日期只接受空串（清除）或合法 YYYY-MM-DD
                        if k == "exam_date" and v and db.exam_days_left(v) is None:
                            continue
                        patch[k] = v
                # N2：提醒字段统一归一化（非法时间/开关一律丢弃，与桌面端同口径）
                patch.update(config.reminder_patch(b))
                # G2：每日目标同样归一化（0 合法=不设目标，脏值丢弃）
                patch.update(config.goal_patch(b))
                # AI 深度思考开关（与桌面同口径）
                patch.update(config.thinking_patch(b))
                # EXAM-P0 备考目标（与桌面同口径）
                patch.update(config.exam_targets_patch(b))
                _mobile_save_settings(patch)
                self._json({"ok": True})
            elif path == "/api/settings/test":
                self._json(_run_async(_settings_test()))
            # O1 多设备加密同步（与桌面 /api/sync/* 同构）
            elif path == "/api/sync/config":
                _mobile_save_settings(config.sync_patch(b))
                self._json({"ok": True, "config": sync_webdav.public_config(
                    _mobile_load_settings())})
            elif path == "/api/sync/test":
                self._json(_mobile_sync_test(b))
            elif path == "/api/sync/up":
                self._json(_mobile_sync_up())
            elif path == "/api/sync/down":
                self._json(_mobile_sync_down(bool(b.get("force"))))
            # N1 断点续做：草稿保存 / 清除（与桌面端同构）
            elif path == "/api/paper-draft/save":
                with _lock:
                    db.save_paper_draft(str(b.get("scope", "normal")),
                                        str(b.get("title", "")),
                                        b.get("ids") or [],
                                        b.get("state") or {})
                self._json({"ok": True})
            elif path == "/api/paper-draft/clear":
                with _lock:
                    db.clear_paper_draft(str(b.get("scope", "normal")))
                self._json({"ok": True})
            # G3 题目自由笔记：写单题笔记 / 清空全部（与桌面端同构）
            elif path.startswith("/api/doc/") and path.endswith("/note"):
                _nid = path[len("/api/doc/"):-len("/note")].strip("/")
                try:
                    _ndoc = int(urllib.parse.unquote(_nid))
                except ValueError:
                    _ndoc = 0
                with _lock:
                    self._json(db.set_note(_ndoc, b.get("content", "")))
            elif path == "/api/note/clear":
                with _lock:
                    db.clear_note(0)
                self._json({"ok": True})
            # G7 数据清空与重置：按白名单范围清空个人数据（与桌面端同构）
            elif path == "/api/data/reset":
                if not b.get("confirm"):
                    self._err(400, "缺少确认标记，已取消清理")
                    return
                with _lock:
                    r = db.reset_data(str(b.get("scope", "")))
                if not r.get("ok"):
                    self._err(400, r.get("error") or "清理失败")
                    return
                self._json(r)
            elif path == "/api/backup/export":
                self._json(_mobile_backup_export(
                    bool(b.get("include_key"))))
            elif path == "/api/backup/import":
                self._json(_mobile_backup_import(
                    str(b.get("data_b64", ""))))
            elif path == "/api/update/apply":
                self._json(_mobile_update_apply(
                    str(b.get("data_b64", ""))))
            else:
                self._err(404, "not found")
        except (KeyError, ValueError, TypeError, accounts.AuthError) as e:
            self._err(400, str(e))
        except Exception as e:
            self._err(500, str(e))

    # ---- 错因 AI 预归因（与桌面规则一致） ----

    async def _wrong_reason_ai(self, b):
        doc_id = int(b["doc_id"])
        doc = db.get_doc(doc_id)
        if not doc:
            return {"ok": False, "error": "题目不存在"}
        d = doc["data"]
        hist = db.get_user_history(doc_id)
        correct = next((o["label"] for o in d.get("options") or []
                        if o.get("correct")), "")
        opts = "\n".join(f"{o['label']}. {o['text']}"
                         for o in d.get("options") or [])
        prompt = ai.build_wrong_reason_prompt(
            str(d.get("stem", "")), opts, correct,
            str(hist.get("last_selected") or ""), hist.get("tries", 0),
            hist.get("wrongs", 0))
        try:
            raw = await ai.chat_once(
                [{"role": "user", "content": prompt}], temperature=0)
        except RuntimeError as e:
            return {"ok": False, "error": str(e)}
        data = ai.parse_wrong_reason_json(raw)
        if not data:
            # 兜底：AI 未按 JSON 返回时退化为关键词匹配
            reason = next((r for r in ai.WRONG_CATEGORIES if r in raw), "")
            if reason:
                db.set_wrong_ai(doc_id, reason)
            return {"ok": bool(reason), "reason": reason, "category": reason,
                    "specific": "", "kaodian": "", "advice": ""}
        db.set_wrong_ai(doc_id, data["category"], data["specific"],
                        data["kaodian"], data["advice"])
        return {"ok": True, "reason": data["category"], **data}

    # ---- 疑点 AI 独立复核（与桌面规则一致） ----

    async def _doubt_recheck(self, qid):
        conn = db.connect()
        db._ensure_doubt(conn)
        row = conn.execute(
            "SELECT * FROM doubts WHERE qid=?", (qid,)).fetchone()
        conn.close()
        if not row:
            return {"ok": False, "error": "疑点不存在"}
        target = dict(row)
        doc_id = db.doc_id_by_qid(qid)
        doc = db.get_doc(doc_id) if doc_id else None

        parts = [
            "你是行测命题质检员。下面是一道真题及其「疑点描述」，请你独立重算/重读，判断疑点是否成立，给出结论与理由，200 字以内。",
            f"【疑点描述】{target['descr']}",
        ]
        if doc:
            d = doc["data"]
            if d.get("stem"):
                parts.append(f"【题干】{d['stem'][:800]}")
            if d.get("options"):
                parts.append("【选项】" + "；".join(
                    f"{o['label']}.{o['text']}" for o in d["options"]))
            ans = next((o["label"] for o in d.get("options", [])
                        if o.get("correct")), "")
            if ans:
                parts.append(f"【给定答案】{ans}")
            if d.get("official"):
                import re as _re2
                off = _re2.sub(r"<[^>]+>", "", d["official"])[:600]
                parts.append(f"【官方解析】{off}")
        else:
            parts.append("（题库中未找到原题，仅根据疑点描述判断）")

        messages = [
            {"role": "system",
             "content": "你是行测命题质检员，独立复核题目疑点，只给结论与依据。"},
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

    # ---- 网页/文本真题 AI 抽取预览 ----

    async def _import_web_preview(self, b):
        try:
            if b.get("url"):
                text = await importer.fetch_url_text(b["url"])
                if len(text) < 50:
                    return {"items": [],
                            "error": "网页正文过短，可能被反爬；请改用粘贴文本模式"}
            else:
                text = (b.get("text") or "").strip()
        except Exception as e:
            return {"items": [], "error": f"抓取失败：{e}"}
        if not text:
            return {"items": [], "error": "内容为空"}
        items, err = await importer.ai_extract_questions(text)
        out = importer.preview_import(items, b.get("defaults") or {})
        out["error"] = err
        return out

    # ---- 词语填空：AI 生成（协程，与桌面规则一致） ----

    async def _wordfill_generate(self, b):
        # AI 扩充题量：仅配 Key 后可用
        if not _mobile_load_settings().get("deepseek_api_key"):
            return {"items": [], "total": db.wordfill_count(),
                    "need_key": True,
                    "error": "配置 DeepSeek Key 后可使用 AI 命题"}
        category = b.get("category", "")
        difficulty = b.get("difficulty", "mid")
        n = max(1, min(5, int(b.get("n", 1))))
        out = []
        for _ in range(n):
            q = await wordfill.generate_one(category, difficulty)
            if q:
                q["difficulty"] = difficulty
                q["id"] = db.save_wordfill(q)
                out.append(q)
        return {"items": out, "total": db.wordfill_count()}

    async def _wordfill_practice(self, b):
        category = b.get("category", "")
        difficulty = b.get("difficulty", "")
        n = max(1, min(20, int(b.get("n", 10))))
        # 免 Key 降级：未配置 Key 时从随包预置题抽题（判分字段与 AI 命题同构）
        if not _mobile_load_settings().get("deepseek_api_key"):
            return {"items": _wordfill_seed_pick(category, difficulty, n),
                    "generated": 0, "mode": "seed"}
        existing = db.random_wordfill(n, category, difficulty)
        if len(existing) >= n:
            return {"items": existing, "generated": 0}
        need = n - len(existing)
        for _ in range(min(need, 5)):
            q = await wordfill.generate_one(category, difficulty or "mid")
            if q:
                q["difficulty"] = difficulty or "mid"
                q["id"] = db.save_wordfill(q)
                existing.append(q)
        return {"items": existing, "generated": need}

    # ---- 综应 AI 批改（SSE 流式，HTTP/1.0 close 模式） ----

    def _sse_open(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

    def _sse_chunk(self, data: bytes):
        if data:
            self.wfile.write(data)
            self.wfile.flush()

    def _stream_sse(self, agen):
        self._sse_open()
        loop = asyncio.new_event_loop()
        try:
            while True:
                try:
                    kind, payload = loop.run_until_complete(agen.__anext__())
                except StopAsyncIteration:
                    break
                if isinstance(payload, dict):
                    obj = {"type": kind}
                    obj.update(payload)
                else:
                    obj = {"type": kind, "text": payload}
                frame = ("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n")
                self._sse_chunk(frame.encode("utf-8"))
        except BrokenPipeError:
            pass
        finally:
            loop.close()

    # ---- 自由提问 AI 答疑（不做题也能问，SSE 流式） ----

    def _ai_ask(self, b):
        # 与 Web 端共用同一套多模态校验：手机拍照后 content 是
        # [{type:text}, {type:image_url}...]，必须保留 list 并开启视觉模型。
        # 旧实现 str(content) 会把图片列表压成一段 Python 字典文本，模型收不到图。
        try:
            msgs, use_vision = ai.normalize_ask_messages(b.get("messages"))
        except ValueError as e:
            return self._err(400, str(e))
        messages = [{"role": "system", "content": ai.ASK_SYSTEM}] + msgs
        # 与桌面端一致的本机知识底稿：行测/申论方法论 + 时政 + 个人错题本 + 题库家底
        blocks = [x for x in (ai.ask_xingce_block(msgs), ai.ask_shenlun_block(msgs),
                              ai.ask_shizheng_block(msgs), ai.ask_wrong_block(msgs),
                              ai.ask_library_block(msgs)) if x]
        evidence = []
        # 题型思考框架：与桌面同口径，先定解题顺序再给证据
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
                evidence.append({"title": "黑白格本机像素转写与求解（点开核对）",
                                 "text": grid})
            else:
                feat = ai.ask_figfeat_block(msgs)
                if feat:
                    blocks.append(feat)
                    evidence.append({"title": "图形特征本机像素统计（点开核对）",
                                     "text": feat})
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
            for ev in evidence:
                yield "evidence", ev
            async for kind, payload in ai.stream_chat(messages, use_vision=use_vision):
                yield kind, payload

        self._stream_sse(gen())

    # ---- AI 多轮追问式讲题（功能 2.5 · 苏格拉底式） ----

    def _ai_guide(self, b):
        try:
            doc_id = int(b.get("doc_id") or 0)
        except (TypeError, ValueError):
            doc_id = 0
        doc = db.get_doc(doc_id) if doc_id else None
        if not doc:
            return self._err(404, "题目不存在")
        history = b.get("history") or []
        answer = (b.get("answer") or "").strip()
        round_no = sum(1 for m in history if m.get("role") == "assistant") + 1
        force = round_no >= ai.GUIDE_MAX_ROUNDS
        messages = ai.build_guide_messages(doc, history, answer, round_no, force)

        async def gen():
            buffer = []
            async for kind, payload in ai.stream_chat(messages):
                if kind == "delta":
                    buffer.append(payload)
                yield kind, payload
            parsed = ai.parse_guide_output("".join(buffer), round_no, force)
            yield "result", {"data": parsed}

        self._stream_sse(gen())

    # ---- 面试模块：AI 模拟考官（功能 2.3） ----

    def _interview_grade(self, b):
        question = (b.get("question") or "").strip()
        answer = (b.get("answer") or "").strip()
        if not question or not answer:
            return self._err(400, "题目与作答均不能为空")
        category = b.get("category") or "综合分析"
        try:
            qid = int(b.get("qid") or 0)
        except (TypeError, ValueError):
            qid = 0
        q = db.get_interview_question(qid) if qid else None
        messages = interview.build_grade_messages(
            category, question, answer, (q or {}).get("reference", ""))

        async def gen():
            yield "phase", "模拟考官正在点评…"
            buffer = []
            async for kind, payload in ai.stream_chat_with_temp(messages, 0.3):
                if kind == "delta":
                    buffer.append(payload)
                elif kind == "error":
                    yield "error", payload
                    return
            raw = "".join(buffer).strip()
            parsed = interview.parse_grade_json(raw)
            if parsed:
                md_text = interview.render_grade_markdown(parsed)
                with _lock:
                    gid = db.save_interview_log(
                        qid, category, answer, parsed["content"], parsed["logic"],
                        parsed["express"], md_text,
                        int(b.get("think_ms") or 0), int(b.get("answer_ms") or 0))
                    sid = str(b.get("sid") or "")
                    try:
                        rno = int(b.get("round_no", -1))
                    except (TypeError, ValueError):
                        rno = -1
                    if sid and rno >= 0:
                        try:
                            db.score_interview_round(
                                sid, rno, parsed["content"], parsed["logic"],
                                parsed["express"], parsed.get("summary", ""),
                                kind=str(b.get("kind") or "answer"),
                                attempt=int(b.get("attempt") or 1))
                        except Exception:
                            pass
                yield "result", {"data": parsed}
                yield "saved", str(gid)
            elif raw:
                with _lock:
                    gid = db.save_interview_log(
                        qid, category, answer, 0, 0, 0, raw,
                        int(b.get("think_ms") or 0), int(b.get("answer_ms") or 0))
                yield "fallback", raw
                yield "saved", str(gid)
            else:
                yield "error", "点评未返回内容，请重试"

        self._stream_sse(gen())

    # ---- 题单分享与好友 PK（功能 3.3） ----

    def _share_create(self, b):
        ids = []
        for x in (b.get("ids") or []):
            try:
                v = int(x)
            except (TypeError, ValueError):
                continue
            if v > 0:
                ids.append(v)
        code = share.encode_set(ids, b.get("title", ""), b.get("author", ""),
                                b.get("result"))
        if not code:
            return self._err(400, "题目列表为空，无法生成分享码")
        title = (b.get("title") or "").strip()[:40]
        author = (b.get("author") or "").strip()[:16]
        with _lock:
            db.save_shared_set(code, title, ids[:200], author,
                               (b.get("note") or "").strip()[:80])
        return {"ok": True, "code": code, "title": title,
                "count": len(ids), "author": author}

    def _share_open(self, b):
        code = (b.get("code") or "").strip()
        data = share.decode_set(code)
        if not data:
            return self._err(400, "分享码无效或已损坏")
        items = db.get_docs_batch(data["ids"])
        found = [d["id"] for d in items]
        try:
            with _lock:
                db.bump_shared_set_play(code)
        except Exception:
            pass
        return {"ok": True, "title": data["title"], "author": data.get("author", ""),
                "result": data.get("result"), "ids": found,
                "missing": len(data["ids"]) - len(found), "total": len(data["ids"])}

    def _pk_submit(self, b):
        code = (b.get("code") or "").strip()
        if not code:
            return self._err(400, "缺少题单分享码")
        with _lock:
            rid = db.save_pk_record(code, (b.get("who") or "").strip()[:16],
                                    int(b.get("total") or 0), int(b.get("ok") or 0),
                                    int(b.get("ms") or 0))
        return {"ok": True, "id": rid, "best": db.pk_best(code),
                "records": db.list_pk_records(code, limit=20)}

    # ---- 能力雷达 & 学习计划（功能 2.1） ----

    def _study_plan_generate(self, b):
        try:
            days = int(b.get("days", 14))
        except (TypeError, ValueError):
            days = 14
        try:
            daily_n = int(b.get("daily_n", 30))
        except (TypeError, ValueError):
            daily_n = 30

        def _pool():
            pool = {}
            for m in planner.MODULE_WEIGHT:
                rows = db.kaodian_mastery(m)
                pool[m] = [r["kaodian"] for r in rows
                           if r.get("level") in ("red", "amber")
                           and r.get("total", 0) >= 3][:8]
            return pool

        payload = dict(b)
        payload["days"] = days
        payload["daily_n"] = daily_n
        # 旧题量方式（不传 daily_minutes）：保持原单目标算法与日期回落
        if not payload.get("daily_minutes") and not payload.get("dual"):
            exam_date = (b.get("exam_date") or "").strip() or (
                _mobile_load_settings().get("exam_date", "") or "")
            if db.exam_days_left(exam_date) is None:
                exam_date = ""
            else:
                _mobile_save_settings({"exam_date": exam_date})
            items = planner.build_plan(
                db.ability_radar(), exam_date=exam_date,
                days=max(1, min(60, days)), daily_n=max(10, min(200, daily_n)),
                kaodian_pool=_pool())
            with _lock:
                n = db.save_study_plan(items)
            today = _today_str()
            return {"ok": True, "n": n, "items": db.list_study_plan(),
                    "summary": db.study_plan_summary(today), "today": today,
                    "exam_date": exam_date}
        st = _mobile_load_settings()
        patch = plan_service.settings_patch_from_payload(payload, st)
        exam_date = (str(b.get("exam_date") or "").strip()
                     or (st.get("exam_date", "") or ""))
        if db.exam_days_left(exam_date) is None:
            exam_date = ""
        if patch.get("exam_targets"):
            _mobile_save_settings(patch)
            st = _mobile_load_settings()
        elif exam_date:
            _mobile_save_settings({"exam_date": exam_date})
            if patch:
                _mobile_save_settings(patch)
                st = _mobile_load_settings()
        elif patch:
            _mobile_save_settings(patch)
            st = _mobile_load_settings()
        with _lock:
            res = plan_service.generate(payload, st, legacy_builder=_pool)
        if not res.get("legacy"):
            res["today"] = _today_str()
            res["exam_date"] = exam_date
        return res

    # ---- 综应免 Key 对照自评（与 AI 批改同一落库路径） ----

    def _essay_self_grade(self, b):
        category = b.get("category", "")
        rub = essay_rubric.RUBRICS.get(category)
        if not rub:
            return {"ok": False, "error": "未知题型"}
        question = (b.get("question") or "").strip()
        answer = (b.get("answer") or "").strip()
        if not question or not answer:
            return {"ok": False, "error": "题目与作答均不能为空"}
        try:
            total = int(b.get("total_score") or 0)
        except (TypeError, ValueError):
            total = 0
        total = total if 10 <= total <= 100 else rub["default_score"]
        try:
            score = float(b.get("score"))
        except (TypeError, ValueError):
            return {"ok": False, "error": "自评分数无效"}
        score = max(0.0, min(float(total), score))
        note = (b.get("note") or "").strip()[:500]
        # 勾选维度：{text, ok}，文本去掉竖线避免破坏 Markdown 表格
        checks = []
        for c in (b.get("checks") or [])[:30]:
            if isinstance(c, dict) and c.get("text"):
                checks.append((str(c["text"])[:80].replace("|", "｜"),
                               bool(c.get("ok"))))

        lines = [
            f"## 总分：{score:g} / {total}分",
            "（对照自评：未配置 DeepSeek Key，按评分细则自行勾选评分）",
            "",
            "## 得分明细",
            "| 评分点 | 状态 |",
            "|---|---|",
        ]
        lines += [f"| {t} | ✅ 达成 |" for t, ok in checks if ok]
        lines += [f"| {t} | ❌ 未达成 |" for t, ok in checks if not ok]
        if note:
            lines += ["", "## 自评小结", note]
        lines += ["", "## 评分细则（对照用）", rub["rubric"]]
        result = "\n".join(lines)
        with _lock:
            gid = db.save_essay_grade(
                category, question, answer, total, result, score=score,
                source="self_eval")
        return {"ok": True, "id": gid, "score": score,
                "total": total, "result": result}

    def _essay_grade(self, b):
        category = b.get("category", "")
        rub = essay_rubric.RUBRICS.get(category)
        if not rub:
            return self._err(400, "未知题型")
        question = b.get("question", "").strip()
        answer = b.get("answer", "").strip()
        material = b.get("material", "").strip()
        if not question or not answer:
            return self._err(400, "题目与作答均不能为空")
        try:
            total = int(b.get("total_score") or 0)
        except (TypeError, ValueError):
            total = 0
        total = total if 10 <= total <= 100 else rub["default_score"]
        reference = b.get("reference", "") or ""
        rubric_cached = False
        cache_key = ""
        if not reference and material:
            cache_key = essay_rubric.rubric_cache_key(
                category, total, question, material)
            cached = db.get_essay_rubric(cache_key)
            if cached:
                reference = cached
                rubric_cached = True

        async def gen():
            nonlocal reference, rubric_cached
            if not reference and material:
                yield "phase", "正在根据题目与材料拟定固定评分要点…"
                try:
                    raw_rubric = await ai.chat_once(
                        essay_rubric.build_rubric_messages(
                            category, total, question, material), 0.2)
                except RuntimeError:
                    raw_rubric = ""
                rubric_points = essay_rubric.parse_rubric_json(raw_rubric, total)
                if rubric_points:
                    reference = essay_rubric.render_rubric_reference(rubric_points)
                    rubric_cached = True
                    try:
                        with _lock:
                            db.save_essay_rubric(cache_key, reference)
                    except sqlite3.Error:
                        pass
            messages = essay_rubric.build_grade_messages(
                category, total, question, material, answer, reference)
            yield "phase", "正在拆解得分点并逐条评分…"
            buffer = []
            async for kind, payload in ai.stream_chat_with_temp(messages, 0.2):
                if kind == "delta":
                    buffer.append(payload)
                elif kind == "error":
                    yield "error", payload
                    return
            raw = "".join(buffer).strip()
            parsed = essay_rubric.parse_grade_json(raw)
            if parsed:
                parsed["score"] = max(
                    0.0, min(float(total), float(parsed.get("score") or 0)))
                essay_rubric.enrich_dims(parsed, category, total)
                md_text = essay_rubric.render_grade_markdown(parsed, total)
                src = ("user" if (b.get("reference") or "").strip()
                       else ("exam_bank" if rubric_cached else "ai_generated"))
                with _lock:
                    gid = db.save_essay_grade(
                        category, question, answer, total, md_text,
                        score=parsed["score"], level=parsed.get("level", ""),
                        points_json=json.dumps(parsed["points"], ensure_ascii=False),
                        dims_json=json.dumps(parsed["dims"], ensure_ascii=False),
                        rewrite_json=json.dumps(parsed["rewrite"], ensure_ascii=False),
                        source=src)
                    # 与桌面端同口径：失分点入复习队列；入队失败不影响本次批改返回
                    try:
                        db.record_essay_weak_points(
                            gid, category, parsed.get("points"))
                    except (sqlite3.Error, ValueError):
                        pass
                yield "result", {"data": parsed, "total": total,
                                 "rubric_cached": bool(rubric_cached)}
                yield "saved", str(gid)
            elif raw:
                src = ("user" if (b.get("reference") or "").strip()
                       else ("exam_bank" if rubric_cached else "ai_generated"))
                with _lock:
                    gid = db.save_essay_grade(
                        category, question, answer, total, raw, source=src)
                yield "fallback", raw
                yield "saved", str(gid)
            else:
                yield "error", "批改未返回内容，请重试"

        self._stream_sse(gen())

    # ---- 时政生成 / 自测（与桌面规则一致） ----

    async def _shizheng_generate(self, b):
        import re as _re
        period = b.get("period") or _shizheng_period()[0]
        existed = db.get_shizheng(period)
        if existed:
            return {"ok": True, "item": existed, "cached": True}
        m = _re.search(r"(\d{4})年(\d{1,2})月(上|下)半月", period)
        if not m:
            return {"ok": False, "error": "期次格式错误"}
        year, month, half = (m.group(1), m.group(2),
                              ("1-15日" if m.group(3) == "上" else "16-月末"))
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
        try:
            content = await ai.chat_once(
                [{"role": "user", "content": prompt}], temperature=0.3)
        except RuntimeError as e:
            return {"ok": False, "error": str(e)}
        if not content.strip():
            return {"ok": False, "error": "生成内容为空，请重试"}
        db.save_shizheng(period, f"{period}时政常识", content)
        return {"ok": True, "item": db.get_shizheng(period)}

    async def _shizheng_quiz(self, b):
        import json as _json
        import re as _re
        period = b.get("period") or _shizheng_period()[0]
        cached = db.get_shizheng_quiz(period)
        if cached:
            try:
                return {"ok": True, "cached": True, "items": _json.loads(cached)}
            except Exception:
                pass
        item = db.get_shizheng(period)
        if not item:
            return {"ok": False, "error": "该期时政尚未生成"}
        prompt = ai.build_shizheng_quiz_prompt(item["content"])
        try:
            out = await ai.chat_once(
                [{"role": "user", "content": prompt}], temperature=0.4)
        except RuntimeError as e:
            return {"ok": False, "error": str(e)}
        items = ai.parse_shizheng_quiz_json(out)
        if not items:
            return {"ok": False, "error": "生成格式异常或解析失败，请重试"}
        db.save_shizheng_quiz(period, _json.dumps(items, ensure_ascii=False))
        return {"ok": True, "cached": False, "items": items}

    # ---- 备份 zip 下载（浏览器环境回退用；文件名白名单校验） ----

    def _serve_backup(self, name: str):
        import re as _re
        if not _re.fullmatch(r"goshore_backup_[0-9_]+\.zip", name or ""):
            return self._err(400, "非法文件名")
        fp = _USERS_DIR / "exports" / name
        if not fp.is_file():
            return self._err(404)
        data = fp.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition",
                         f'attachment; filename="{name}"')
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    # ---- 图片：解压目录内按相对路径读取 ----

    def _serve_img(self, url_path: str):
        rel = urllib.parse.unquote(url_path).replace("\\", "/").lstrip("/")
        fp = (_IMG_DIR / rel).resolve()
        try:
            fp.relative_to(_IMG_DIR.resolve())
        except ValueError:
            return self._err(403)
        if not fp.is_file():
            return self._err(404)
        self._send_file(fp)

    # ---- 静态前端 ----

    def _serve_static(self, path: str):
        # 独立版：/ 与 /m/ 均指向手机版入口
        if path in ("/", "/m", "/m/"):
            return self._send_file(_WEB_DIR / "m" / "index.html")
        # 其余路径（/m/m.css、/m/m.js 等）按完整相对路径映射 web/
        rel = posixpath.normpath(path).lstrip("/")
        fp = (_WEB_DIR / rel).resolve()
        try:
            fp.relative_to(_WEB_DIR.resolve())
        except ValueError:
            return self._err(403)
        if not fp.is_file():
            return self._err(404)
        self._send_file(fp)

    def _send_file(self, fp: Path):
        ctype = mimetypes.guess_type(str(fp))[0] or "application/octet-stream"
        # Web App Manifest 需专用 MIME，否则浏览器拒绝安装（功能 3.1 PWA）
        if fp.suffix == ".webmanifest":
            ctype = "application/manifest+json"
        elif ctype.startswith("text/") or fp.suffix in (".js", ".json", ".svg"):
            ctype += "; charset=utf-8"
        data = fp.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


# ---------------- 启动入口（Java 调用） ----------------

_httpd: ThreadingHTTPServer | None = None


def _bank_db_ok(p: Path) -> bool:
    """题库可用性：能打开且 documents 有题。"""
    try:
        c = sqlite3.connect(f"file:{p.resolve().as_posix()}?mode=ro", uri=True)
        try:
            n = c.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        finally:
            c.close()
        return n > 0
    except Exception:
        return False


def _rollback_bank_if_corrupt() -> bool:
    """启动自检：题库损坏且存在 .bak 则自动回滚。返回是否发生回滚。"""
    if _DB_PATH.exists() and _bank_db_ok(_DB_PATH):
        return False
    bak = _DB_PATH.with_name(_DB_PATH.name + ".bak")
    if bak.exists() and _bank_db_ok(bak):
        _DB_PATH.unlink(missing_ok=True)
        bak.replace(_DB_PATH)
        return True
    return False


def start(db_path: str, img_dir: str, web_dir: str) -> int:
    """在后台线程启动服务，返回端口。"""
    global _httpd
    configure(db_path, img_dir, web_dir)
    rolled = _rollback_bank_if_corrupt()
    global _USERS_DIR
    _USERS_DIR = _DB_PATH.parent / "users"
    accounts.configure(_USERS_DIR)
    # 老版本单用户库 → 游客（幂等）
    accounts.migrate_legacy_if_needed(_DB_PATH)
    _httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    _httpd.daemon_threads = True
    t = threading.Thread(target=_httpd.serve_forever, daemon=True)
    t.start()
    # 自检与静态题库缓存预热放后台：start() 立即返回端口，WebView 不必等整表扫描；
    # 预热完成后首次进入练习/组卷页无需再等 facets 计算（完整题库冷算可达数秒）。
    threading.Thread(target=_warm_and_selfcheck, daemon=True).start()
    return _httpd.server_address[1]


def _warm_and_selfcheck() -> None:
    """后台预热静态题库缓存（facets/考点树/卷目目录/快速练习池）后执行启动自检。

    手机端页面不调用 `/api/kaodian-list`（仅桌面组卷页用），因此不预热它，
    避免启动后台白扫 6 万行抢占首屏 IO。
    """
    try:
        db.facets()
        db.kaodian_tree("判断推理")
        db.list_exams()
        db.adaptive_pool()
    except Exception as e:  # 预热失败不影响服务，首次请求会按需重算
        print(f"[WARN] 静态题库缓存预热失败：{e}")
    _startup_selfcheck()


def _startup_selfcheck() -> None:
    """启动时自检核心数据接口（逐项打印，含通过项，便于确认覆盖范围）。"""
    checks = [
        ("题库 facets", lambda: db.facets()),
        ("试卷列表 list_exams", lambda: db.list_exams()),
        # 建议7：新模块（面试 / 时政）表可访问性，与桌面端 app/main.py 同源。
        # 空表返回 [] 不算失败——只验证「表存在且可查询」。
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
            print(f"  [ OK ] {name}")
        except Exception as e:
            fail += 1
            print(f"[FAIL] {name}: {e}")
    print(f"启动自检: {ok}/{ok + fail} 通过" + ("" if fail == 0 else f"（{fail} 项失败）"))


def stop() -> None:
    global _httpd
    if _httpd:
        _httpd.shutdown()
        _httpd = None

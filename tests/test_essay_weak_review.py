"""P1 申论失分点复习：双端共用入队/去重/详情/自评排期与接口闭环。

运行：python -m pytest tests/test_essay_weak_review.py -q
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import ai, db
from app.main import app

ROOT = Path(__file__).resolve().parent.parent
SRV_DIR = ROOT / "android" / "app" / "src" / "main" / "python"

# 固定批改样本：命中 / 部分命中 / 缺失 各一条
FIXED_GRADE = {
    "score": 12.5,
    "level": "二类",
    "summary": "要点基本齐全，语言偏口语。",
    "points": [
        {"name": "成本上升", "status": "命中", "score": 2, "full": 2,
         "evidence": "数据服务企业成本上升", "comment": "准确"},
        {"name": "技术标准统一", "status": "部分命中", "score": 1, "full": 2,
         "evidence": "提到标准但未展开", "comment": "不完整"},
        {"name": "隐私保护", "status": "缺失", "score": 0, "full": 2,
         "evidence": "材料第三段", "comment": "漏点"},
    ],
    "dims": [
        {"name": "要点完整性", "score": 10, "comment": "基本覆盖"},
        {"name": "逻辑结构", "score": 1.5, "comment": "层次一般"},
        {"name": "语言规范", "score": 1, "comment": "口语化"},
    ],
    "problems": ["漏了隐私要点", "分条不清"],
    "suggestions": ["补上隐私要点", "用小帽子前置"],
    "rewrite": {"original": "云算力很便宜", "revised": "云计算显著降低了 IT 成本",
                "note": "书面化"},
}


def _fake_stream(monkeypatch):
    async def fake(messages, temperature=0.2):
        yield "delta", json.dumps(FIXED_GRADE, ensure_ascii=False)

    monkeypatch.setattr(ai, "stream_chat_with_temp", fake)


@pytest.fixture()
def desktop_client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "goshor.db")
    monkeypatch.setattr(db, "CONTENT_DB_PATH", tmp_path / "content.db")
    monkeypatch.setattr(db, "USER_DB_PATH", tmp_path / "user.db")
    monkeypatch.setattr(db, "IS_MOBILE", False)
    conn = db.connect()
    db.init_db(conn)
    # 放一道题，避免 lifespan 看到题库为空触发全量 reindex 扫描真实 vault
    conn.execute(
        """INSERT INTO documents(id,path,kind,title,module,kaodian,data,search_text)
           VALUES(1,'p1','真题','增长量计算','资料分析','资料分析 / 增长量','{}','增长量 计算')""")
    conn.commit()
    conn.close()
    with TestClient(app) as c:
        yield c


def _desktop_grade(client) -> int:
    r = client.post("/api/essay/grade", json={
        "category": "zy_wenxian", "question": "写摘要", "material": "材料",
        "answer": "我的作答", "total_score": 20})
    assert r.status_code == 200
    gid = None
    for line in r.text.splitlines():
        if not line.startswith("data:"):
            continue
        ev = json.loads(line[5:].strip())
        if ev.get("type") == "saved":
            gid = int(ev["text"])
    assert gid, r.text
    return gid


# ---------------- 数据层：入队去重、详情、自评排期 ----------------

def test_weak_enqueue_dedupes_same_grade_record(temp_db):
    points = FIXED_GRADE["points"]
    rows = db.record_essay_weak_points(10, "zy_wenxian", points)
    assert {r["point_name"] for r in rows} == {"技术标准统一", "隐私保护"}
    assert all(r["deduped"] is False for r in rows)
    # 同一批改记录重试（含同一批内重复要点）：不重复累计
    again = db.record_essay_weak_points(10, "zy_wenxian", points + [points[1]])
    assert {r["point_name"] for r in again} == {"技术标准统一", "隐私保护"}
    assert all(r["deduped"] is True for r in again)
    items = {it["point_name"]: it for it in db.list_essay_weak_points()}
    assert items["技术标准统一"]["miss_count"] == 1
    assert items["隐私保护"]["miss_count"] == 1
    assert items["隐私保护"]["last_status"] == "缺失"
    assert items["技术标准统一"]["last_status"] == "部分命中"
    # 新批改记录才累加并标记反复错
    third = db.record_essay_weak_points(11, "zy_wenxian", points)
    assert all(r["miss_count"] == 2 and r["repeat"] for r in third)


def test_legacy_weak_table_lazy_upgrade_backfills_dedupe(temp_db):
    """老库没有事件表/新列：首次访问补列并回填最近批改事件，重试不重复计数。"""
    conn = db.connect()
    conn.execute("DROP TABLE IF EXISTS essay_weak_events")
    conn.execute("DROP TABLE IF EXISTS essay_weak_points")
    conn.execute(
        """CREATE TABLE essay_weak_points (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            category TEXT NOT NULL,
            point_name TEXT NOT NULL,
            miss_count INTEGER DEFAULT 0,
            last_status TEXT DEFAULT '',
            last_grade_id INTEGER DEFAULT 0,
            source TEXT DEFAULT '',
            stage INTEGER DEFAULT 1,
            due_at REAL DEFAULT 0,
            updated_at REAL,
            UNIQUE(category, point_name))""")
    conn.execute(
        "INSERT INTO essay_weak_points(category,point_name,miss_count,last_status,"
        "last_grade_id,source,stage,due_at,updated_at)"
        " VALUES('zy_wenxian','隐私保护',1,'缺失',7,'essay_grade:7',1,1,1)")
    conn.commit()
    conn.close()
    items = db.list_essay_weak_points()
    assert items[0]["last_result"] == "" and items[0]["review_count"] == 0
    retried = db.record_essay_weak_points(
        7, "zy_wenxian", [{"name": "隐私保护", "status": "缺失"}])
    assert retried[0]["deduped"] is True and retried[0]["miss_count"] == 1


def test_weak_detail_and_review_schedule(temp_db):
    gid = db.save_essay_grade(
        "zy_wenxian", "写摘要", "我的作答", 20, "## 总分：12.5 / 20分",
        score=12.5, level="二类",
        points_json=json.dumps(FIXED_GRADE["points"], ensure_ascii=False))
    db.record_essay_weak_points(gid, "zy_wenxian", FIXED_GRADE["points"])
    items = {it["point_name"]: it for it in db.list_essay_weak_points()}
    wid = items["隐私保护"]["id"]

    detail = db.get_essay_weak_detail(wid)
    assert detail["grade_missing"] is False and detail["grade_hint"] == ""
    assert detail["grade"]["question"] == "写摘要"
    assert detail["grade"]["answer"] == "我的作答"
    assert [p["name"] for p in detail["grade"]["points"]] == [
        "成本上升", "技术标准统一", "隐私保护"]

    # 复习通过：升一档，排期推后，补写与结果持久化
    now = 1_800_000_000.0
    passed = db.review_essay_weak_point(wid, True, "补写隐私保护要点", now=now)
    assert passed["stage"] == 2 and passed["last_result"] == "passed"
    assert passed["last_rewrite"] == "补写隐私保护要点"
    assert passed["review_count"] == 1
    assert passed["due_at"] == pytest.approx(now + 2 * 86400)
    reopened = db.get_essay_weak_detail(wid)
    assert reopened["last_result"] == "passed"
    assert reopened["last_rewrite"] == "补写隐私保护要点"

    # 复习未通过：回到第 1 档，1 天后
    failed = db.review_essay_weak_point(wid, False, "还是没记住", now=now + 100)
    assert failed["stage"] == 1 and failed["last_result"] == "failed"
    assert failed["review_count"] == 2
    assert failed["due_at"] == pytest.approx(now + 100 + 86400)
    assert db.review_essay_weak_point(99999, True) is None

    # 关联批改记录被清理：详情返回可读提示
    conn = db.connect()
    conn.execute("DELETE FROM essay_grades WHERE id=?", (gid,))
    conn.commit()
    conn.close()
    missing = db.get_essay_weak_detail(wid)
    assert missing["grade"] is None and missing["grade_missing"] is True
    assert "不存在" in missing["grade_hint"]


# ---------------- 桌面端接口闭环 ----------------

def test_desktop_weak_review_flow(desktop_client, monkeypatch):
    _fake_stream(monkeypatch)
    client = desktop_client
    gid = _desktop_grade(client)

    weak = client.get("/api/essay/weak").json()
    assert weak["summary"] == {"total": 2, "due": 0, "repeated": 0}
    assert {it["point_name"] for it in weak["items"]} == {"技术标准统一", "隐私保护"}
    dash = client.get("/api/review/dashboard").json()
    assert dash["essay_weak"]["summary"] == weak["summary"]

    # 同一批改记录重试：只计一次
    retried = db.record_essay_weak_points(
        gid, "zy_wenxian", FIXED_GRADE["points"])
    assert all(r["deduped"] for r in retried)
    assert db.essay_weak_summary()["total"] == 2
    assert all(it["miss_count"] == 1 for it in db.list_essay_weak_points())

    # 推到到期日：今日复习可查到并可打开详情
    conn = db.connect()
    conn.execute("UPDATE essay_weak_points SET due_at=1")
    conn.commit()
    conn.close()
    due = client.get("/api/essay/weak?due_only=1").json()
    assert len(due["items"]) == 2
    wid = next(it["id"] for it in due["items"] if it["point_name"] == "隐私保护")
    detail = client.get(f"/api/essay/weak/{wid}").json()
    assert detail["grade"]["question"] == "写摘要"
    assert detail["grade"]["answer"] == "我的作答"
    assert detail["grade_missing"] is False

    # 补写 + 自评通过
    r = client.post("/api/essay/weak/review", json={
        "id": wid, "passed": True, "rewrite": "隐私保护：明确数据脱敏与授权边界"})
    assert r.status_code == 200
    item = r.json()["item"]
    assert item["stage"] == 2 and item["last_result"] == "passed"
    assert item["last_rewrite"] == "隐私保护：明确数据脱敏与授权边界"
    assert item["due_at"] > time.time()
    assert r.json()["summary"]["due"] == 1

    # 另一条自评未通过：回第 1 档
    wid2 = next(it["id"] for it in due["items"] if it["point_name"] == "技术标准统一")
    r2 = client.post("/api/essay/weak/review", json={
        "id": wid2, "passed": False, "rewrite": "统一技术标准"})
    item2 = r2.json()["item"]
    assert item2["stage"] == 1 and item2["last_result"] == "failed"
    assert r2.json()["summary"]["due"] == 0

    # 重新打开页面：持久化结果仍可读到
    again = {it["id"]: it for it in client.get("/api/essay/weak").json()["items"]}
    assert again[wid]["last_result"] == "passed"
    assert again[wid]["last_rewrite"] == "隐私保护：明确数据脱敏与授权边界"
    assert again[wid2]["last_result"] == "failed"

    # 历史批改记录缺失：可读提示
    conn = db.connect()
    conn.execute("DELETE FROM essay_grades WHERE id=?", (gid,))
    conn.commit()
    conn.close()
    missing = client.get(f"/api/essay/weak/{wid}").json()
    assert missing["grade_missing"] is True
    assert "不存在" in missing["grade_hint"]


# ---------------- Android 独立 APK 服务端闭环 ----------------

def _http_json(base: str, path: str, payload=None):
    req = urllib.request.Request(base + path)
    if payload is not None:
        req = urllib.request.Request(
            base + path, data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read().decode("utf-8"))
        except Exception:
            body = {}
        return e.code, body


def _http_text(base: str, path: str, payload):
    req = urllib.request.Request(
        base + path, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.read().decode("utf-8")


@pytest.fixture()
def mobile_server(tmp_path):
    """子进程启动 goshor_server，AI 流替换为固定批改样本，使用临时库。"""
    shutil.copy2(ROOT / "assets" / "content-sample.db", tmp_path / "goshor.db")
    (tmp_path / "img").mkdir()
    code = "\n".join([
        "import sys, threading, json",
        "from pathlib import Path",
        f"sys.path.insert(0, {str(ROOT)!r})",
        f"sys.path.insert(0, {str(SRV_DIR)!r})",
        "import app.db as _db",
        f"_db.CONTENT_DB_PATH = Path({str(tmp_path / 'content.db')!r})",
        f"_db.USER_DB_PATH = Path({str(tmp_path / 'user.db')!r})",
        "import app.ai as _ai",
        f"SAMPLE = {FIXED_GRADE!r}",
        "async def _fake(messages, temperature=0.2):",
        "    yield 'delta', json.dumps(SAMPLE, ensure_ascii=False)",
        "_ai.stream_chat_with_temp = _fake",
        "import goshor_server as g",
        f"p = g.start({str(tmp_path / 'goshor.db')!r}, "
        f"{str(tmp_path / 'img')!r}, {str(ROOT / 'static')!r})",
        "print('PORT=%d' % p, flush=True)",
        "threading.Event().wait()",
    ])
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.Popen(
        [sys.executable, "-u", "-c", code], cwd=str(ROOT),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        encoding="utf-8", errors="replace", env=env)
    port = None
    deadline = time.time() + 60
    try:
        while time.time() < deadline:
            if proc.poll() is not None:
                err = proc.stderr.read() if proc.stderr else ""
                raise RuntimeError(f"goshor_server 提前退出 rc={proc.returncode}: {err}")
            line = proc.stdout.readline()
            if line.startswith("PORT="):
                port = int(line.strip().split("=", 1)[1])
                break
        assert port, "未拿到 goshor_server 端口"
        base = f"http://127.0.0.1:{port}"
        for _ in range(60):
            try:
                with urllib.request.urlopen(base + "/api/auth/me", timeout=5) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.2)
        yield base, tmp_path
    finally:
        proc.kill()
        try:
            proc.wait(timeout=10)
        except Exception:
            pass


def test_mobile_weak_review_flow(mobile_server):
    base, tmp = mobile_server

    # 固定样本走 APK 批改 SSE：保存成绩并自动入队
    sse = _http_text(base, "/api/essay/grade", {
        "category": "zy_wenxian", "question": "写摘要", "material": "材料",
        "answer": "我的作答", "total_score": 20})
    gid = None
    for line in sse.splitlines():
        if line.startswith("data:"):
            ev = json.loads(line[5:].strip())
            if ev.get("type") == "saved":
                gid = int(ev["text"])
    assert gid, sse

    code, weak = _http_json(base, "/api/essay/weak")
    assert code == 200
    assert weak["summary"] == {"total": 2, "due": 0, "repeated": 0}
    assert {it["point_name"] for it in weak["items"]} == {"技术标准统一", "隐私保护"}
    code, dash = _http_json(base, "/api/review/dashboard")
    assert code == 200
    assert dash["essay_weak"]["summary"] == weak["summary"]

    # 用户个人库落盘：把排期推到过去 = 今日到期
    user_db = tmp / "users" / "data_0.db"
    conn = sqlite3.connect(user_db)
    conn.execute("UPDATE essay_weak_points SET due_at=1")
    conn.commit()
    conn.close()

    code, due = _http_json(base, "/api/essay/weak?due_only=1&limit=50")
    assert code == 200 and len(due["items"]) == 2
    wid = next(it["id"] for it in due["items"] if it["point_name"] == "隐私保护")
    wid2 = next(it["id"] for it in due["items"] if it["point_name"] == "技术标准统一")
    code, detail = _http_json(base, f"/api/essay/weak/{wid}")
    assert code == 200 and detail["grade_missing"] is False
    assert detail["grade"]["question"] == "写摘要"
    assert detail["grade"]["answer"] == "我的作答"
    assert [p["name"] for p in detail["grade"]["points"]] == [
        "成本上升", "技术标准统一", "隐私保护"]

    # 补写 + 自评通过 / 未通过
    code, passed = _http_json(base, "/api/essay/weak/review", {
        "id": wid, "passed": True, "rewrite": "补写隐私保护：脱敏与授权"})
    assert code == 200
    assert passed["item"]["stage"] == 2
    assert passed["item"]["last_result"] == "passed"
    assert passed["item"]["last_rewrite"] == "补写隐私保护：脱敏与授权"
    assert passed["item"]["due_at"] > time.time()
    code, failed = _http_json(base, "/api/essay/weak/review", {
        "id": wid2, "passed": False, "rewrite": "统一标准"})
    assert code == 200
    assert failed["item"]["stage"] == 1
    assert failed["item"]["last_result"] == "failed"

    # 重新打开页面：持久化结果仍可读到
    code, reopened = _http_json(base, "/api/essay/weak")
    by_id = {it["id"]: it for it in reopened["items"]}
    assert by_id[wid]["last_result"] == "passed"
    assert by_id[wid]["last_rewrite"] == "补写隐私保护：脱敏与授权"
    assert by_id[wid2]["last_result"] == "failed"
    assert reopened["summary"]["due"] == 0

    # 历史批改缺失提示
    conn = sqlite3.connect(user_db)
    conn.execute("DELETE FROM essay_grades WHERE id=?", (gid,))
    conn.commit()
    conn.close()
    code, missing = _http_json(base, f"/api/essay/weak/{wid}")
    assert code == 200 and missing["grade_missing"] is True
    assert "不存在" in missing["grade_hint"]

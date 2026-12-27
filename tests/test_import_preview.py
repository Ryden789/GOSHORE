"""P1 导入预览与提交一致性：重复跳过、跨卷复用、缺项阻止、学习记录保留。"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest
from conftest import seed_docs
from fastapi.testclient import TestClient

from app import db, importer
from app.main import app

ROOT = Path(__file__).resolve().parent.parent
SRV_DIR = ROOT / "android" / "app" / "src" / "main" / "python"


def _item(stem="甲比乙快，谁更快？", exam="2024年国考行测", no=1, **extra):
    base = {
        "no": no,
        "stem": stem,
        "material": "",
        "options": [{"label": "A", "text": "甲"}, {"label": "B", "text": "乙"}],
        "answer": "A",
        "analysis": "甲的速度更大，所以甲更快。",
        "module": "判断推理",
        "kaodian": "逻辑",
        "region": "国考",
        "year": "2024",
        "exam": exam,
    }
    base.update(extra)
    return base


@pytest.fixture()
def vault(tmp_path, monkeypatch):
    v = tmp_path / "vault"
    (v / "90-图片").mkdir(parents=True)
    (v / "90-图片" / "ok.png").write_bytes(
        b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    monkeypatch.setattr(importer, "load_settings", lambda: {"vault_path": str(v)})
    return v


def _fixed_items():
    return [
        _item(),  # 可导入
        _item(exam="2024年省考行测", no=12),  # 跨卷复用
        _item(),  # 同批重复
        _item(stem="缺答案的题目内容", answer=""),  # 缺答案
        _item(stem="缺材料的资料分析题", module="资料分析", material=""),  # 缺材料
        _item(stem="缺配图题 <img src=\"/img?path=90-图片/missing.png\">"),  # 缺配图
        _item(stem="有配图题 <img src=\"90-图片/ok.png\">", no=7,
              exam="2024年联考行测"),  # 配图存在
    ]


def test_preview_reports_all_issue_types(vault):
    defaults = {"module": "判断推理", "exam": "2024年国考行测"}
    out = importer.preview_import(_fixed_items(), defaults)
    s = out["summary"]
    assert s["total"] == 7
    assert s["import"] == 3
    assert s["skip_duplicate"] == 1
    assert s["cross_paper"] == 1
    assert s["block"] == 3
    assert s["missing_answer"] == 1
    assert s["missing_material"] == 1
    assert s["missing_image"] == 1
    types = {ev["type"] for ev in out["issues"]}
    assert {"duplicate", "cross_paper", "missing_answer",
            "missing_material", "missing_image"} <= types
    rows = out["rows"]
    assert rows[0]["action"] == "import" and rows[0]["qid"].startswith("fp-")
    assert rows[1]["action"] == "import" and rows[1]["cross_paper"] is True
    assert rows[1]["qid"] != rows[0]["qid"]
    assert rows[2]["action"] == "skip" and rows[2]["duplicate"] is True
    assert rows[3]["action"] == "block"
    assert "缺答案" in rows[3]["reason"]
    assert "缺材料" in rows[4]["reason"]
    assert "缺配图" in rows[5]["reason"]
    assert rows[6]["action"] == "import"
    assert any(ev["type"] == "cross_paper" and ev["action"] == "import"
               for ev in out["issues"])


def test_desktop_commit_skips_duplicates_and_preserves_learning(temp_db, vault):
    defaults = {"module": "判断推理", "exam": "2024年国考行测"}
    items = _fixed_items()
    prev = importer.preview_import(items, defaults)
    res = importer.commit_items(items, defaults)
    assert res["ok"] is True
    assert res["saved"] == prev["summary"]["import"] == 3
    assert res["duplicates"] == prev["summary"]["skip_duplicate"] == 1
    assert res["blocked"] == prev["summary"]["block"] == 3
    assert res["cross_paper"] == prev["summary"]["cross_paper"] == 1
    assert res["total"] == 3
    assert len(res["skipped_items"]) == 4

    conn = db.connect()
    try:
        docs = [dict(r) for r in conn.execute(
            "SELECT id,qid,path,exam,data FROM documents WHERE kind='真题' ORDER BY id")]
    finally:
        conn.close()
    assert len(docs) == 3
    by_exam = {d["exam"]: d for d in docs}
    assert set(by_exam) == {"2024年国考行测", "2024年省考行测", "2024年联考行测"}
    base_doc = by_exam["2024年国考行测"]
    cross_doc = by_exam["2024年省考行测"]
    img_doc = by_exam["2024年联考行测"]
    assert base_doc["qid"].startswith("fp-") and cross_doc["qid"].startswith("fp-")
    assert base_doc["qid"] != cross_doc["qid"]
    assert str(json.loads(base_doc["data"])["no"]) == "1"
    assert str(json.loads(cross_doc["data"])["no"]) == "12"
    assert "/img?path=" in json.loads(img_doc["data"])["stem"]
    assert "%2Fimg%3Fpath" not in json.loads(img_doc["data"])["stem"]

    # 已有作答与复习进度
    db.add_answer(base_doc["id"], "A", True, 1200)
    db.add_answer(cross_doc["id"], "B", False, 900)
    before = [(d["id"], d["qid"], d["path"], d["exam"]) for d in docs]

    # 再次提交同一批：全部重复/阻止，不新增条目、不改原题与学习记录
    prev2 = importer.preview_import(items, defaults)
    assert prev2["summary"]["import"] == 0
    assert prev2["summary"]["skip_duplicate"] == 4
    assert prev2["summary"]["block"] == 3
    res2 = importer.commit_items(items, defaults)
    assert res2["saved"] == 0
    assert res2["duplicates"] == prev2["summary"]["skip_duplicate"] == 4
    assert res2["blocked"] == 3
    assert res2["total"] == 3

    conn = db.connect()
    try:
        docs2 = [dict(r) for r in conn.execute(
            "SELECT id,qid,path,exam FROM documents WHERE kind='真题' ORDER BY id")]
        ans = conn.execute(
            "SELECT COUNT(*) c FROM answers WHERE doc_id=?",
            (base_doc["id"],)).fetchone()["c"]
        rp = conn.execute(
            "SELECT stage FROM review_plan WHERE doc_id=?",
            (cross_doc["id"],)).fetchone()
    finally:
        conn.close()
    assert [(d["id"], d["qid"], d["path"], d["exam"]) for d in docs2] == before
    assert ans == 1
    assert rp is not None and rp["stage"] == 1


def test_existing_library_duplicate_and_missing_answer_parse(temp_db, vault):
    conn = db.connect()
    try:
        seed_docs(conn, [{
            "title": "甲比乙快", "module": "判断推理", "region": "国考",
            "year": "2024", "kaodian": "逻辑",
            "data": {
                "stem": "甲比乙快，谁更快？",
                "options": [{"label": "A", "text": "甲", "correct": True},
                            {"label": "B", "text": "乙", "correct": False}],
                "official": "答案：A",
            },
        }])
        conn.execute("UPDATE documents SET qid='2024国考-001', exam='2024年国考行测' WHERE id=1")
        conn.commit()
    finally:
        conn.close()
    defaults = {"module": "判断推理", "exam": "2024年国考行测"}
    prev = importer.preview_import([_item()], defaults)
    assert prev["summary"]["skip_duplicate"] == 1
    assert prev["rows"][0]["existing_qid"] == "2024国考-001"
    res = importer.commit_items([_item()], defaults)
    assert res["saved"] == 0 and res["duplicates"] == 1
    conn = db.connect()
    try:
        row = conn.execute("SELECT id,qid FROM documents WHERE kind='真题'").fetchone()
    finally:
        conn.close()
    assert (row["id"], row["qid"]) == (1, "2024国考-001")

    # 原始 JSON 缺答案：不再直接丢弃，而是进入预览并标为缺答案阻止
    raw = json.dumps([{
        "stem": "这道题没有写答案", "options": ["A. 甲", "B. 乙"],
        "module": "判断推理",
    }], ensure_ascii=False)
    items, errors = importer.parse_json_bank(raw)
    assert len(items) == 1 and items[0]["answer"] == "" and errors == []
    prev2 = importer.preview_import(items, defaults)
    assert prev2["summary"]["missing_answer"] == 1
    assert prev2["rows"][0]["action"] == "block"


def test_desktop_api_preview_matches_commit(temp_db, vault):
    conn = db.connect()
    try:
        db.init_db(conn)
        conn.execute(
            "INSERT INTO documents(id,path,kind,title,module,data,search_text)"
            " VALUES(1,'p1','真题','占位题','判断推理','{}','占位题')")
        conn.commit()
    finally:
        conn.close()
    defaults = {"module": "判断推理", "exam": "2024年国考行测"}
    payload = {"text": json.dumps(_fixed_items(), ensure_ascii=False),
               "defaults": defaults}
    with TestClient(app) as c:
        prev = c.post("/api/import/json/preview", json=payload).json()
        assert prev["summary"]["import"] == 3
        assert prev["summary"]["skip_duplicate"] == 1
        assert prev["summary"]["block"] == 3
        r = c.post("/api/import/commit", json={
            "items": prev["items"], "defaults": defaults}).json()
    assert r["ok"] is True
    assert r["saved"] == prev["summary"]["import"]
    assert r["duplicates"] == prev["summary"]["skip_duplicate"]
    assert r["blocked"] == prev["summary"]["block"]
    assert r["cross_paper"] == prev["summary"]["cross_paper"]
    assert len(r["skipped"]) == 4


def test_mobile_commit_preview_consistent_and_keeps_progress(mobile_db, monkeypatch):
    defaults = {"module": "判断推理", "exam": "2024年国考行测"}
    monkeypatch.setattr(importer, "image_exists", lambda rel: rel == "90-图片/ok.png")
    items = _fixed_items()
    items[0]["material"] = "共同材料"
    items[1]["material"] = "共同材料"
    prev = importer.preview_import(items, defaults)
    assert prev["summary"]["import"] == 3
    assert prev["summary"]["skip_duplicate"] == 1
    assert prev["summary"]["block"] == 3
    assert prev["summary"]["cross_paper"] == 1

    res = mobile_db.mobile_commit_items(items, defaults)
    assert res["saved"] == prev["summary"]["import"] == 3
    assert res["duplicates"] == prev["summary"]["skip_duplicate"] == 1
    assert res["blocked"] == prev["summary"]["block"] == 3
    assert res["cross_paper"] == prev["summary"]["cross_paper"] == 1
    assert res["total"] == 3
    assert len(res["skipped_items"]) == 4

    conn = db.connect()
    try:
        docs = [dict(r) for r in conn.execute(
            "SELECT id,qid,path,exam,data FROM my_documents ORDER BY id")]
    finally:
        conn.close()
    assert len(docs) == 3
    by_exam = {d["exam"]: d for d in docs}
    base_doc = by_exam["2024年国考行测"]
    cross_doc = by_exam["2024年省考行测"]
    img_doc = by_exam["2024年联考行测"]
    assert img_doc["qid"].startswith("fp-")
    assert base_doc["qid"].startswith("fp-") and cross_doc["qid"].startswith("fp-")
    assert base_doc["qid"] != cross_doc["qid"]
    base_data = json.loads(base_doc["data"])
    assert base_data["material"] == "共同材料"
    assert str(base_data["no"]) == "1"
    assert str(json.loads(cross_doc["data"])["no"]) == "12"

    mobile_db.add_answer(base_doc["id"], "A", True, 1000)
    mobile_db.add_answer(cross_doc["id"], "B", False, 800)
    before = [(d["id"], d["qid"], d["path"], d["exam"]) for d in docs]

    prev2 = importer.preview_import(items, defaults)
    assert prev2["summary"]["import"] == 0
    assert prev2["summary"]["skip_duplicate"] == 4
    res2 = mobile_db.mobile_commit_items(items, defaults)
    assert res2["saved"] == 0
    assert res2["duplicates"] == prev2["summary"]["skip_duplicate"] == 4
    assert res2["blocked"] == 3
    assert res2["total"] == 3

    conn = db.connect()
    try:
        docs2 = [dict(r) for r in conn.execute(
            "SELECT id,qid,path,exam FROM my_documents ORDER BY id")]
        ans = conn.execute(
            "SELECT COUNT(*) c FROM answers WHERE doc_id=?",
            (base_doc["id"],)).fetchone()["c"]
        rp = conn.execute(
            "SELECT stage FROM review_plan WHERE doc_id=?",
            (cross_doc["id"],)).fetchone()
    finally:
        conn.close()
    assert [(d["id"], d["qid"], d["path"], d["exam"]) for d in docs2] == before
    assert ans == 1
    assert rp is not None and rp["stage"] == 1


def _post_json(base: str, path: str, payload: dict):
    req = urllib.request.Request(
        base + path, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def test_mobile_server_import_preview_matches_commit(tmp_path):
    """APK 服务端 /api/import/json/preview 与 /api/import/commit 闭环。"""
    shutil.copy2(ROOT / "assets" / "content-sample.db", tmp_path / "goshor.db")
    img_dir = tmp_path / "img"
    (img_dir / "90-图片").mkdir(parents=True)
    (img_dir / "90-图片" / "ok.png").write_bytes(
        b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    code = "\n".join([
        "import sys, threading",
        "from pathlib import Path",
        f"sys.path.insert(0, {str(ROOT)!r})",
        f"sys.path.insert(0, {str(SRV_DIR)!r})",
        "import app.db as _db",
        f"_db.CONTENT_DB_PATH = Path({str(tmp_path / 'content.db')!r})",
        f"_db.USER_DB_PATH = Path({str(tmp_path / 'user.db')!r})",
        "import goshor_server as g",
        f"p = g.start({str(tmp_path / 'goshor.db')!r}, {str(img_dir)!r}, "
        f"{str(ROOT / 'static')!r})",
        "print('PORT=%d' % p, flush=True)",
        "threading.Event().wait()",
    ])
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.Popen(
        [sys.executable, "-u", "-c", code], cwd=str(ROOT),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        encoding="utf-8", errors="replace", env=env)
    try:
        port = None
        deadline = time.time() + 60
        while time.time() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(proc.stderr.read() if proc.stderr else "server exited")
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
        defaults = {"module": "判断推理", "exam": "2024年国考行测"}
        items = _fixed_items()
        prev = _post_json(base, "/api/import/json/preview", {
            "text": json.dumps(items, ensure_ascii=False), "defaults": defaults})
        assert prev["summary"]["import"] == 3
        assert prev["summary"]["skip_duplicate"] == 1
        assert prev["summary"]["block"] == 3
        assert prev["summary"]["cross_paper"] == 1
        r = _post_json(base, "/api/import/commit", {
            "items": prev["items"], "defaults": defaults})
        assert r["saved"] == prev["summary"]["import"] == 3
        assert r["duplicates"] == 1
        assert r["blocked"] == 3
        assert r["cross_paper"] == 1
        assert r["total"] == 243
        r2 = _post_json(base, "/api/import/commit", {
            "items": prev["items"], "defaults": defaults})
        assert r2["saved"] == 0 and r2["duplicates"] == 4
        assert r2["blocked"] == 3 and r2["total"] == 243
        conn = sqlite3.connect(tmp_path / "users" / "data_0.db")
        rows = conn.execute(
            "SELECT qid,exam FROM my_documents ORDER BY id").fetchall()
        conn.close()
        assert len(rows) == 3
        assert len({r[0] for r in rows}) == 3
        assert {r[1] for r in rows} == {
            "2024年国考行测", "2024年省考行测", "2024年联考行测"}
    finally:
        proc.kill()
        try:
            proc.wait(timeout=10)
        except Exception:
            pass

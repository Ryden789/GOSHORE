"""EXAM-P0-002：个人留卷、跨卷避重、开卷快照与首答报告（T01-T15）。

所有用例只跑临时库，不触碰 data/goshor.db。
"""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import config, db
from app.main import app

EXAM_A = "2026年国家公务员录用考试《行测》题（地市级网友回忆版）"
EXAM_B = "2026年国家公务员录用考试《行测》题（副省级网友回忆版）"
EXAM_NM = "2026年内蒙古公务员录用考试《行测》题（网友回忆版）"


def _insert(conn, rows):
    for i, d in enumerate(rows, 1):
        conn.execute(
            """INSERT INTO documents
               (id,path,kind,qid,title,module,daclass,region,year,kaodian,
                data,search_text,exam,material_fp)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (d.get("id", i), f"p{d.get('id', i)}", d.get("kind", "真题"),
             d.get("qid", ""), d.get("title", f"题{d.get('id', i)}"),
             d.get("module", ""), d.get("daclass", ""), d.get("region", ""),
             d.get("year", ""), d.get("kaodian", ""),
             json.dumps(d.get("data", {}), ensure_ascii=False),
             d.get("search_text", d.get("title", "")), d.get("exam", ""),
             d.get("material_fp", "")),
        )


def _exam_rows(start, exam, n, *, module="判断推理", kaodian="判断推理 / 图形推理",
               year="2026", qid_prefix=None, fp_prefix=None, political=False):
    rows = []
    for j in range(n):
        did = start + j
        qid = f"{qid_prefix}-{j + 1}" if qid_prefix else f"Q{did}"
        fp = f"{fp_prefix}-{j + 1}" if fp_prefix else ""
        mod = "政治理论" if political else module
        kd = "政治理论 / 新思想" if political else kaodian
        src = "01-政治理论" if political else ""
        rows.append({
            "id": did, "exam": exam, "year": year, "qid": qid,
            "material_fp": fp, "module": mod, "kaodian": kd,
            "title": f"{exam}-{did}", "data": {"src": src, "no": j + 1},
            "search_text": exam,
        })
    return rows


@pytest.fixture()
def seeded(temp_db):
    conn = temp_db.connect()
    docs = []
    docs += _exam_rows(1, EXAM_A, 16, qid_prefix="A")
    docs += _exam_rows(17, EXAM_B, 16, qid_prefix="B")
    docs += _exam_rows(33, EXAM_NM, 12, qid_prefix="N")
    # 给 EXAM_A 造政治理论题，便于模板/空池口径验证
    for j in range(4):
        docs.append({
            "id": 45 + j, "exam": EXAM_A, "year": "2026",
            "qid": f"A-POL-{j + 1}", "title": f"政治{j}",
            "module": "政治理论", "kaodian": "政治理论 / 新思想",
            "data": {"src": "01-政治理论", "no": j + 1},
        })
    _insert(conn, docs)
    conn.commit()
    conn.close()
    return temp_db


@pytest.fixture()
def client(tmp_path, monkeypatch, seeded):
    monkeypatch.setattr(config, "SETTINGS_PATH", tmp_path / "settings.json")
    import app.main as main_mod
    monkeypatch.setattr(main_mod, "SETTINGS_PATH", tmp_path / "settings.json")
    with TestClient(app) as c:
        yield c


# ---------------- T01：留卷唯一、幂等、版本、解除、重留 ----------------

def test_t01_reserve_idempotent_version_and_release(seeded):
    r1 = seeded.reserve_exam(EXAM_A)
    assert r1["ok"] and r1["created"] and r1["item"]["version"] == 1
    r2 = seeded.reserve_exam(EXAM_A)
    assert r2["ok"] and not r2["created"]
    assert r2["item"]["res_id"] == r1["item"]["res_id"]
    items = seeded.list_reservations()["items"]
    assert len(items) == 1 and items[0]["status"] == "ok"
    assert items[0]["qids_count"] == 20 and items[0]["current_count"] == 20
    # 解除版本不匹配 → 拒绝
    bad = seeded.release_exam(EXAM_A, 99)
    assert bad["ok"] is False and bad["code"] == "stale"
    ok = seeded.release_exam(EXAM_A, 1)
    assert ok["ok"] and ok["released"] is True
    assert seeded.list_reservations()["items"] == []
    # 重新留卷 → 版本递增
    r3 = seeded.reserve_exam(EXAM_A)
    assert r3["ok"] and r3["created"] and r3["item"]["version"] == 2
    assert len(seeded.list_reservations()["items"]) == 1


# ---------------- T02：多卷并集避重 + 空池原因 + 模板缺口优先说明留卷影响 ----------------

def test_t02_multi_reservation_union_no_leak_and_empty_reason(client, seeded):
    a_ids = set(seeded.exam_paper_ids(EXAM_A))
    b_ids = set(seeded.exam_paper_ids(EXAM_B))
    assert seeded.reserve_exam(EXAM_A)["ok"]
    assert seeded.reserve_exam(EXAM_B)["ok"]
    protected = a_ids | b_ids

    # 自适应 / 顺序 / 随机 / 模板 / C类 均不得返回受保护题
    assert not (set(seeded.adaptive_paper("判断推理", 30)) & protected)
    assert not (set(seeded.sequential_paper("判断推理", "", 30)) & protected)
    assert not (set(seeded.random_paper("判断推理", "", 30)) & protected)
    tpl = seeded.template_paper(target="guokao", paper="city", year="2026")
    assert not (set(tpl.get("ids", [])) & protected)
    assert seeded.count_paper_pool("政治理论", target="guokao", paper="city", year="2026") == 0

    # 空池：不静默补回受保护题，并给出留卷原因
    r = client.post("/api/paper", json={
        "module": "政治理论", "n": 5, "target": "guokao",
        "paper": "city", "year": "2026",
    }).json()
    assert r["ids"] == []
    assert r["blocked_by_reservations"] is True
    assert "留卷" in r["reason"]
    r2 = client.post("/api/paper/sequential", json={
        "module": "政治理论", "n": 5, "target": "guokao",
        "paper": "city", "year": "2026",
    }).json()
    assert r2["ids"] == [] and r2["blocked_by_reservations"] is True
    r3 = client.post("/api/paper/adaptive", json={
        "module": "政治理论", "n": 5, "target": "guokao",
        "paper": "city", "year": "2026",
    }).json()
    assert r3["ids"] == [] and r3["blocked_by_reservations"] is True

    # 模板：缺口优先说明留卷排除
    t = client.post("/api/exam-template", json={
        "target": "guokao", "paper": "city", "year": "2026",
    }).json()
    assert t["ok"] is False
    assert t["blocked_by_reservations"] is True
    assert t["reservation_excluded_total"] > 0
    assert any("留卷排除" in x for x in t["lack"])
    assert "留卷" in t["error"]

    # C 类智能组卷：排除受保护题；无可用题时标记 blocked_by_reservations
    ce = client.post("/api/ce-paper", json={}).json()
    assert not (set(ce["ids"]) & protected)
    assert ce["blocked_by_reservations"] is False or ce["ids"] == []


# ---------------- T03：空 qid / 空材料指纹不误伤其它卷 ----------------

def test_t03_blank_qid_and_fp_do_not_protect_other_exams(temp_db):
    conn = temp_db.connect()
    rows = []
    # A、B 都无 qid / material_fp；C 有稳定 qid
    for i in range(1, 5):
        rows.append({"id": i, "exam": "A卷", "qid": "", "material_fp": "",
                     "module": "判断推理", "title": f"A{i}"})
    for i in range(5, 9):
        rows.append({"id": i, "exam": "B卷", "qid": "", "material_fp": "",
                     "module": "判断推理", "title": f"B{i}"})
    rows.append({"id": 9, "exam": "C卷", "qid": "CQ-1", "material_fp": "CM-1",
                 "module": "判断推理", "title": "C1"})
    rows.append({"id": 10, "exam": "D卷", "qid": "DQ-1", "material_fp": "CM-1",
                 "module": "判断推理", "title": "D1"})
    _insert(conn, rows)
    conn.commit()
    conn.close()
    assert temp_db.reserve_exam("A卷")["ok"]
    assert temp_db.reserve_exam("C卷")["ok"]
    # B 卷空 qid/fp 不被 A 卷误伤
    b_ids = temp_db.random_paper("判断推理", n=4)
    assert set(b_ids) == {5, 6, 7, 8}
    assert temp_db.count_paper_pool("判断推理") == 4   # 只剩 B 卷 4 题
    # 非空 material_fp 跨卷命中：D 卷与 C 卷同材料，仍被保护
    got = set(temp_db.random_paper("判断推理", n=10))
    assert 9 not in got and 10 not in got and got == {5, 6, 7, 8}


# ---------------- T04：账号隔离（个人库隔离） ----------------

def test_t04_account_isolation(mobile_db):
    # 向共享题库写入文档
    raw = sqlite3.connect(mobile_db.DB_PATH)
    raw.row_factory = sqlite3.Row
    try:
        _insert(raw, _exam_rows(1, EXAM_A, 4, qid_prefix="ACC"))
        raw.commit()
    finally:
        raw.close()
    mobile_db.set_user(1)
    assert mobile_db.reserve_exam(EXAM_A)["ok"]
    assert len(mobile_db.list_reservations()["items"]) == 1
    mobile_db.set_user(2)
    assert mobile_db.list_reservations()["items"] == []
    # B 账号仍可抽到该卷题目
    assert set(mobile_db.random_paper("判断推理", n=4)) == {1, 2, 3, 4}
    mobile_db.set_user(1)
    assert mobile_db.random_paper("判断推理", n=4) == []
    assert len(mobile_db.list_reservations()["items"]) == 1


# ---------------- T05：搜题/详情受保护提示 ----------------

def test_t05_search_and_doc_reserved_flag(client, seeded):
    assert seeded.reserve_exam(EXAM_A)["ok"]
    res = client.post("/api/search", json={"q": "地市", "page_size": 50}).json()
    assert res["items"]
    assert all(it["reserved"] for it in res["items"] if it["exam"] == EXAM_A)
    res_b = client.post("/api/search", json={"q": "副省", "page_size": 50}).json()
    assert all(it["reserved"] is False for it in res_b["items"])
    doc = client.get("/api/doc/1").json()
    assert doc["reserved"] is True and EXAM_A in doc["reserved_exams"]
    doc_b = client.get("/api/doc/17").json()
    assert doc_b["reserved"] is False


# ---------------- T06/T07：预览口径与重合提示 ----------------

def test_t06_preview_four_groups_and_completeness(temp_db):
    conn = temp_db.connect()
    _insert(conn, [
        {"id": 1, "exam": EXAM_A, "qid": "Q1", "material_fp": "M1", "module": "判断推理", "title": "已答同题"},
        {"id": 2, "exam": EXAM_A, "qid": "Q2", "material_fp": "M2", "module": "资料分析", "title": "仅同材料"},
        {"id": 3, "exam": EXAM_A, "qid": "", "material_fp": "", "module": "判断推理", "title": "标识不全"},
        {"id": 4, "exam": EXAM_A, "qid": "Q4", "material_fp": "", "module": "判断推理", "title": "独立首答"},
        {"id": 5, "exam": EXAM_B, "qid": "Q5", "material_fp": "M2", "module": "资料分析", "title": "历史材料题"},
    ])
    conn.commit()
    conn.close()
    # 历史：做过 Q1 同题；做过 Q5（与 Q2 同材料但不同题）
    temp_db.add_answer(1, "A", True, 1000)
    temp_db.add_answer(5, "A", True, 1000)
    p = temp_db.reservation_preview(EXAM_A)
    assert p["ok"] and p["total"] == 4
    assert p["answered_same"] == 1
    assert p["only_material"] == 1
    assert p["missing_identifier"] == 1
    assert p["no_record"] == 1
    assert p["eligible"] == 4 and p["remaining_candidates"] == 4
    # 完整性口径回传
    assert p["c"] == 4
    # 筛选子集
    p2 = temp_db.reservation_preview(EXAM_A, module="资料分析")
    assert p2["eligible"] == 1 and p2["only_material"] == 1


def test_t07_preview_overlap_and_reserved_excluded(client, seeded):
    assert seeded.reserve_exam(EXAM_A)["ok"]
    assert seeded.reserve_exam(EXAM_B)["ok"]
    p = client.post("/api/exam-reservations/preview", json={"exam": EXAM_A}).json()
    assert p["reserved_self"]["exam"] == EXAM_A
    assert p["reserved_excluded"] == 20
    assert p["remaining_candidates"] == 0
    assert p["overlaps"] == []      # A/B 题号不同，无重合
    # 构造跨卷同材料：把 A、B 各一题改成相同 material_fp，预览 A 应提示重合
    conn = seeded.connect()
    conn.execute("UPDATE documents SET material_fp='M-X' WHERE id IN (1, 17)")
    conn.commit()
    conn.close()
    p2 = client.post("/api/exam-reservations/preview", json={"exam": EXAM_A}).json()
    assert p2["overlaps"] and p2["overlaps"][0]["same_material"] == 1


# ---------------- T08：开卷快照题位分类 ----------------

def test_t08_session_snapshot_categories(temp_db):
    conn = temp_db.connect()
    _insert(conn, [
        {"id": 1, "exam": EXAM_A, "qid": "Q1", "material_fp": "M1", "module": "判断推理", "title": "同题"},
        {"id": 2, "exam": EXAM_A, "qid": "Q2", "material_fp": "M2", "module": "资料分析", "title": "同材料"},
        {"id": 3, "exam": EXAM_A, "qid": "", "material_fp": "", "module": "判断推理", "title": "缺标识"},
        {"id": 4, "exam": EXAM_A, "qid": "Q4", "material_fp": "", "module": "判断推理", "title": "首答"},
        {"id": 5, "exam": EXAM_B, "qid": "Q5", "material_fp": "M2", "module": "资料分析", "title": "历史"},
    ])
    conn.commit()
    conn.close()
    temp_db.add_answer(1, "A", True, 1000)
    temp_db.add_answer(5, "A", True, 1000)
    s = temp_db.open_exam_session(EXAM_A, [1, 2, 3, 4], title=EXAM_A)
    assert s["ok"] and s["session_id"]
    assert s["categories"] == {
        "1": "same_qid", "2": "same_material",
        "3": "missing_id", "4": "first",
    }
    got = temp_db.get_exam_session(s["session_id"])
    assert got["status"] == "open" and got["items"] == [1, 2, 3, 4]


# ---------------- T09/T10/T11：交卷幂等、自动解除对应版本、重留旧草稿 ----------------

def test_t09_batch_idempotent_and_auto_release(client, seeded):
    assert seeded.reserve_exam(EXAM_A)["ok"]
    resv = seeded.list_reservations()["items"][0]
    s = seeded.open_exam_session(
        EXAM_A, [1, 2, 3, 4], title=EXAM_A,
        reservation={"res_id": resv["res_id"], "exam": EXAM_A, "version": resv["version"]})
    body = {
        "session_id": s["session_id"],
        "items": [
            {"doc_id": 1, "selected": "A", "correct": True, "ms": 1000},
            {"doc_id": 2, "selected": "B", "correct": False, "ms": 2000},
        ],
    }
    r1 = client.post("/api/answer/batch", json=body).json()
    assert r1["ok"] and r1["replayed"] is False and r1["n"] == 2
    assert r1["reservation_released"] is True
    assert seeded.list_reservations()["items"] == []
    conn = seeded.connect()
    cnt1 = conn.execute("SELECT COUNT(*) c FROM answers").fetchone()["c"]
    conn.close()
    # 重试同一会话：不重复写答案，返回同一报告
    r2 = client.post("/api/answer/batch", json=body).json()
    assert r2["ok"] and r2["replayed"] is True and r2["n"] == 0
    assert r2["report"]["overall"]["ok"] == 1
    assert r2["report"]["overall"]["wrong"] == 1
    conn = seeded.connect()
    cnt2 = conn.execute("SELECT COUNT(*) c FROM answers").fetchone()["c"]
    conn.close()
    assert cnt2 == cnt1
    # 再留新卷并开新会话，旧会话重试不会解除新留卷
    r3 = seeded.reserve_exam(EXAM_A)
    assert r3["item"]["version"] == 2
    r_old = client.post("/api/answer/batch", json=body).json()
    assert r_old["replayed"] is True
    assert len(seeded.list_reservations()["items"]) == 1
    assert seeded.list_reservations()["items"][0]["version"] == 2


def test_t10_frontend_retry_preserves_draft_and_shows_report():
    root = Path(__file__).resolve().parent.parent
    for rel in ("static/app.js", "static/m/m.js"):
        src = (root / rel).read_text(encoding="utf-8")
        assert "交卷失败，已保留草稿" in src
        assert "session_id: runMeta.session_id" in src
        assert "FirstAnswerReport.html(lastReport)" in src
        # 交卷失败分支必须在 DraftPaper.clear() 之前 return
        i_catch = src.index("交卷失败，已保留草稿")
        i_clear = src.index("DraftPaper.clear()", i_catch)
        assert "return;" in src[i_catch:i_clear]


def test_t11_old_version_session_does_not_release_new_reservation(seeded):
    r1 = seeded.reserve_exam(EXAM_A)
    v1 = r1["item"]
    assert seeded.release_exam(EXAM_A, 1)["released"] is True
    r2 = seeded.reserve_exam(EXAM_A)
    assert r2["item"]["version"] == 2
    s = seeded.open_exam_session(
        EXAM_A, [1, 2], title=EXAM_A,
        reservation={"res_id": v1["res_id"], "exam": EXAM_A, "version": 1})
    out = seeded.add_answers_batch(
        [{"doc_id": 1, "selected": "A", "correct": True, "ms": 1000}],
        s["session_id"])
    assert out["ok"] and out["reservation_released"] is False
    assert "版本已更新" in out["reservation_release_reason"]
    active = seeded.list_reservations()["items"]
    assert len(active) == 1 and active[0]["version"] == 2


# ---------------- T12：15 题报表 8/11 与 3/5 ----------------

def test_t12_fifteen_question_report_8_of_11_and_3_of_5(temp_db):
    conn = temp_db.connect()
    rows = []
    for i in range(1, 16):
        if i <= 8:
            qid = f"F-{i}"       # 独立首答 8 题
        else:
            qid = f"S-{i}"       # 同题复做 7 题
        rows.append({"id": i, "exam": EXAM_A, "qid": qid,
                     "module": "判断推理", "title": f"题{i}"})
    _insert(conn, rows)
    conn.commit()
    conn.close()
    # 9~15 预先作答过 → 会话题位归同题复做
    for did in range(9, 16):
        temp_db.add_answer(did, "A", True, 500)
    s = temp_db.open_exam_session(EXAM_A, list(range(1, 16)), title=EXAM_A)
    cats = s["categories"]
    assert sum(1 for v in cats.values() if v == "first") == 8
    assert sum(1 for v in cats.values() if v == "same_qid") == 7
    items = []
    # 独立首答：1-3 对，4-5 错，6-8 未答 → 3/5
    for did in (1, 2, 3):
        items.append({"doc_id": did, "selected": "A", "correct": True, "ms": 1000})
    for did in (4, 5):
        items.append({"doc_id": did, "selected": "B", "correct": False, "ms": 1000})
    for did in (6, 7, 8):
        items.append({"doc_id": did, "selected": "", "correct": None, "ms": 0})
    # 同题复做：9-13 对，14 错，15 未答 → 5/6
    for did in range(9, 14):
        items.append({"doc_id": did, "selected": "A", "correct": True, "ms": 1000})
    items.append({"doc_id": 14, "selected": "B", "correct": False, "ms": 1000})
    items.append({"doc_id": 15, "selected": "", "correct": None, "ms": 0})
    out = temp_db.add_answers_batch(items, s["session_id"])
    rep = out["report"]
    assert rep["overall"]["ok"] == 8 and rep["overall"]["judged"] == 11
    assert rep["overall"]["wrong"] == 3 and rep["overall"]["blank"] == 4
    assert rep["overall"]["rate"] == 72.7
    gmap = {g["key"]: g for g in rep["groups"]}
    assert (gmap["first"]["ok"], gmap["first"]["judged"]) == (3, 5)
    assert gmap["first"]["rate"] == 60.0
    assert (gmap["same_qid"]["ok"], gmap["same_qid"]["judged"]) == (5, 6)
    assert len(rep["first_wrong_ids"]) == 2 and set(rep["first_wrong_ids"]) == {4, 5}


# ---------------- T13：三态修复（None 不误判错，空分母暂无可判分记录） ----------------

def test_t13_tristate_none_not_wrong_and_empty_denominator(temp_db):
    conn = temp_db.connect()
    _insert(conn, _exam_rows(1, EXAM_A, 2, qid_prefix="T"))
    conn.commit()
    conn.close()
    s = temp_db.open_exam_session(EXAM_A, [1, 2], title=EXAM_A)
    out = temp_db.add_answers_batch([
        {"doc_id": 1, "selected": "A", "correct": None, "ms": 1000},
        {"doc_id": 2, "selected": "B", "correct": None, "ms": 1000},
    ], s["session_id"])
    conn = temp_db.connect()
    rows = conn.execute("SELECT doc_id, correct FROM answers ORDER BY doc_id").fetchall()
    conn.close()
    assert [(r["doc_id"], r["correct"]) for r in rows] == [(1, None), (2, None)]
    rep = out["report"]
    assert rep["overall"]["judged"] == 0 and rep["overall"]["rate"] is None
    assert rep["overall"]["ungraded"] == 2 and rep["overall"]["wrong"] == 0
    assert rep["empty_text"] == "暂无可判分记录"
    # 移动端服务端源码不得再用 bool(None) 把待补题压成错题
    mobile_srv = (Path(__file__).resolve().parent.parent / "android" / "app" / "src" /
                  "main" / "python" / "goshor_server.py").read_text(encoding="utf-8")
    assert mobile_srv.count("db._tri_bool(b.get(\"correct\"))") >= 1
    assert "db.add_answers_batch(" in mobile_srv
    assert "bool(it.get(\"correct\"))" not in mobile_srv


# ---------------- T14：旧草稿 legacy 与换库重新关联 ----------------

def test_t14_legacy_draft_and_relink(temp_db):
    conn = temp_db.connect()
    _insert(conn, _exam_rows(1, EXAM_A, 3, qid_prefix="OLD"))
    conn.commit()
    conn.close()
    s = temp_db.open_exam_session(EXAM_A, [1, 2, 3], title=EXAM_A, legacy=True)
    assert all(v == "missing_id" for v in s["categories"].values())
    out = temp_db.add_answers_batch([
        {"doc_id": 1, "selected": "A", "correct": True, "ms": 1000},
    ], s["session_id"])
    rep = out["report"]
    assert rep["legacy"] is True and "历史记录有限" in rep["note"]
    g = {x["key"]: x for x in rep["groups"]}
    assert g["missing_id"]["ok"] == 1 and g["missing_id"]["judged"] == 1
    # 换库/卷名重命名：留卷快照按 qid 重新关联到新卷名，缺失 qid 可见
    assert temp_db.reserve_exam(EXAM_A)["ok"]
    conn = temp_db.connect()
    conn.execute("UPDATE documents SET exam=? WHERE exam=?", ("2027新卷名", EXAM_A))
    conn.commit()
    conn.close()
    item = temp_db.list_reservations()["items"][0]
    assert item["status"] == "relinked" and item["current_exam"] == "2027新卷名"
    assert item["matched_qids"] == 3 and item["missing_qids"] == []
    # 重新关联后，新卷名仍受保护
    assert temp_db.sequential_paper("判断推理", n=10) == []
    assert temp_db.reservation_preview("2027新卷名")["reserved_excluded"] == 3


# ---------------- T15：空答 / 超时自动交卷 ----------------

def test_t15_empty_batch_settles_blank_and_releases(client, seeded):
    assert seeded.reserve_exam(EXAM_A)["ok"]
    resv = seeded.list_reservations()["items"][0]
    s = seeded.open_exam_session(
        EXAM_A, [1, 2, 3], title=EXAM_A,
        reservation={"res_id": resv["res_id"], "exam": EXAM_A, "version": 1})
    out = client.post("/api/answer/batch", json={
        "session_id": s["session_id"], "items": [],
    }).json()
    assert out["ok"] and out["report"] is not None
    rep = out["report"]
    assert rep["overall"]["blank"] == 3 and rep["overall"]["judged"] == 0
    assert rep["overall"]["rate"] is None and rep["empty_text"] == "暂无可判分记录"
    assert out["reservation_released"] is True
    assert seeded.list_reservations()["items"] == []
    # 重试同一空交卷仍幂等
    out2 = client.post("/api/answer/batch", json={
        "session_id": s["session_id"], "items": [],
    }).json()
    assert out2["replayed"] is True and out2["report"]["overall"]["blank"] == 3


# ---------------- 接口：留卷管理 / 预览 / 开卷快照 ----------------

def test_reservation_api_management_and_session_open(client, seeded):
    p = client.post("/api/exam-reservations/preview", json={"exam": EXAM_A}).json()
    assert p["ok"] and p["reserved_self"] is None
    r = client.post("/api/exam-reservations", json={
        "action": "reserve", "exam": EXAM_A,
    }).json()
    assert r["ok"] and r["created"]
    listed = client.get("/api/exam-reservations").json()
    assert listed["total"] == 1 and listed["items"][0]["exam"] == EXAM_A
    # 开卷快照 + 查询
    so = client.post("/api/exam-session/open", json={
        "exam": EXAM_A, "ids": [1, 2, 3], "title": EXAM_A,
        "reservation": {"res_id": listed["items"][0]["res_id"],
                        "exam": EXAM_A, "version": 1},
    }).json()
    assert so["ok"] and so["session_id"]
    got = client.get("/api/exam-session/" + so["session_id"]).json()
    assert got["session_id"] == so["session_id"] and got["status"] == "open"
    # 解除需要正确版本
    bad = client.post("/api/exam-reservations", json={
        "action": "release", "exam": EXAM_A, "version": 9,
    }).json()
    assert bad["ok"] is False and bad["code"] == "stale"
    ok = client.post("/api/exam-reservations", json={
        "action": "release", "exam": EXAM_A, "version": 1,
    }).json()
    assert ok["ok"] and ok["released"] is True

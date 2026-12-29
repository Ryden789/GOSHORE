"""EXAM-P2-001 扩展专题计算与年度卷目测试（C07-C11）。

覆盖五个专题逐题复算、示例库自查、缺配比年度标注、考区与层级选卷、
卷目登记与配置版本恢复。
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app import db, exam_targets, local_topics, topics_service
from app.main import app

CALC_EXPECT = {
    "grassland": "78%",
    "cold_chain": "1 吨",
    "new_energy": "下降 4 个百分点",
    "port_service": "21 分钟",
    "public_service": "85%",
}


def test_asset_v2_shape():
    info = local_topics.validate_asset()
    assert info["ok"] and info["version"] == "v2.0"
    assert info["topics"] == 8 and info["calc"] == 5
    assert info["tasks"] >= 17


def test_c07_five_topics_recompute():
    """C07：五个专题逐题复算得到 78%、1 吨、4 个百分点、21 分钟、85%。"""
    topics = {t["id"]: t for t in local_topics.list_topics()}
    for tid, display in CALC_EXPECT.items():
        calc = local_topics.recompute_calc(topics[tid]["calc"][0])
        assert calc["ok"], (tid, calc.get("reason"))
        assert calc["display"] == display, (tid, calc["display"])
        assert calc["steps"]
    grass = local_topics.recompute_calc(topics["grassland"]["calc"][0])
    assert grass["extras"]["naive_avg"] == 80
    cold = local_topics.recompute_calc(topics["cold_chain"]["calc"][0])
    assert cold["extras"]["rate_diff_pp"] == 2
    assert cold["extras"]["amount_drop_pct"] == 25
    energy = local_topics.recompute_calc(topics["new_energy"]["calc"][0])
    assert energy["extras"]["a_pct"] == 60 and energy["extras"]["b_pct"] == 56
    port = local_topics.recompute_calc(topics["port_service"]["calc"][0])
    assert port["extras"]["drop_pct"] == 30
    public = local_topics.recompute_calc(topics["public_service"]["calc"][0])
    assert int(public["extras"]["covered"]) == 170
    assert int(public["extras"]["uncovered"]) == 30


def test_c07_calc_guard_rejects_wrong_expect():
    """期望值与重算不一致必须在加载期报错，不能带病发布。"""
    item = {
        "id": "bad-1", "kind": "weighted_rate",
        "question": "存活率",
        "inputs": {"parts": [{"count": 20000, "rate": 0.9},
                             {"count": 30000, "rate": 0.7}]},
        "steps": ["复算"],
        "expect": {"value": 80, "text": "合计存活率 80%"},
    }
    with pytest.raises(local_topics.LocalTopicError):
        local_topics._validate_calc(item, "demo")


def test_c11_sample_check_and_detail(temp_db):
    """C11：空库/示例库下三个首批专题、离线清单与配图可用性可复核。"""
    res = topics_service.sample_check()
    assert res["ok"] and res["topics"] == 8
    assert [p["id"] for p in res["pilot"]] == ["rural_waste", "farmland", "tourism"]
    assert res["offline_items"] > 0
    assert "配图" in res["images"]["note"] and res["images"]["required"] == 0
    assert "空" in res["empty_hint"] or "题库为空" in res["empty_hint"]
    detail = topics_service.topic_detail("new_energy")
    assert detail and detail["topic"]["calc"][0]["ok"]
    assert detail["topic"]["interview"]["question"]
    assert topics_service.topic_detail("nope") is None


def test_c08_missing_ratio_year_is_marked():
    """C08：切到缺配比年度 → 标出待核字段与实际样本年。"""
    opts = {o["year"]: o for o in exam_targets.year_options("guokao", "city")}
    assert "2027" in opts and "2026" in opts
    y27 = opts["2027"]
    assert y27["status"] == "partial" and y27["status_label"] == "部分待核"
    assert "题量" in y27["unverified_fields"]
    assert y27["sample_year"] == "2026" and not y27["has_template"]
    assert opts["2026"]["status"] == "verified" and opts["2026"]["has_template"]

    pv = exam_targets.paper_preview("guokao", "city", "2027")
    assert pv["ok"] and pv["verified"] is False
    assert pv["actual_year"] == "2026" and pv["sample_year"] == "2026"
    assert "题量" in pv["unverified_fields"]
    assert "2026" in pv["note"]

    ok = exam_targets.paper_preview("guokao", "city", "2026")
    assert ok["verified"] is True and ok["unverified_fields"] == []

    unknown = exam_targets.year_status("neimenggu", "2030")
    assert unknown["status"] == "pending"
    assert "题量" in unknown["unverified_fields"]


def test_c09_region_and_paper_by_level():
    """C09：国考内蒙古考区不改变目标；区考申论按机关层级。"""
    gk = exam_targets.classify_exam("2027年国家公务员考试申论（地市级）内蒙古考区")
    assert gk["target"] == "guokao" and gk["paper"] == "city"
    assert gk["region"] == "neimenggu" and gk["region_label"]
    assert "国考" in gk["region_note"]
    assert exam_targets.exam_filter_match(
        "2026年国家公务员考试行测（副省级）内蒙古考区", target="guokao")

    league = exam_targets.classify_exam("2026年内蒙古公务员考试申论（盟市以上）")
    county = exam_targets.classify_exam("2026年内蒙古公务员考试申论（旗县以下）")
    assert league["target"] == county["target"] == "neimenggu"
    assert league["paper"] == "league" and county["paper"] == "county"
    assert not exam_targets.exam_filter_match(
        "2026年内蒙古公务员考试行测", target="guokao")


def test_c10_catalog_record_and_config_versions(temp_db):
    """C10：卷目登记（卷名缺口/原题位）与配置版本快照可恢复。"""
    rec = exam_targets.catalog_record("2024年内蒙古公务员考试申论（盟市以上）")
    assert rec["registered"] is True
    assert rec["missing"] and "卷名缺口" in rec["missing"][0]
    assert rec["original_order"] is False

    known = exam_targets.catalog_record("2026年国考申论（地市级）网友回忆版", count=100)
    assert known["registered"] is True and known["original_order"] is True
    assert known["source_version"] == "网友回忆版"

    vid = db.exam_config_version_save(
        {"exam_targets": {"primary": "guokao", "secondary": "",
                          "papers": {"guokao": "city"},
                          "years": {"guokao": "2027"},
                          "dates": {"guokao": "2027-06-01"},
                          "date_sources": {"guokao": "estimated"}}},
        "年度切换前快照")
    got = db.get_exam_config_version(vid["id"])
    assert got["payload"]["exam_targets"]["primary"] == "guokao"
    assert db.list_exam_config_versions()[0]["note"] == "年度切换前快照"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "goshor.db")
    monkeypatch.setattr(db, "CONTENT_DB_PATH", tmp_path / "content.db")
    monkeypatch.setattr(db, "USER_DB_PATH", tmp_path / "user.db")
    monkeypatch.setattr(db, "IS_MOBILE", False)
    conn = db.connect()
    db.init_db(conn)
    conn.execute(
        """INSERT INTO documents(id,path,kind,title,module,kaodian,data,search_text)
           VALUES(1,'p1','真题','增长量计算','资料分析','资料分析 / 增长量',?,?)""",
        (json.dumps({"options": [{"label": "A", "text": "x", "correct": True}]}),
         "增长量 计算"))
    conn.commit()
    conn.close()
    with TestClient(app) as c:
        yield c


def test_c08_api_year_options_and_template(client):
    r = client.get("/api/exam-year-options?target=guokao&paper=city")
    assert r.status_code == 200
    opts = {o["year"]: o for o in r.json()["items"]}
    assert opts["2027"]["sample_year"] == "2026"
    assert "题量" in opts["2027"]["unverified_fields"]

    pv = client.get("/api/exam-year-preview?target=guokao&paper=city&year=2027")
    assert pv.status_code == 200 and pv.json()["verified"] is False

    tpl = client.post("/api/exam-template", json={
        "target": "guokao", "paper": "city", "year": "2027"}).json()
    assert tpl["verified"] is False and tpl["sample_year"] == "2026"
    assert tpl["unverified_fields"]


def test_c10_api_config_version_restore(client):
    client.post("/api/settings", json={"exam_targets": {
        "primary": "guokao", "secondary": "",
        "papers": {"guokao": "city"}, "years": {"guokao": "2027"},
        "dates": {"guokao": "2027-06-01"}}})
    saved = client.post("/api/exam-config/versions", json={"note": "切换前"})
    assert saved.status_code == 200
    ver_id = saved.json()["version"]["id"]
    assert client.get("/api/exam-config/versions").json()["items"][0]["note"] == "切换前"

    client.post("/api/settings", json={"exam_targets": {
        "primary": "neimenggu", "secondary": "",
        "papers": {"neimenggu": "county"}, "years": {"neimenggu": "2026"},
        "dates": {"neimenggu": "2027-07-01"}}})
    assert client.get("/api/exam-targets").json()["current"]["primary"] == "neimenggu"

    back = client.post("/api/exam-config/versions", json={"restore": ver_id})
    assert back.status_code == 200 and back.json()["ok"]
    cur = client.get("/api/exam-targets").json()["current"]
    assert cur["primary"] == "guokao" and cur["papers"]["guokao"] == "city"
    assert client.post("/api/exam-config/versions",
                       json={"restore": 999999}).status_code == 404


def test_c11_api_sample_check(client):
    body = client.get("/api/topics/sample-check").json()
    assert body["ok"] and len(body["pilot"]) == 3
    detail = client.get("/api/topics/port_service").json()
    assert detail["topic"]["calc"][0]["display"] == "21 分钟"


# ---------------- 补全项：年度对照、招录规则、授权范围、纠错记录、点评写分 ----------------

def test_year_rule_registry_and_diff():
    """招录规则登记（机关/职位类别/适用范围）与年度变更对照表。"""
    st = exam_targets.year_status("guokao", "2026")
    rule = st["rule"]
    assert rule["agency"] == "国家公务员局"
    assert any("行政执法类" in x for x in rule["position_types"])
    assert "内蒙古" in rule["scope"]
    assert rule["source"] and rule["year"] == "2026"

    diff = exam_targets.year_diff("guokao", "2026", "2027")
    assert diff["target"] == "guokao" and diff["old"] == "2026" and diff["new"] == "2027"
    by_field = {x["field"]: x for x in diff["items"]}
    assert by_field["status_label"]["before"] == "已核对"
    assert by_field["status_label"]["after"] == "部分待核"
    assert by_field["unverified_fields"]["changed"] is True
    assert "题量" in by_field["unverified_fields"]["after"]
    assert by_field["rule.agency"]["changed"] is False
    assert diff["changed_count"] >= 3

    api = TestClient(app).get(
        "/api/exam-year-diff?target=guokao&old=2026&new=2027").json()
    assert api["changed_count"] == diff["changed_count"]


def test_topic_authorization_required():
    """地方专题必须登记授权范围，缺失时加载校验失败。"""
    topics = {t["id"]: t for t in local_topics.list_topics()}
    for t in topics.values():
        assert t["source"].get("authorization")
    assert "授权" in local_topics.public_topic(
        local_topics.load_asset()["topics"][0])["source"]["authorization"]

    import copy
    bad = copy.deepcopy(local_topics.load_asset()["topics"][0])
    bad["source"].pop("authorization", None)
    with pytest.raises(local_topics.LocalTopicError):
        local_topics._validate_topic(bad)


def test_content_corrections_db_and_api(client):
    """纠错记录：旧结论/新依据/影响题目/处理日期，未提醒→已提醒。"""
    r = client.post("/api/content-corrections", json={
        "old_conclusion": "草原专题合计存活率按 80% 记",
        "new_basis": "按存活株数加权 3.9÷5=78%",
        "affected": ["grass-A", "grass-calc-1"],
        "target_type": "topic", "target_id": "grassland",
        "action_date": "2026-12-29", "note": "已重算并复核"})
    assert r.status_code == 200
    item = r.json()["item"]
    assert item["status"] == "pending" and item["affected"] == ["grass-A", "grass-calc-1"]

    listed = client.get("/api/content-corrections?pending=1").json()
    assert listed["pending"] == 1 and listed["items"][0]["id"] == item["id"]

    ack = client.post(f"/api/content-corrections/{item['id']}/ack")
    assert ack.status_code == 200 and ack.json()["item"]["status"] == "notified"
    assert client.get("/api/content-corrections?pending=1").json()["pending"] == 0
    assert client.post("/api/content-corrections/999999/ack").status_code == 404
    assert client.post("/api/content-corrections", json={
        "old_conclusion": "", "new_basis": "x"}).status_code == 400


def test_grade_api_writes_session_round(client, monkeypatch):
    """批改入口带会话标识与轮次时，结果直接写回该轮（无需再调 /score）。"""
    from app import ai

    payload = {
        "content": 80, "logic": 80, "express": 80,
        "summary": "结构清楚", "highlights": ["分点清晰"],
        "problems": ["缺少反馈时间"], "suggestions": ["补上可兑现的反馈时间"],
        "model_answer": "示范作答",
    }

    async def fake(messages, temperature=0.3):
        yield "delta", json.dumps(payload, ensure_ascii=False)

    monkeypatch.setattr(ai, "stream_chat_with_temp", fake)

    st = client.post("/api/interview/session",
                     json={"scenario": "gk_general"}).json()
    sid = st["session"]["sid"]
    r = client.post(f"/api/interview/session/{sid}/answer", json={
        "round_no": 0, "answer": "今晚先要数据，再选条件相近的试点对照。",
        "submit_key": "t1"})
    assert r.status_code == 200
    g = client.post("/api/interview/grade", json={
        "category": "综合分析", "question": st["current"]["question"],
        "answer": "今晚先要数据，再选条件相近的试点对照。",
        "sid": sid, "round_no": 0, "kind": "answer", "attempt": 1})
    assert g.status_code == 200 and '"type": "result"' in g.text
    got = client.get(f"/api/interview/session/{sid}").json()
    assert got["rounds"][0]["grade_status"] == "graded"
    assert got["rounds"][0]["total_score"] == 80.0
    assert got["rounds"][0]["comment"] == "结构清楚"

    # 降级接口：点评失败时给出预置追问与自评清单
    h = client.get(f"/api/interview/session/{sid}/hints").json()
    assert h["ok"] and h["self_check"] and h["preset_followups"]

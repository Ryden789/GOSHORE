"""EXAM-P1-001 第一批：地方专题、证据定位与失分追溯（A01-A09）。"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import config, db, local_topics, topics_service
from app.main import app

ROOT = Path(__file__).resolve().parent.parent
ASSET = ROOT / "data" / "local_topics" / "topics.json"

E_ORIGINAL = ("下周起试行四周。请于周一 18 时前在小程序报量。"
              "周二到村务栏查看清运时间地点，漏收请找嘎查联络员登记，车队核实后答复。")
E_REVISED = ("下周起试行四周。请于周一 18 时前在小程序报量，操作不便可请嘎查联络员代报。"
             "周二到村务栏查看清运时间地点，漏收请找嘎查联络员登记，车队核实后答复。")


@pytest.fixture()
def client(tmp_path, monkeypatch, temp_db):
    monkeypatch.setattr(config, "SETTINGS_PATH", tmp_path / "settings.json")
    import app.main as main_mod
    monkeypatch.setattr(main_mod, "SETTINGS_PATH", tmp_path / "settings.json")
    with TestClient(app) as c:
        yield c


def _ref(task_id: str) -> str:
    _topic, task = local_topics.get_task(task_id)
    assert task
    return task["reference_answer"]


# ---------------- 资产校验：独立原创目录、分项满分、证据可定位 ----------------

def test_asset_validation_and_original_isolation():
    info = local_topics.validate_asset()
    assert info["ok"] and info["source_type"] == "original_simulation"
    # EXAM-P2-001：在三个首批专题上接续五个扩展专题（v2.0）
    assert info["topics"] == 8 and info["tasks"] == 17 and info["items"] == 68
    topics = local_topics.list_topics()
    ids = {t["id"] for t in topics}
    assert {"rural_waste", "farmland", "tourism"} <= ids
    assert {"grassland", "cold_chain", "new_energy", "port_service",
            "public_service"} <= ids
    for topic in topics:
        assert topic["source"]["source_type"] == "original_simulation"
        assert "官方" not in topic["source"]["title"]
        for task in topic["tasks"]:
            snap = local_topics.build_snapshot(topic, task)
            out = local_topics.evaluate_snapshot(snap, task["reference_answer"])
            assert out["score"] == 10.0, task["id"]
            assert out["total"] == 10.0
            assert len(task["items"]) == 4
    # 独立目录，不在真题库目录中
    assert (ROOT / "data" / "local_topics" / "topics.json").exists()
    assert not (ROOT / "data" / "real_exams" / "local_topics").exists()
    # 非法清单必须被校验器拦截：分项合计不足 10
    bad = json.loads(ASSET.read_text(encoding="utf-8"))
    bad["topics"][0]["tasks"][0]["items"][0]["full"] = 1
    tmp = ASSET.parent / "_bad_topics.json"
    try:
        tmp.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
        local_topics.clear_cache()
        with pytest.raises(local_topics.LocalTopicError):
            local_topics._load_asset_from(str(tmp))
    finally:
        tmp.unlink(missing_ok=True)
        local_topics.clear_cache()


# ---------------- A01：两卷角色草稿独立、内容与光标恢复 ----------------

def test_a01_two_roles_drafts_restore_with_cursor_and_sort(temp_db):
    settings = {"exam_targets": {
        "primary": "guokao", "secondary": "neimenggu",
        "papers": {"guokao": "city", "neimenggu": "county"}}}
    detail = topics_service.topic_detail("rural_waste", settings)
    tasks = detail["topic"]["tasks"]
    assert [t["id"] for t in tasks[:2]] == ["waste-B", "waste-E"]
    r1 = topics_service.save_draft({
        "task_id": "waste-B", "content": "国考地市半篇草稿",
        "cursor_pos": 4, "selected_paragraph": "p2",
        "panel": "answer", "scroll": {"material": 180, "answer": 42}})
    r2 = topics_service.save_draft({
        "task_id": "waste-E", "content": "区考旗县半篇草稿",
        "cursor_pos": 3, "selected_paragraph": "p3",
        "panel": "material", "scroll": {"material": 320}})
    assert r1["ok"] and r2["ok"]
    # 模拟重启：重新读取
    g1 = topics_service.get_draft("waste-B")["draft"]
    g2 = topics_service.get_draft("waste-E")["draft"]
    assert g1["content"] == "国考地市半篇草稿" and g1["cursor_pos"] == 4
    assert g1["selected_paragraph"] == "p2" and g1["scroll"]["material"] == 180
    assert g2["content"] == "区考旗县半篇草稿" and g2["cursor_pos"] == 3
    assert g2["selected_paragraph"] == "p3" and g2["panel"] == "material"
    # 接口读写同构
    out = topics_service.topic_detail("rural_waste", settings)
    tmap = {t["id"]: t for t in out["topic"]["tasks"]}
    assert tmap["waste-B"]["draft"]["content"] == "国考地市半篇草稿"
    assert tmap["waste-E"]["draft"]["content"] == "区考旗县半篇草稿"


# ---------------- A02：同材料五问各自清单，满分各 10 ----------------

def test_a02_five_tasks_own_checklists_full_10(temp_db):
    topic, _ = local_topics.get_task("waste-A")
    assert len(topic["tasks"]) == 5
    for task in topic["tasks"]:
        out = topics_service.grade_topic({
            "task_id": task["id"], "answer": task["reference_answer"],
            "submission_id": f"a02-{task['id']}"})
        assert out["ok"], out
        assert out["score"] == 10.0 and out["total"] == 10.0
        assert out["task_id"] == task["id"]
        assert out["checklist_version"] == 1
        assert out["source_label"] == "原创清单 v1"
        assert len(out["items"]) == 4
        assert sum(i["full"] for i in out["items"]) == 10.0
        assert out["task_snapshot"]["question"] == task["question"]
        assert out["reference_answer"] == task["reference_answer"]


# ---------------- A03：E 题原答 7，补代报后修订 8.5，原答保留 ----------------

def test_a03_e_original_7_revision_8_5_preserves_original(temp_db):
    r1 = topics_service.grade_topic({
        "task_id": "waste-E", "answer": E_ORIGINAL,
        "submission_id": "a03-orig"})
    assert r1["ok"] and r1["score"] == 7.0
    imap = {i["item_id"]: i for i in r1["items"]}
    assert imap["E2"]["status"] == "部分命中" and imap["E2"]["score"] == 1.5
    assert imap["E3"]["status"] == "部分命中" and imap["E3"]["score"] == 1.5
    # 仅补“代报”渠道 → 只复核 E2
    r2 = topics_service.grade_topic({
        "task_id": "waste-E", "answer": E_REVISED,
        "submission_id": "a03-rev", "parent_submission_id": "a03-orig",
        "revised_item_id": "E2"})
    assert r2["ok"] and r2["score"] == 8.5
    assert r2["review_scope"] == "item" and r2["revised_item_id"] == "E2"
    assert r2["parent_submission_id"] == "a03-orig"
    imap2 = {i["item_id"]: i for i in r2["items"]}
    assert imap2["E2"]["status"] == "命中" and imap2["E2"]["score"] == 3.0
    assert imap2["E3"]["score"] == 1.5       # 未修改项沿用原判，不重复计分
    # 原首答保留不变
    orig = topics_service.grade_detail(r1["grade_id"])
    assert orig["score"] == 7.0 and orig["answer"] == E_ORIGINAL
    assert orig["parent_submission_id"] == ""
    # 失分事件：原批改记 E2/E3，补写只可能记被复核项（E2 已命中，不记）
    conn = temp_db.connect()
    ev1 = conn.execute(
        "SELECT point_id, status FROM essay_weak_events WHERE grade_id=? ORDER BY point_id",
        (r1["grade_id"],)).fetchall()
    ev2 = conn.execute(
        "SELECT point_id FROM essay_weak_events WHERE grade_id=?",
        (r2["grade_id"],)).fetchall()
    conn.close()
    assert [(r["point_id"], r["status"]) for r in ev1] == [
        ("E2", "部分命中"), ("E3", "部分命中")]
    assert ev2 == []


# ---------------- A04：材料外引文显示待核、保留原文并可修订 ----------------

def test_a04_out_of_material_quote_pending_and_revisable(temp_db):
    verify = topics_service.verify_evidence({
        "task_id": "waste-E", "quote": "材料里没有出现的引文：清运车每天两次"})
    assert verify["ok"] and verify["located"] is False and verify["status"] == "待核"
    assert "无法定位" in verify["reason"]
    # 清单正常引文可定位
    okv = topics_service.verify_evidence({
        "task_id": "waste-E", "quote": "每周一 18 时前，牧户可以在小程序上报量"})
    assert okv["located"] is True and okv["paragraph_id"] == "p3"
    # 模型引文材料外 → E2 待核，不按零分吞掉
    r1 = topics_service.grade_topic({
        "task_id": "waste-E", "answer": E_ORIGINAL,
        "submission_id": "a04-pending",
        "evidence_quotes": {"E2": "模型编造的引文：所有牧户每天上报"}})
    assert r1["ok"]
    imap = {i["item_id"]: i for i in r1["items"]}
    assert imap["E2"]["status"] == "待核" and imap["E2"]["pending"] is True
    assert imap["E2"]["evidence"]["located"] is False
    assert imap["E2"]["proposed_quote"] == "模型编造的引文：所有牧户每天上报"
    assert "待核" in r1["score_display"] and r1["pending_full"] == 3.0
    # 待核项不计入已核分：2 + 1.5 + 2 = 5.5
    assert r1["score"] == 5.5
    # 修订：只复核 E2，不再带错误引文 → 按清单核到 3 分
    r2 = topics_service.grade_topic({
        "task_id": "waste-E", "answer": E_ORIGINAL,
        "submission_id": "a04-fixed", "parent_submission_id": "a04-pending",
        "revised_item_id": "E2"})
    assert r2["score"] == 7.0 and r2["pending_full"] == 0.0
    assert {i["item_id"]: i for i in r2["items"]}["E2"]["status"] == "部分命中"


# ---------------- A05：双击提交/断网重试幂等 ----------------

def test_a05_double_submit_and_retry_idempotent(client, temp_db):
    body = {"task_id": "waste-E", "answer": E_ORIGINAL,
            "submission_id": "a05-click-1"}
    r1 = client.post("/api/topics/grade", json=body).json()
    r2 = client.post("/api/topics/grade", json=body).json()
    assert r1["ok"] and r2["ok"]
    assert r2["replayed"] is True
    assert r2["grade_id"] == r1["grade_id"]
    assert r2["score"] == r1["score"]
    conn = temp_db.connect()
    n_grades = conn.execute(
        "SELECT COUNT(*) c FROM essay_grades WHERE submission_id=?",
        ("a05-click-1",)).fetchone()["c"]
    n_events = conn.execute(
        "SELECT COUNT(*) c FROM essay_weak_events WHERE grade_id=?",
        (r1["grade_id"],)).fetchone()["c"]
    n_subs = conn.execute(
        "SELECT COUNT(*) c FROM topic_submissions WHERE submission_id=?",
        ("a05-click-1",)).fetchone()["c"]
    conn.close()
    assert n_grades == 1 and n_subs == 1 and n_events == 2


# ---------------- A06：清单更新后旧批改按快照回放 ----------------

def test_a06_old_grade_replays_snapshot_after_asset_update(tmp_path, monkeypatch, temp_db):
    asset_dir = tmp_path / "local_topics"
    asset_dir.mkdir()
    shutil.copy2(ASSET, asset_dir / "topics.json")
    monkeypatch.setenv("GOSHORE_LOCAL_TOPIC_DIR", str(asset_dir))
    local_topics.clear_cache()
    try:
        r1 = topics_service.grade_topic({
            "task_id": "waste-E", "answer": E_ORIGINAL,
            "submission_id": "a06-v1"})
        assert r1["checklist_version"] == 1
        assert r1["task_snapshot"]["question"].startswith("以苏木工作人员身份")
        # 资产升级：问题、清单项名与版本变化
        data = json.loads((asset_dir / "topics.json").read_text(encoding="utf-8"))
        task = next(t for t in data["topics"][0]["tasks"] if t["id"] == "waste-E")
        task["checklist_version"] = 2
        task["question"] = "升级后的新问题：请写通知。"
        task["items"][0]["name"] = "新版试行期限"
        (asset_dir / "topics.json").write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8")
        local_topics.clear_cache()
        # 旧批改详情按快照回放旧问题、旧清单版本与旧项名
        old = topics_service.grade_detail(r1["grade_id"])
        assert old["checklist_version"] == 1
        assert old["task_snapshot"]["question"].startswith("以苏木工作人员身份")
        assert old["items"][0]["name"] == "试行时间和周期"
        # 新提交使用新版
        r2 = topics_service.grade_topic({
            "task_id": "waste-E", "answer": E_ORIGINAL,
            "submission_id": "a06-v2"})
        assert r2["checklist_version"] == 2
        assert r2["task_snapshot"]["question"].startswith("升级后的新问题")
        assert r2["items"][0]["name"] == "新版试行期限"
    finally:
        monkeypatch.delenv("GOSHORE_LOCAL_TOPIC_DIR", raising=False)
        local_topics.clear_cache()


# ---------------- A07：离线清单自评可提交、回看，来源明确 ----------------

def test_a07_offline_self_eval_source_and_replay(temp_db):
    out = topics_service.grade_topic({
        "task_id": "waste-E", "answer": E_ORIGINAL,
        "submission_id": "a07-self", "mode": "self_eval",
        "self_items": {"E1": "命中", "E2": "部分命中", "E3": "缺失", "E4": "命中"}})
    assert out["ok"]
    assert out["source"] == "self_eval" and out["source_label"] == "离线清单自评"
    assert out["score"] == 5.5 and out["total"] == 10.0
    detail = topics_service.grade_detail(out["grade_id"])
    assert detail["source_label"] == "离线清单自评"
    assert {i["item_id"]: i["status"] for i in detail["items"]} == {
        "E1": "命中", "E2": "部分命中", "E3": "缺失", "E4": "命中"}


# ---------------- A08：两个账号同任务隔离 + 备份恢复 ----------------

def test_a08_two_accounts_isolated_and_backup_restore(mobile_db, tmp_path):
    users_dir = mobile_db.DB_PATH.parent / "users"
    # 账号 1
    mobile_db.set_user(1)
    topics_service.save_draft({"task_id": "waste-E", "content": "账号一草稿", "cursor_pos": 3})
    g1 = topics_service.grade_topic({
        "task_id": "waste-E", "answer": E_ORIGINAL, "submission_id": "a08-u1"})
    assert g1["score"] == 7.0
    # 账号 2 同一任务、同一 submission_id 也各自独立
    mobile_db.set_user(2)
    topics_service.save_draft({"task_id": "waste-E", "content": "账号二草稿", "cursor_pos": 2})
    g2 = topics_service.grade_topic({
        "task_id": "waste-E", "answer": E_REVISED, "submission_id": "a08-u1"})
    assert g2["score"] == 8.5
    assert g2["answer"] == E_REVISED and g1["answer"] == E_ORIGINAL
    assert topics_service.get_draft("waste-E")["draft"]["content"] == "账号二草稿"
    assert len(topics_service.topic_history(task_id="waste-E")["items"]) == 1
    # 备份个人库目录
    backup = tmp_path / "backup_users"
    shutil.copytree(users_dir, backup)
    # 改动后恢复
    topics_service.save_draft({"task_id": "waste-E", "content": "被改坏", "cursor_pos": 1})
    mobile_db.set_user(1)
    topics_service.save_draft({"task_id": "waste-E", "content": "也被改坏", "cursor_pos": 1})
    shutil.rmtree(users_dir)
    shutil.copytree(backup, users_dir)
    mobile_db.set_user(1)
    assert topics_service.get_draft("waste-E")["draft"]["content"] == "账号一草稿"
    assert topics_service.grade_detail(g1["grade_id"])["score"] == 7.0
    mobile_db.set_user(2)
    assert topics_service.get_draft("waste-E")["draft"]["content"] == "账号二草稿"
    assert topics_service.grade_detail(g2["grade_id"])["score"] == 8.5


# ---------------- A09：自由粘贴/个人参考/真题库入口来源保持 ----------------

def test_a09_legacy_sources_still_labelled(client, temp_db, monkeypatch):
    from app import ai

    async def fake(messages, temperature=0.2):
        yield "delta", "## 总分：9 / 15分\n自由粘贴批改结果"

    monkeypatch.setattr(ai, "stream_chat_with_temp", fake)
    # 来源显示口径
    assert topics_service.source_label("user") == "个人参考"
    assert topics_service.source_label("exam_bank") == "真题库采分点"
    assert topics_service.source_label("ai_generated") == "AI 自拟要点"
    # 自由粘贴 + 个人参考：走原有 /api/essay/grade 入口，来源保存为个人参考
    r = client.post("/api/essay/grade", json={
        "category": "sl_guina", "question": "旧题", "answer": "旧答",
        "reference": "个人参考要点", "total_score": 15})
    assert r.status_code == 200 and '"type": "fallback"' in r.text
    rows = db.list_essay_grades()
    assert rows and rows[0]["source"] == "user"
    gid = rows[0]["id"]
    assert topics_service.grade_detail(gid)["source_label"] == "个人参考"
    # 无参考时仍走 AI 自拟要点
    r2 = client.post("/api/essay/grade", json={
        "category": "sl_guina", "question": "旧题2", "answer": "旧答2",
        "total_score": 15})
    assert r2.status_code == 200
    rows2 = db.list_essay_grades()
    assert rows2[0]["source"] == "ai_generated"
    assert topics_service.grade_detail(rows2[0]["id"])["source_label"] == "AI 自拟要点"
    # 真题库命中仍走 resolve_grade_reference（不破坏既有优先级）
    from app.main import EssayGradeIn, resolve_grade_reference
    b = EssayGradeIn(category="sl_guina", question="旧题", answer="旧答",
                     reference="", total_score=15)
    _ref, origin, _hit = resolve_grade_reference(b)
    assert origin in ("exam_bank", "ai_generated")


# ---------------- 接口与失分详情追溯（D） ----------------

def test_topic_api_flow_and_weak_detail_trace(client, temp_db):
    assert client.get("/api/topics").json()["topics"]
    detail = client.get("/api/topics/rural_waste").json()
    assert detail["topic"]["material"]["id"] == "waste-m1"
    assert "reference_answer" not in detail["topic"]["tasks"][0]
    saved = client.post("/api/topics/drafts", json={
        "task_id": "waste-E", "content": "接口草稿", "cursor_pos": 2,
        "selected_paragraph": "p3", "scroll": {"material": 120}}).json()
    assert saved["ok"]
    got = client.get("/api/topics/drafts/waste-E").json()
    assert got["draft"]["content"] == "接口草稿"
    graded = client.post("/api/topics/grade", json={
        "task_id": "waste-E", "answer": E_ORIGINAL,
        "submission_id": "api-trace-1"}).json()
    assert graded["ok"] and graded["score"] == 7.0
    # 补写版本
    revised = client.post("/api/topics/grade", json={
        "task_id": "waste-E", "answer": E_REVISED,
        "submission_id": "api-trace-2",
        "parent_submission_id": "api-trace-1", "revised_item_id": "E2"}).json()
    assert revised["score"] == 8.5
    hist = client.get("/api/topics/history?task_id=waste-E").json()
    assert hist["total"] == 2
    # 失分队列：能力、原题、补写版本、新材料复测
    weak = client.get("/api/essay/weak?category=sl_yingyongwen").json()["items"]
    item = next(w for w in weak if w["point_name"] == "截止时间和双渠道")
    assert item["capability"] == "办理渠道"
    wd = client.get(f"/api/essay/weak/{item['id']}").json()
    assert wd["capability"] == "办理渠道"
    assert wd["occurrences"] and wd["occurrences"][0]["task_id"] == "waste-E"
    assert wd["occurrences"][0]["question"].startswith("以苏木工作人员身份")
    assert wd["occurrences"][0]["task_title"] == "牧户通知"
    assert len(wd["rewrite_versions"]) == 2
    assert wd["rewrite_versions"][0]["version"] == 1
    assert wd["rewrite_versions"][1]["parent_submission_id"] == "api-trace-1"
    assert wd["retest_tasks"] and all(t["topic_id"] != "rural_waste" for t in wd["retest_tasks"])

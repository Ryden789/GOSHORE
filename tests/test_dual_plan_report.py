"""EXAM-P1-002 双考日程、换题复测与分目标周报（B01-B12）测试。

运行：python -m pytest tests/test_dual_plan_report.py -q
"""
from __future__ import annotations

import datetime
import json
import time

import pytest
from fastapi.testclient import TestClient

from app import db, plan_service, planner
from app.main import app
from tests.conftest import seed_docs

START = datetime.date(2026, 12, 29)


def _settings(primary="guokao", secondary="neimenggu", dates=None, years=None):
    return {
        "exam_targets": {
            "primary": primary, "secondary": secondary,
            "papers": {"guokao": "city", "neimenggu": "county"},
            "years": years or {"guokao": "2026", "neimenggu": "2026"},
            "dates": dates if dates is not None else {},
        }
    }


def _radar(**rates):
    out = []
    for m in planner.BUDGET_MODULE_ORDER:
        out.append({"module": m, "rate": rates.get(m, 0.85), "n": 50})
    out.append({"module": "综应", "rate": rates.get("综应"), "n": 3})
    return out


# ---------------- B01 旧计划迁移 ----------------

def test_b01_legacy_plan_migration_preserves_fields(temp_db):
    conn = temp_db.connect()
    conn.execute(
        "INSERT INTO study_plan(day,module,n,done,kaodian) VALUES(?,?,?,?,?)",
        ("2026-12-29", "资料分析", 10, 1, "资料分析 / 比重变化"))
    conn.execute(
        "INSERT INTO study_plan(day,module,n,done,kaodian) VALUES(?,?,?,?,?)",
        ("2026-12-30", "言语理解", 15, 0, "言语理解 / 逻辑填空"))
    conn.commit()
    conn.close()

    tasks = temp_db.list_study_plan()
    assert len(tasks) == 2
    a = next(t for t in tasks if t["day"] == "2026-12-29")
    b = next(t for t in tasks if t["day"] == "2026-12-30")
    assert (a["module"], a["n"], a["kaodian"], a["done"]) == (
        "资料分析", 10, "资料分析 / 比重变化", 1)
    assert (b["module"], b["n"], b["kaodian"], b["done"]) == (
        "言语理解", 15, "言语理解 / 逻辑填空", 0)
    assert a["source"] == "legacy" and a["task_id"].startswith("legacy-")
    # 重复迁移幂等
    conn = temp_db.connect()
    temp_db._migrate_legacy_study_plan(conn)
    conn.commit()
    conn.close()
    assert len(temp_db.list_study_plan()) == 2
    # 旧字段视图兼容
    s = temp_db.study_plan_summary("2026-12-29")
    assert s["total"] == 25 and s["done"] == 10 and len(s["today"]) == 1


# ---------------- B02 同日双目标独立任务 ----------------

def test_b02_same_day_dual_target_tasks(temp_db):
    st = _settings(dates={"guokao": "2027-01-10", "neimenggu": "2027-02-10"})
    payload = {
        "daily_minutes": 45, "days": 1, "start_day": START.isoformat(),
        "common_tasks": [],
        "candidates": {
            "guokao": [{"module": "资料分析", "n": 5, "minutes": 20, "priority": 0,
                        "title": "国考资料"}],
            "neimenggu": [{"module": "资料分析", "n": 5, "minutes": 10, "priority": 0,
                           "title": "区考资料"}],
        },
        "idempotency_key": "b02",
    }
    res = plan_service.generate(payload, st, today=START)
    tasks = [t for t in res["tasks"] if t["day"] == START.isoformat()]
    assert len(tasks) == 2
    assert {tuple(t["targets"]) for t in tasks} == {("guokao",), ("neimenggu",)}
    assert all(t["module"] == "资料分析" for t in tasks)
    assert len({t["task_id"] for t in tasks}) == 2
    # 独立勾选互不影响
    t1, t2 = tasks
    assert temp_db.toggle_plan_task(t1["task_id"], True) is True
    got = {t["task_id"]: t for t in temp_db.list_study_plan()}
    assert got[t1["task_id"]]["done"] == 1
    assert got[t2["task_id"]]["done"] == 0


# ---------------- B03 重生成保留区考/已完成/锁定 ----------------

def test_b03_regenerate_keeps_other_done_locked_and_idempotent(temp_db):
    st = _settings(dates={"guokao": "2027-01-10", "neimenggu": "2027-02-10"})
    base = {
        "daily_minutes": 45, "days": 2, "start_day": START.isoformat(),
        "common_tasks": [],
        "candidates": {
            "guokao": [{"module": "资料分析", "n": 5, "minutes": 20, "priority": 0}],
            "neimenggu": [{"module": "言语理解", "n": 5, "minutes": 10, "priority": 0}],
        },
        "idempotency_key": "b03-1",
    }
    res1 = plan_service.generate(base, st, today=START)
    gk = [t for t in res1["tasks"] if t["targets"] == ["guokao"]]
    nm = [t for t in res1["tasks"] if t["targets"] == ["neimenggu"]]
    assert gk and nm
    # 国考一项已完成、一项手动锁定；区考任务保留
    temp_db.toggle_plan_task(gk[0]["task_id"], True)
    temp_db.update_plan_task(gk[1]["task_id"], locked=1, lock_reason="手动指定")
    kept_nm = nm[0]["task_id"]

    # 重生成国考：新幂等键
    payload = dict(base, replace_target="guokao", idempotency_key="b03-2")
    res2 = plan_service.generate(payload, st, today=START)
    by_id = {t["task_id"]: t for t in res2["tasks"]}
    assert gk[0]["task_id"] in by_id and by_id[gk[0]["task_id"]]["done"] == 1
    assert gk[1]["task_id"] in by_id and by_id[gk[1]["task_id"]]["locked"]
    assert kept_nm in by_id
    new_gk = [t for t in res2["tasks"]
              if t["targets"] == ["guokao"] and t["task_id"] not in
              {gk[0]["task_id"], gk[1]["task_id"]}]
    assert new_gk and all(t["generation_id"] == res2["generation_id"] for t in new_gk)
    # 重复同一幂等键 → 返回同一份计划
    res3 = plan_service.generate(payload, st, today=START)
    assert res3["replayed"] is True
    assert res3["generation_id"] == res2["generation_id"]
    assert len(res3["tasks"]) == len(res2["tasks"])


# ---------------- B04 45 分钟样例 ----------------

def test_b04_sample_45_minutes_coverage():
    res = planner.build_budget_plan(
        START, 1, 45, ["guokao", "neimenggu"],
        common_tasks=[
            {"module": "错题复习", "n": 2, "minutes": 6, "kind": "review"},
            {"module": "资料分析", "n": 5, "minutes": 9, "kind": "retest"},
        ],
        candidates_by_target={
            "guokao": [{"module": "申论", "n": 1, "minutes": 20,
                        "kind": "essay", "title": "贯彻执行任务分工提纲"}],
            "neimenggu": [{"module": "申论", "n": 1, "minutes": 10,
                           "kind": "essay", "title": "农田报修通知"}],
        })
    day = res["days"][0]
    assert day["budget"] == 45
    assert day["common_minutes"] == 15
    assert day["coverage"]["guokao"] == 35
    assert day["coverage"]["neimenggu"] == 25
    assert day["coverage"]["total"] == 45
    assert len(day["tasks"]) == 4
    common = [t for t in day["tasks"] if t.get("common")]
    assert len(common) == 2 and sum(t["minutes"] for t in common) == 15


def test_b04_service_generate_reports_coverage(temp_db):
    st = _settings(dates={"guokao": "2027-01-10", "neimenggu": "2027-02-10"})
    payload = {
        "daily_minutes": 45, "days": 1, "start_day": START.isoformat(),
        "common_tasks": [
            {"module": "错题复习", "n": 2, "minutes": 6, "kind": "review"},
            {"module": "资料分析", "n": 5, "minutes": 9, "kind": "retest"},
        ],
        "candidates": {
            "guokao": [{"module": "申论", "n": 1, "minutes": 20, "kind": "essay"}],
            "neimenggu": [{"module": "申论", "n": 1, "minutes": 10, "kind": "essay"}],
        },
        "idempotency_key": "b04",
    }
    res = plan_service.generate(payload, st, today=START)
    cov = res["days"][0]["coverage"]
    assert cov == {"guokao": 35, "neimenggu": 25, "total": 45}


# ---------------- B05 材料组整体顺延 ----------------

def test_b05_material_group_deferred_when_budget_short():
    out = planner.schedule_target([
        {"module": "资料分析", "n": 5, "minutes": 9, "material_group": "fp-1",
         "title": "比重变化材料组"},
    ], 6)
    assert out["scheduled"] == []
    assert len(out["deferred"]) == 1
    assert "材料组需 9 分钟，剩余 6 分钟，整体顺延" in out["deferred"][0]["defer_reason"]
    assert out["remaining"] == 6 and out["gap"]["minutes"] == 6
    # 预算足够时整组排入
    ok = planner.schedule_target([
        {"module": "资料分析", "n": 5, "minutes": 9, "material_group": "fp-1"},
    ], 9)
    assert len(ok["scheduled"]) == 1 and not ok["deferred"] and ok["gap"] is None


# ---------------- B06 未知日期滚动 / 冲突 / 过期归档 ----------------

def test_b06_rolling_conflict_and_archive(temp_db):
    # 1) 日期未知 → 滚动安排，无模考
    st_roll = _settings(dates={"guokao": "", "neimenggu": ""})
    res = plan_service.generate({
        "daily_minutes": 45, "days": 3, "start_day": START.isoformat(),
        "common_tasks": [],
        "candidates": {
            "guokao": [{"module": "资料分析", "n": 5, "minutes": 20}],
            "neimenggu": [{"module": "言语理解", "n": 5, "minutes": 10}],
        },
        "idempotency_key": "b06-roll",
    }, st_roll, today=START)
    assert set(res["rolling"]) == {"guokao", "neimenggu"}
    assert len({t["day"] for t in res["tasks"]}) == 3
    assert all(t["kind"] != "mock" for t in res["tasks"])

    # 2) 两考同日冲突：只保留主攻一场模考，列出选项
    st_conf = _settings(dates={"guokao": "2026-12-31", "neimenggu": "2026-12-31"})
    res2 = plan_service.generate({
        "daily_minutes": 300, "days": 3, "start_day": START.isoformat(),
        "common_tasks": [], "mock_enabled": True,
        "candidates": {
            "guokao": [{"module": "资料分析", "n": 5, "minutes": 20}],
            "neimenggu": [{"module": "言语理解", "n": 5, "minutes": 10}],
        },
        "idempotency_key": "b06-conf",
    }, st_conf, today=START)
    assert res2["conflicts"]
    assert res2["conflicts"][0]["options"] == [
        "keep_primary", "keep_secondary", "reschedule_secondary"]
    mocks = [t for t in res2["tasks"] if t["kind"] == "mock"]
    assert len(mocks) == 1 and mocks[0]["targets"] == ["guokao"]

    # 3) 目标过期归档：不生成新任务，旧任务归档
    st_exp = _settings(dates={"guokao": "2026-12-01", "neimenggu": "2027-02-10"})
    temp_db.insert_plan_tasks([{
        "task_id": "old-gk", "day": "2026-12-05", "module": "资料分析",
        "n": 5, "minutes": 20, "target_key": "guokao", "targets": ["guokao"],
    }], "gen-old")
    res3 = plan_service.generate({
        "daily_minutes": 45, "days": 2, "start_day": START.isoformat(),
        "common_tasks": [],
        "candidates": {
            "guokao": [{"module": "资料分析", "n": 5, "minutes": 20}],
            "neimenggu": [{"module": "言语理解", "n": 5, "minutes": 10}],
        },
        "idempotency_key": "b06-exp",
    }, st_exp, today=START)
    assert any(a["target"] == "guokao" for a in res3["archived"])
    new_tasks = [t for t in res3["tasks"]
                 if t.get("generation_id") == res3["generation_id"]]
    assert new_tasks and all("guokao" not in (t.get("targets") or [])
                             for t in new_tasks)
    old = temp_db.get_plan_task("old-gk")
    assert old["status"] == "archived" and old["archived_at"] > 0


# ---------------- B07 留卷保护零误出 ----------------

def test_b07_protected_materials_never_leak(temp_db):
    conn = temp_db.connect()
    seed_docs(conn, [
        {"title": "原题", "module": "资料分析", "kaodian": "资料分析 / 比重变化",
         "difficulty": "mid", "exam": "卷O"},
        {"title": "保护新题1", "module": "资料分析", "kaodian": "资料分析 / 比重变化",
         "difficulty": "mid", "exam": "卷A"},
        {"title": "保护新题2", "module": "资料分析", "kaodian": "资料分析 / 比重变化",
         "difficulty": "mid", "exam": "卷A"},
        {"title": "普通题", "module": "资料分析", "kaodian": "资料分析 / 比重变化",
         "difficulty": "mid", "exam": "卷B"},
        {"title": "缺题号题", "module": "资料分析", "kaodian": "资料分析 / 比重变化",
         "difficulty": "mid", "exam": "卷B"},
    ])
    for i in range(1, 6):
        conn.execute(
            "UPDATE documents SET qid=?, material_fp=?, exam=? WHERE id=?",
            ("" if i == 5 else f"q{i}",
             "fp-protect" if i in (2, 3) else f"fp-{i}",
             "卷A" if i in (2, 3) else ("卷O" if i == 1 else "卷B"), i))
    conn.commit()
    conn.close()
    assert temp_db.reserve_exam("卷A")["ok"]
    res = plan_service.retest_candidates(
        origin_doc_id=1, target="", kaodian="资料分析 / 比重变化")
    cand_ids = {c["doc_id"] for c in res["candidates"]}
    ord_ids = {c["doc_id"] for c in res["ordinary_training"]}
    assert not ({2, 3} & cand_ids) and not ({2, 3} & ord_ids)
    assert res["protected_excluded"] == 2
    assert res["excluded"]["protected"] == 2
    # 可用普通题进候选；缺题号题单列普通训练
    assert 4 in cand_ids
    assert ord_ids and 5 in ord_ids
    # 受保护题不出现在候选的题面信息里
    blob = json.dumps(res, ensure_ascii=False)
    assert "保护新题1" not in blob and "保护新题2" not in blob


# ---------------- B08 同题/同材料/补写/提示后作答排除 ----------------

def test_b08_exclusions_and_hinted_not_independent(temp_db):
    conn = temp_db.connect()
    seed_docs(conn, [
        {"title": "原题", "module": "资料分析", "kaodian": "资料分析 / 比重变化",
         "difficulty": "mid", "exam": "卷O"},
        {"title": "同题号", "module": "资料分析", "kaodian": "资料分析 / 比重变化",
         "difficulty": "mid", "exam": "卷C"},
        {"title": "同材料", "module": "资料分析", "kaodian": "资料分析 / 比重变化",
         "difficulty": "mid", "exam": "卷C"},
        {"title": "已练材料", "module": "资料分析", "kaodian": "资料分析 / 比重变化",
         "difficulty": "mid", "exam": "卷C"},
        {"title": "可用新题", "module": "资料分析", "kaodian": "资料分析 / 比重变化",
         "difficulty": "mid", "exam": "卷D"},
        {"title": "无题号题", "module": "资料分析", "kaodian": "资料分析 / 比重变化",
         "difficulty": "mid", "exam": "卷D"},
    ])
    rows = {
        1: ("q1", "fp-orig"), 2: ("q2", "fp-x"), 3: ("q3", "fp-orig"),
        4: ("q4", "fp-practiced"), 5: ("q5", "fp-new"), 6: ("", "fp-new2"),
    }
    for did, (qid, fp) in rows.items():
        conn.execute("UPDATE documents SET qid=?, material_fp=? WHERE id=?",
                     (qid, fp, did))
    conn.commit()
    conn.close()
    # 已练材料（材料指纹命中历史）与同题（题号命中历史）
    temp_db.add_answer(4, "A", False, 1000)
    temp_db.add_answer(2, "A", True, 1000)
    # 提示后作答的事件自动归辅助、不算独立
    ev = temp_db.record_plan_events([{
        "event_id": "hint-1", "kind": "delay_retest", "doc_id": 1,
        "module": "资料分析", "hint_used": True, "correct": True,
        "target": "guokao", "occurred_at": time.time(),
    }])["events"][0]
    assert ev["independent"] == 0 and ev["hint_used"] == 1

    res = plan_service.retest_candidates(origin_doc_id=1)
    cand_ids = {c["doc_id"] for c in res["candidates"]}
    ord_ids = {c["doc_id"] for c in res["ordinary_training"]}
    assert 1 not in cand_ids and 2 not in cand_ids          # 原题/同题号
    assert 3 not in cand_ids and 4 not in cand_ids          # 同材料/已练材料
    assert 5 in cand_ids                                    # 可用新题
    assert 6 in ord_ids                                     # 缺题号 → 普通训练
    assert res["excluded"]["same_qid"] >= 2
    assert res["excluded"]["same_material"] >= 1
    assert res["excluded"]["missing_relation"] >= 1


def test_b08_essay_retest_uses_own_material_and_full_score():
    res = plan_service.essay_retest(task_id="waste-E", capability="办理渠道")
    assert res["ok"]
    assert res["candidates"]
    for c in res["candidates"]:
        assert c["material_id"] and c["full_score"] > 0
        assert c["task_id"] != "waste-E"
        assert c["note"] == "两套任务各用自身材料与分值"


# ---------------- B09 周报手工样例 ----------------

def test_b09_weekly_metrics_manual_sample(temp_db):
    now = time.time()
    events = []
    # 8 道独立首答：5 对、1 错、1 未答、1 待核
    for i in range(5):
        events.append({"event_id": f"f-ok-{i}", "kind": "first", "correct": True,
                       "target": "guokao", "module": "资料分析",
                       "occurred_at": now, "budget_minutes": 2,
                       "actual_minutes": 2, "task_id": "t1"})
    events.append({"event_id": "f-wrong", "kind": "first", "correct": False,
                   "target": "guokao", "module": "资料分析", "occurred_at": now})
    events.append({"event_id": "f-blank", "kind": "first", "correct": None,
                   "target": "guokao", "module": "资料分析", "occurred_at": now,
                   "meta": {"status": "blank"}})
    events.append({"event_id": "f-pending", "kind": "first", "correct": None,
                   "target": "guokao", "module": "资料分析", "occurred_at": now,
                   "meta": {"status": "pending"}})
    # 4 道延迟复测：2 独立对、1 独立错、1 看提示后对
    for i in range(2):
        events.append({"event_id": f"d-ok-{i}", "kind": "delay_retest",
                       "correct": True, "target": "guokao",
                       "occurred_at": now})
    events.append({"event_id": "d-wrong", "kind": "delay_retest",
                   "correct": False, "target": "guokao", "occurred_at": now})
    events.append({"event_id": "d-hint", "kind": "delay_retest",
                   "correct": True, "hint_used": True, "target": "guokao",
                   "occurred_at": now})
    db.record_plan_events(events)
    rep = temp_db.weekly_report("guokao")
    pm = rep["plan_metrics"]
    first = pm["first_answer"]
    assert (first["ok"], first["judged"]) == (5, 6)
    assert first["rate"] == pytest.approx(5 / 6, abs=1e-3)
    assert first["unanswered"] == 1 and first["pending"] == 1
    delay = pm["delayed_retest"]
    assert (delay["ok"], delay["judged"]) == (2, 3)
    assert delay["rate"] == pytest.approx(2 / 3, abs=1e-3)
    aux = pm["auxiliary"]
    assert (aux["ok"], aux["judged"]) == (1, 1)
    # 旧字段保留
    assert "summary" in rep and "advice" in rep and "compare" in rep


# ---------------- B10 幂等/跨日/重复刷新 ----------------

def test_b10_event_dedupe_and_cross_day_split(temp_db):
    day0 = time.mktime((2026, 12, 28, 0, 0, 0, 0, 0, -1))
    start = day0 + 23.5 * 3600        # 12-28 23:30
    end = start + 3600                # 12-29 00:30
    ev = {"event_id": "cross-1", "kind": "first", "correct": True,
          "target": "guokao", "module": "资料分析",
          "start_at": start, "end_at": end, "actual_minutes": 60}
    r1 = temp_db.record_plan_events([ev])
    r2 = temp_db.record_plan_events([ev])
    assert r1["inserted"] == 1 and r1["replayed"] == 0
    assert r2["inserted"] == 0 and r2["replayed"] == 1
    assert len(temp_db.list_plan_events()) == 1
    split = db.split_minutes_by_local_day(start, end, 60)
    assert split["2026-12-28"] == pytest.approx(30, abs=0.1)
    assert split["2026-12-29"] == pytest.approx(30, abs=0.1)
    assert sum(split.values()) == pytest.approx(60, abs=0.1)
    # 重复刷新周报：事件只计一次，分日累计与总时长相符
    rep1 = temp_db.weekly_report("all")
    rep2 = temp_db.weekly_report("all")
    assert rep1["plan_metrics"]["daily_minutes"] == \
        rep2["plan_metrics"]["daily_minutes"]
    assert sum(rep1["plan_metrics"]["daily_minutes"].values()) == \
        pytest.approx(rep1["plan_metrics"]["time_deviation"]["actual_minutes"], abs=0.2)


# ---------------- B11 快照归属与账号隔离 ----------------

def test_b11_snapshot_attribution_and_account_isolation(mobile_db):
    now = time.time()
    mobile_db.set_user(1)
    mobile_db.record_plan_events([{
        "event_id": "u1-gk", "kind": "first", "correct": True,
        "target": "guokao", "occurred_at": now}])
    mobile_db.record_plan_events([{
        "event_id": "u1-unassigned", "kind": "first", "correct": False,
        "occurred_at": now}])
    # 切换主攻年度/目标后，历史周报仍按作答时快照归属
    rep_gk = mobile_db.weekly_report("guokao")
    rep_nm = mobile_db.weekly_report("neimenggu")
    rep_all = mobile_db.weekly_report("all")
    assert rep_gk["plan_metrics"]["first_answer"]["judged"] == 1
    assert rep_nm["plan_metrics"]["first_answer"]["judged"] == 0
    assert rep_all["plan_metrics"]["first_answer"]["judged"] == 2
    assert rep_all["plan_metrics"]["unclassified"] == 1

    mobile_db.set_user(2)
    mobile_db.record_plan_events([{
        "event_id": "u2-nm", "kind": "first", "correct": False,
        "target": "neimenggu", "occurred_at": now}])
    rep2 = mobile_db.weekly_report("all")
    assert rep2["plan_metrics"]["first_answer"]["judged"] == 1
    assert rep2["plan_metrics"]["first_answer"]["wrong"] == 1
    mobile_db.set_user(1)
    assert mobile_db.weekly_report("all")["plan_metrics"]["first_answer"]["judged"] == 2


# ---------------- B12 政治理论独立与年度模板权重 ----------------

def test_b12_political_theory_independent_and_template_weights():
    parts = [("政治理论", 20), ("常识判断", 15), ("言语理解", 30),
             ("数量关系", 10), ("判断推理", 35), ("资料分析", 20)]
    radar = _radar(政治理论=0.2, 常识判断=0.9)
    shares = planner.template_shares(parts, radar)
    assert set(shares) == {m for m, _ in parts}
    assert shares["政治理论"] > shares["常识判断"]
    assert sum(shares.values()) == pytest.approx(1.0)
    blocks = planner.module_minutes(shares, 60)
    mods = [b["module"] for b in blocks]
    assert len(mods) == len(set(mods))                 # 题位不重复
    assert "政治理论" in mods and "常识判断" in mods
    assert all(b["n"] > 0 for b in blocks)
    # 权重来自所选年度模板：副省级数量 15 题 > 市地级 10 题
    prov = planner.template_shares(
        [("政治理论", 20), ("常识判断", 15), ("言语理解", 30),
         ("数量关系", 15), ("判断推理", 35), ("资料分析", 20)], _radar())
    city = planner.template_shares(
        [("政治理论", 20), ("常识判断", 15), ("言语理解", 30),
         ("数量关系", 10), ("判断推理", 35), ("资料分析", 20)], _radar())
    assert prov["数量关系"] > city["数量关系"]


# ---------------- 服务/接口：预算变更预览与接口兼容 ----------------

def test_preview_budget_change_keeps_invested_and_stops_append(temp_db):
    st = _settings(secondary="", dates={"guokao": "2027-01-10"})
    res = plan_service.generate({
        "daily_minutes": 45, "days": 1, "start_day": START.isoformat(),
        "common_tasks": [],
        "candidates": {"guokao": [
            {"module": "资料分析", "n": 5, "minutes": 20, "priority": 0},
            {"module": "言语理解", "n": 5, "minutes": 15, "priority": 1},
            {"module": "判断推理", "n": 5, "minutes": 10, "priority": 2},
        ]},
        "idempotency_key": "preview-1",
    }, st, today=START)
    tasks = res["tasks"]
    assert len(tasks) == 3
    temp_db.toggle_plan_task(tasks[0]["task_id"], True)
    temp_db.update_plan_task(tasks[1]["task_id"], status="started", started_at=time.time())
    pv = plan_service.preview_budget_change(START.isoformat(), 20)
    kept_ids = set(pv["kept"])
    assert tasks[0]["task_id"] in kept_ids and tasks[1]["task_id"] in kept_ids
    assert any(d["task_id"] == tasks[2]["task_id"] for d in pv["deferred"])
    assert pv["over_budget"] is True and pv["auto_append_stopped"] is True
    assert "停止自动追加" in pv["message"]


@pytest.fixture()
def client(tmp_path, monkeypatch):
    import app.main as main_mod
    from app import config
    monkeypatch.setattr(config, "SETTINGS_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(main_mod, "SETTINGS_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "goshor.db")
    monkeypatch.setattr(db, "CONTENT_DB_PATH", tmp_path / "content.db")
    monkeypatch.setattr(db, "USER_DB_PATH", tmp_path / "user.db")
    monkeypatch.setattr(db, "IS_MOBILE", False)
    conn = db.connect()
    db.init_db(conn)
    seed_docs(conn, [
        {"title": "增长量计算", "module": "资料分析",
         "kaodian": "资料分析 / 增长量", "difficulty": "mid", "exam": "卷T"},
    ])
    conn.close()
    with TestClient(app) as c:
        yield c


def test_api_dual_plan_events_and_report(client):
    r = client.post("/api/settings", json={"exam_targets": {
        "primary": "guokao", "secondary": "neimenggu",
        "papers": {"guokao": "city", "neimenggu": "county"},
        "years": {"guokao": "2026", "neimenggu": "2026"},
        "dates": {"guokao": "2027-01-10", "neimenggu": "2027-02-10"},
    }})
    assert r.status_code == 200
    # 新排期（传 daily_minutes）
    r = client.post("/api/study-plan/generate", json={
        "days": 2, "daily_minutes": 45, "idempotency_key": "api-p1-002",
        "common_tasks": [],
        "candidates": {
            "guokao": [{"module": "资料分析", "n": 5, "minutes": 30}],
            "neimenggu": [{"module": "言语理解", "n": 5, "minutes": 15}],
        },
    })
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] and body["tasks"]
    day0 = body["days"][0]
    assert day0["budget"] == 45 and day0["coverage"]["total"] == 45
    assert day0["coverage"]["guokao"] == 30 and day0["coverage"]["neimenggu"] == 15
    # 列表包含目标配置与生成版本
    plan = client.get("/api/study-plan").json()
    assert plan["tasks"] and plan["generations"]
    assert plan["targets"]["primary"] == "guokao"
    # task_id 独立勾选
    tid = body["tasks"][0]["task_id"]
    r = client.post("/api/study-plan/toggle", json={
        "day": body["tasks"][0]["day"], "module": body["tasks"][0]["module"],
        "done": True, "task_id": tid})
    assert r.json()["ok"] is True
    # 事件幂等 + 周报目标筛选
    ev = {"events": [{"event_id": "api-ev-1", "kind": "first", "correct": True,
                      "target": "guokao", "module": "资料分析",
                      "occurred_at": time.time()}]}
    assert client.post("/api/plan-events", json=ev).json()["inserted"] == 1
    assert client.post("/api/plan-events", json=ev).json()["replayed"] == 1
    rep = client.get("/api/report/weekly", params={"target": "guokao"}).json()
    assert rep["plan_metrics"]["first_answer"]["ok"] == 1
    assert rep["target"] == "guokao"
    # 预算预览
    pv = client.post("/api/study-plan/preview", json={
        "day": day0["day"], "daily_minutes": 10}).json()
    assert pv["ok"] and "kept" in pv
    # 复测候选接口
    rc = client.get("/api/study-plan/retest",
                    params={"origin_doc_id": 1}).json()
    assert rc["ok"] is True and "candidates" in rc
    # 旧题量方式仍兼容
    legacy = client.post("/api/study-plan/generate",
                         json={"days": 3, "daily_n": 20}).json()
    assert legacy.get("legacy") is True and legacy["items"]

"""EXAM-P2-001 面试追问会话测试（C01-C06）。

覆盖四个角色三轮追问、分支触发依据、线下渠道追问、断网恢复与重复提交去重、
评分聚合与重说对照、账号（个人库）隔离。
"""
from __future__ import annotations

from app import db, interview_flow, interview_session

GENERIC = "我会先核实情况，登记地址和信息，联系相关部门处理，并向群众反馈结果。"


def _answers(state: dict) -> list[dict]:
    return [r for r in state["rounds"]
            if r["kind"] == "answer" and (r.get("answer") or "").strip()]


def test_scenarios_shape():
    items = interview_session.scenario_list()
    assert len(items) == 4
    assert {s["target"] for s in items} == {"guokao", "neimenggu"}
    for s in items:
        assert s["rounds_planned"] == interview_session.ROUNDS_PLANNED == 3
        assert s["facts"] and s["question"]
        assert "reference" not in s and "self_check" not in s   # 结束后才给
        full = interview_session.get_scenario(s["id"])
        assert full["reference"] and full["self_check"]
        assert "1" in full["branches"] and "2" in full["branches"]


def test_c01_four_roles_three_rounds(temp_db):
    """C01：四个角色各完成首答与两轮追问，共 12 次输入。"""
    inputs = 0
    for sc in interview_session.SCENARIOS:
        st = interview_flow.start(sc["id"])
        sid = st["session"]["sid"]
        assert st["current"]["round_no"] == 0
        for i in range(3):
            st = interview_flow.answer(sid, i, f"{GENERIC}（第{i}轮）")
            inputs += 1
            assert st["ok"]
        assert st["session"]["status"] == "finished"
        assert st["current"] is None
        assert st["report"]["rounds_done"] == 3
        assert len(_answers(st)) == 3
        assert st["report"]["reference"] and st["report"]["self_check"]
    assert inputs == 12


def test_c02_branch_depends_on_covered_action(temp_db):
    """C02：首答遗漏/覆盖关键行动 → 触发不同且有依据的追问。"""
    weak = interview_flow.start("gk_general")
    st_weak = interview_flow.answer(
        weak["session"]["sid"], 0,
        "我先了解一下情况，回去向领导汇报，再加大调研力度。")
    ask_weak = st_weak["next"]
    assert ask_weak["branch_id"] == "b1_data_missing"
    assert "数据" in ask_weak["question"] or "人数" in ask_weak["question"]
    assert "没说明" in ask_weak["reason"] or "未说明" in ask_weak["reason"]

    strong = interview_flow.start("gk_general")
    st_strong = interview_flow.answer(
        strong["session"]["sid"], 0,
        "今晚先向两个区要报修量和停水时长的原始数据，核对统计口径。")
    ask_strong = st_strong["next"]
    assert ask_strong["branch_id"] == "b1_compare"
    assert ask_strong["branch_id"] != ask_weak["branch_id"]
    assert "老化" in ask_strong["question"]
    assert ask_strong["reason"] and ask_strong["reason"] != ask_weak["reason"]


def test_c03_no_phone_follows_offline_channel(temp_db):
    """C03：首答提到老人没有手机 → 继续追问线下渠道与反馈。"""
    st = interview_flow.start("nm_county")
    sid = st["session"]["sid"]
    st = interview_flow.answer(
        sid, 0, "我先登记老人的地址和漏收时间。老人没有智能手机，我请嘎查联络员上门说明。")
    nxt = st["next"]
    assert nxt["branch_id"] == "b1_phone_gap"
    assert "线下渠道" in nxt["question"] and "反馈" in nxt["question"]
    assert nxt["quote"] and "手机" in nxt["quote"]
    # 追问继续沿用该分支，第二轮问题仍然落在重复问题与汇报上
    st = interview_flow.answer(sid, 1, "我会用电话和上门告知，并把处理结果当面反馈给老人。")
    assert st["current"]["round_no"] == 2
    assert "嘎查" in st["current"]["question"] or "汇报" in st["current"]["question"]


def test_c04_resume_and_duplicate_submit(temp_db):
    """C04：断网恢复、重复提交一轮 → 原答可找回，轮次与历史无重复。"""
    st = interview_flow.start("gk_enforcement")
    sid = st["session"]["sid"]
    first = interview_flow.answer(sid, 0, "我会登记线索并核对职责，按程序核查。",
                                  submit_key="k-round-0")
    assert first["replayed"] is False
    again = interview_flow.answer(sid, 0, "我会登记线索并核对职责，按程序核查。",
                                  submit_key="k-round-0")
    assert again["replayed"] is True

    conn = db.connect()
    rows = conn.execute(
        "SELECT round_no, kind, answer FROM interview_rounds WHERE sid=?"
        " ORDER BY round_no", (sid,)).fetchall()
    conn.close()
    assert [(r["round_no"], r["kind"]) for r in rows] == [(0, "answer"), (1, "answer")]
    assert rows[0]["answer"].startswith("我会登记线索")

    # 重新拉取（模拟刷新/重连）：原答在，下一条追问未变
    resumed = interview_flow.get(sid)
    assert resumed["rounds"][0]["answer"] == "我会登记线索并核对职责，按程序核查。"
    assert resumed["current"]["round_no"] == 1
    assert resumed["current"]["question"] == first["current"]["question"]
    assert resumed["resume"] is True
    # 该轮已回答后再提交被拒绝，不会产生重复轮次
    try:
        interview_flow.answer(sid, 0, "重复提交")
    except interview_flow.FlowError as e:
        assert "重说" in str(e)
    else:                                     # pragma: no cover - 防御
        raise AssertionError("已回答轮次应拒绝重复提交")


def test_c05_scores_and_retell(temp_db):
    """C05：按 40/30/30 评分并重说 → 三轮均值 80，原始记录保留。"""
    st = interview_flow.start("nm_coordination")
    sid = st["session"]["sid"]
    for i in range(3):
        st = interview_flow.answer(sid, i, f"{GENERIC}（第{i}轮）")
    triples = [(70, 80, 90), (80, 80, 80), (90, 80, 70)]
    for i, (c, lg, e) in enumerate(triples):
        st = interview_flow.score(sid, i, c, lg, e, comment=f"第{i}轮点评")
    totals = [r["total_score"] for r in st["rounds"] if r["kind"] == "answer"]
    assert totals == [79.0, 80.0, 81.0]
    assert st["report"]["scores"]["avg_total"] == 80.0
    assert st["report"]["scores"]["graded"] == 3

    origin = st["rounds"][0]["answer"]
    re = interview_flow.retell(
        sid, 0, "我先登记地址，马上联系车队，半小时内把联系结果回复您。")
    assert re["round"]["kind"] == "retell" and re["round"]["retell_of"] == 0
    assert re["change"]["changed"] is True
    assert re["change"]["before"] and re["change"]["after"]
    # 原答未被覆盖，聚合仍按首次三轮
    after = interview_flow.get(sid)
    orig = [r for r in after["rounds"] if r["kind"] == "answer"][0]
    assert orig["answer"] == origin
    assert after["report"]["scores"]["avg_total"] == 80.0
    retells = [r for r in after["rounds"] if r["kind"] == "retell"]
    assert len(retells) == 1 and retells[0]["change"]["changed"] is True


def test_c06_sessions_are_account_scoped(tmp_path, monkeypatch):
    """C06：切换账号（个人库）后新账号看不到前账号会话，切回仍可读。"""
    for name in ("a.db", "b.db"):
        monkeypatch.setattr(db, "DB_PATH", tmp_path / name)
        monkeypatch.setattr(db, "CONTENT_DB_PATH", tmp_path / "content.db")
        monkeypatch.setattr(db, "USER_DB_PATH", tmp_path / "user.db")
        conn = db.connect()
        db.init_db(conn)
        conn.close()

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "a.db")
    st = interview_flow.start("gk_general")
    sid = st["session"]["sid"]
    interview_flow.answer(sid, 0, GENERIC)
    assert db.get_interview_session(sid)

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "b.db")
    assert db.get_interview_session(sid) is None
    assert db.list_interview_sessions()["items"] == []

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "a.db")
    back = interview_flow.get(sid)
    assert back["rounds"][0]["answer"] == GENERIC


def test_aggregate_without_scores(temp_db):
    """无有效评分时只显示已完成轮数，不编造分数。"""
    st = interview_flow.start("gk_general")
    sid = st["session"]["sid"]
    for i in range(3):
        st = interview_flow.answer(sid, i, GENERIC)
    scores = st["report"]["scores"]
    assert scores["rounds"] == 3 and scores["graded"] == 0
    assert scores["avg_total"] is None

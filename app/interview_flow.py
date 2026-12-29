"""EXAM-P2-001 面试追问会话服务（桌面与移动共用的编排层）。

纯逻辑（情境分支、评分聚合、重说对照）在 `app/interview_session.py`；
这里只负责读写个人库、维护当前追问与恢复位置，两端接口都调用本模块，
避免桌面与移动出现两套会话规则。
"""
from __future__ import annotations

import secrets
import time

from . import db, interview_session


class FlowError(RuntimeError):
    """会话操作的业务错误（带 HTTP 状态码，便于两端映射）。"""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = int(status)


def _round_public(r: dict) -> dict:
    return {
        "round_no": r.get("round_no"), "kind": r.get("kind"),
        "attempt": r.get("attempt"), "question": r.get("question"),
        "question_source": r.get("question_source"),
        "branch_id": r.get("branch_id"), "trigger_reason": r.get("trigger_reason"),
        "focus": r.get("focus") or [], "disclosed": r.get("disclosed") or [],
        "answer": r.get("answer"),
        "content_score": r.get("content_score"),
        "logic_score": r.get("logic_score"),
        "express_score": r.get("express_score"),
        "total_score": r.get("total_score"),
        "grade_status": r.get("grade_status"), "comment": r.get("comment"),
        "retell_of": r.get("retell_of"), "change": r.get("change") or {},
        "think_ms": r.get("think_ms") or 0, "answer_ms": r.get("answer_ms") or 0,
    }


def state(sess: dict) -> dict:
    """会话状态：已答轮次、当前追问、恢复位置与结束报告。"""
    sc = interview_session.public_scenario(
        sess.get("scenario", ""), sess.get("scenario_version")) or {}
    answers = [r for r in sess["rounds"] if r.get("kind") == "answer"]
    answered = [r for r in answers if (r.get("answer") or "").strip()]
    current = None
    if sess.get("status") != "finished":
        pending = [r for r in answers if not (r.get("answer") or "").strip()]
        if pending:
            p = pending[0]
            current = {
                "round_no": p["round_no"], "question": p["question"],
                "source": p["question_source"], "branch_id": p["branch_id"],
                "reason": p["trigger_reason"], "focus": p["focus"] or [],
                "disclosed": p["disclosed"] or [],
            }
    report = None
    if sess.get("status") == "finished":
        report = interview_session.report(
            sess["scenario"], sess["rounds"], sess.get("scenario_version"))
    return {
        "ok": True,
        "session": {
            "sid": sess["sid"], "scenario": sess["scenario"],
            "scenario_version": sess["scenario_version"],
            "target": sess["target"], "paper": sess["paper"], "role": sess["role"],
            "category": sess["category"], "rounds_planned": sess["rounds_planned"],
            "status": sess["status"], "started_at": sess["started_at"],
            "updated_at": sess["updated_at"],
        },
        "scenario": sc,
        "rounds": [_round_public(r) for r in sess["rounds"]],
        "current": current,
        "answered": len(answered),
        "resume": bool(answered) and sess.get("status") != "finished",
        "report": report,
    }


def start(scenario: str, sid: str = "") -> dict:
    sc = interview_session.get_scenario(scenario)
    if not sc:
        raise FlowError("情境不存在", 404)
    sid = str(sid or "").strip() or \
        f"iv-{int(time.time() * 1000)}-{secrets.token_hex(3)}"
    sess = db.create_interview_session(
        sid, sc["id"], interview_session.SCENARIO_VERSION, sc["target"],
        sc["paper"], sc["role"], sc["category"],
        interview_session.ROUNDS_PLANNED, sc["question"], sc["facts"])
    return state(sess)


def get(sid: str) -> dict:
    sess = db.get_interview_session(sid)
    if not sess:
        raise FlowError("会话不存在", 404)
    return state(sess)


def _next_persist(sid: str, round_no: int, answer: str, facts: list) -> dict:
    """计算并落库下一轮追问；已存在则复用原问题（保证恢复一致）。"""
    sess = db.get_interview_session(sid)
    nxt = interview_session.next_question(
        sess["scenario"], round_no, answer, sess.get("scenario_version"))
    if not nxt.get("ok") or nxt.get("finished"):
        return nxt
    existing = [r for r in sess["rounds"]
                if r.get("round_no") == nxt["round_no"] and r.get("kind") == "answer"]
    if existing:
        nxt.update({
            "question": existing[0]["question"],
            "source": existing[0]["question_source"],
            "branch_id": existing[0]["branch_id"],
            "reason": existing[0]["trigger_reason"],
            "focus": existing[0]["focus"],
        })
        return nxt
    db.save_interview_round(
        sid, nxt["round_no"], question=nxt["question"],
        question_source=nxt["source"], branch_id=nxt.get("branch_id", ""),
        trigger_reason=nxt.get("reason", ""), focus=nxt.get("focus") or [],
        disclosed=list(facts or []), answer="")
    return nxt


def _next_from_rows(sess: dict, round_no: int) -> dict:
    """从已落库的轮次还原下一问（用于重复提交/刷新后的幂等返回）。"""
    row = next((r for r in sess["rounds"]
                if r.get("kind") == "answer"
                and r.get("round_no") == int(round_no) + 1), None)
    if not row:
        return {"ok": True, "finished": True, "round_no": int(round_no) + 1}
    return {
        "ok": True, "finished": False, "round_no": row["round_no"],
        "question": row["question"], "source": row["question_source"],
        "branch_id": row["branch_id"], "reason": row["trigger_reason"],
        "focus": row["focus"] or [], "quote": "",
    }


def answer(sid: str, round_no: int, text: str, submit_key: str = "",
           think_ms: int = 0, answer_ms: int = 0) -> dict:
    sess = db.get_interview_session(sid)
    if not sess:
        raise FlowError("会话不存在", 404)
    if not (text or "").strip():
        raise FlowError("作答不能为空")
    cur = [r for r in sess["rounds"]
           if r.get("kind") == "answer" and r.get("round_no") == int(round_no)]
    if not cur:
        raise FlowError("轮次不存在")
    if (cur[0].get("answer") or "").strip():
        # 断网重试：同一提交标识直接返回已存结果，不重复写库、不报错
        if submit_key and cur[0].get("submit_key") == submit_key:
            out = state(sess)
            out["round"] = _round_public(cur[0])
            out["replayed"] = True
            out["next"] = _next_from_rows(sess, round_no)
            return out
        raise FlowError("该轮已提交，如需修改请使用重说")
    if sess["status"] == "finished":
        raise FlowError("会话已结束")
    res = db.save_interview_round(
        sid, int(round_no), question=cur[0]["question"],
        question_source=cur[0]["question_source"],
        branch_id=cur[0]["branch_id"], trigger_reason=cur[0]["trigger_reason"],
        focus=cur[0]["focus"], disclosed=cur[0]["disclosed"],
        answer=text.strip(), submit_key=submit_key,
        think_ms=think_ms, answer_ms=answer_ms)
    scen = interview_session.get_scenario(
        sess["scenario"], sess.get("scenario_version")) or {}
    nxt = _next_persist(sid, int(round_no), text.strip(),
                        scen.get("facts") or [])
    if nxt.get("ok") and nxt.get("finished"):
        db.finish_interview_session(sid)
    out = state(db.get_interview_session(sid))
    out["round"] = _round_public(res["round"])
    out["replayed"] = not res.get("created", True)
    out["next"] = nxt
    return out


def score(sid: str, round_no: int, content: float, logic: float, express: float,
          comment: str = "", kind: str = "answer", attempt: int = 1) -> dict:
    if not db.get_interview_session(sid):
        raise FlowError("会话不存在", 404)
    row = db.score_interview_round(
        sid, int(round_no), content, logic, express, comment,
        status="graded", kind=kind or "answer", attempt=attempt or 1)
    if not row:
        raise FlowError("轮次不存在")
    out = state(db.get_interview_session(sid))
    out["round"] = _round_public(row)
    return out


def retell(sid: str, round_no: int, text: str, submit_key: str = "") -> dict:
    sess = db.get_interview_session(sid)
    if not sess:
        raise FlowError("会话不存在", 404)
    origin = [r for r in sess["rounds"]
              if r.get("kind") == "answer" and r.get("round_no") == int(round_no)]
    if not origin:
        raise FlowError("轮次不存在")
    if not (text or "").strip():
        raise FlowError("重说内容不能为空")
    used = [r.get("attempt") or 1 for r in sess["rounds"]
            if r.get("kind") == "retell" and r.get("round_no") == int(round_no)]
    change = interview_session.retell_change(
        origin[0].get("answer") or "", text)
    res = db.save_interview_round(
        sid, int(round_no), question=origin[0]["question"],
        question_source=origin[0]["question_source"],
        branch_id=origin[0]["branch_id"],
        trigger_reason=origin[0]["trigger_reason"],
        focus=origin[0]["focus"], disclosed=origin[0]["disclosed"],
        answer=text.strip(), submit_key=submit_key, kind="retell",
        attempt=(max(used) + 1) if used else 1, retell_of=int(round_no),
        change=change)
    out = state(db.get_interview_session(sid))
    out["round"] = _round_public(res["round"])
    out["change"] = change
    return out


def finish(sid: str) -> dict:
    sess = db.finish_interview_session(sid)
    if not sess:
        raise FlowError("会话不存在", 404)
    return state(sess)


def sessions() -> dict:
    return db.list_interview_sessions()


def hints(sid: str) -> dict:
    """点评失败降级：返回该会话版本下的预置追问与自评清单。"""
    sess = db.get_interview_session(sid)
    if not sess:
        raise FlowError("会话不存在", 404)
    out = interview_session.hints(
        sess["scenario"], sess.get("scenario_version"))
    out["sid"] = sid
    return out

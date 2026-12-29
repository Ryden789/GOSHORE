"""EXAM-P1-001 地方专题服务层（桌面与移动独立版共用）。

职责：专题目录/进度、草稿、清单核分与自评、证据定位/待核、局部补写复核、
幂等提交、版本快照回放、失分点入队。所有状态写入个人库（账号隔离）。
"""
from __future__ import annotations

import json
import sqlite3
import uuid

from . import db, local_topics


def source_label(source: str, checklist_version: int = 0, level: str = "") -> str:
    s = str(source or "").strip()
    if s == "local_checklist":
        return f"原创清单 v{int(checklist_version or 1)}"
    if s == "self_eval":
        return "离线清单自评"
    if s == "exam_bank":
        return "真题库采分点"
    if s in ("user", "personal"):
        return "个人参考"
    if s in ("ai_generated", "generated"):
        return "AI 自拟要点"
    if s in ("ai", "deepseek"):
        return "AI 批改"
    if s == "local_fallback":
        return "离线规则"
    if s == "topic":
        return f"原创清单 v{int(checklist_version or 1)}"
    return str(level or "").strip() or ("历史批改" if not s else s)


def _settings_targets(settings: dict | None) -> dict:
    st = settings if isinstance(settings, dict) else {}
    cur = st.get("exam_targets") if isinstance(st.get("exam_targets"), dict) else {}
    return {
        "primary": cur.get("primary", ""),
        "secondary": cur.get("secondary", ""),
        "papers": cur.get("papers") if isinstance(cur.get("papers"), dict) else {},
    }


def sort_tasks(tasks: list[dict], settings: dict | None = None) -> list[dict]:
    """主攻卷别任务优先，第二目标紧随，其余按资产顺序。"""
    tg = _settings_targets(settings)
    primary = tg["primary"]
    secondary = tg["secondary"]

    def rank(task: dict) -> int:
        target = task.get("target", "")
        paper = task.get("paper", "")
        if primary and target == primary and (not tg["papers"].get(primary)
                                              or paper == tg["papers"].get(primary)):
            return 0
        if secondary and target == secondary and (not tg["papers"].get(secondary)
                                                  or paper == tg["papers"].get(secondary)):
            return 1
        if primary and target == primary:
            return 2
        return 3

    return sorted(tasks, key=rank)


def topic_list(settings: dict | None = None) -> dict:
    asset = local_topics.load_asset()
    drafts = {d["task_id"]: d for d in db.list_topic_drafts()}
    subs = db.list_topic_submissions(limit=200)
    by_topic: dict[str, list[dict]] = {}
    for s in subs:
        by_topic.setdefault(s.get("topic_id") or "", []).append(s)
    topics = []
    for topic in asset.get("topics") or []:
        pub = local_topics.public_topic(topic)
        pub["tasks"] = sort_tasks(pub["tasks"], settings)
        for task in pub["tasks"]:
            task["draft"] = bool(task["id"] in drafts)
            task["submission_count"] = sum(
                1 for s in by_topic.get(topic["id"], [])
                if s.get("task_id") == task["id"])
        topic_subs = by_topic.get(topic["id"], [])
        graded = [s for s in topic_subs if int(s.get("grade_id") or 0) > 0]
        pub["progress"] = {
            "drafts": sum(1 for t in pub["tasks"] if t.get("draft")),
            "submissions": len(topic_subs),
            "graded": len(graded),
            "last_at": max([float(s.get("created_at") or 0) for s in topic_subs] or [0]),
        }
        topics.append(pub)
    return {"version": asset.get("version", ""),
            "review_date": asset.get("review_date", ""),
            "source_type": asset.get("source_type", ""),
            "topics": topics}


def topic_detail(topic_id: str, settings: dict | None = None) -> dict | None:
    topic = local_topics.get_topic(topic_id)
    if not topic:
        return None
    pub = local_topics.public_topic(topic)
    pub["tasks"] = sort_tasks(pub["tasks"], settings)
    drafts = {d["task_id"]: d for d in db.list_topic_drafts(topic_id)}
    subs = db.list_topic_submissions(topic_id=topic_id, limit=200)
    by_task: dict[str, list[dict]] = {}
    for s in subs:
        by_task.setdefault(s.get("task_id") or "", []).append(s)
    for task in pub["tasks"]:
        d = drafts.get(task["id"])
        task["draft"] = d
        task_subs = by_task.get(task["id"], [])
        last = task_subs[0] if task_subs else None
        task["last_submission"] = ({
            "submission_id": last["submission_id"],
            "grade_id": last["grade_id"],
            "mode": last["mode"],
            "version": last["version"],
            "answer_preview": (last.get("answer") or "")[:80],
            "created_at": last.get("created_at", 0),
        } if last else None)
    return {"version": local_topics.load_asset().get("version", ""),
            "topic": pub}


def sample_check() -> dict:
    """示例库/空库自查（EXAM-P2-001 C11）：离线清单与配图可用性可复核。"""
    asset = local_topics.load_asset()
    topics = asset.get("topics") or []
    pilot, images = [], 0
    for t in topics:
        for p in (t.get("material") or {}).get("paragraphs") or []:
            images += len(p.get("images") or [])
        tasks = t.get("tasks") or []
        pilot.append({
            "id": t.get("id"), "title": t.get("title", ""),
            "tasks": len(tasks),
            "items": sum(len(x.get("items") or []) for x in tasks),
            "calc": len(t.get("calc") or []),
            "has_interview": bool(t.get("interview")),
        })
    first = pilot[:3]
    return {
        "ok": True,
        "version": asset.get("version", ""),
        "source_type": asset.get("source_type", ""),
        "topics": len(topics),
        "pilot": first,
        "offline_items": sum(x["items"] for x in first),
        "offline_calc": sum(x["calc"] for x in first),
        "images": {
            "required": images,
            "available": 0,
            "note": "专题材料均为文字，不含配图；导入带图材料后才需核对配图可用性",
        },
        "empty_hint": ("题库为空时仍可做专题离线清单、自评与计算复算；"
                       "真题整卷需先导入题源或使用示例库"),
        "checked_at": asset.get("review_date", ""),
    }


def save_draft(payload: dict) -> dict:
    task_id = str((payload or {}).get("task_id") or "").strip()
    topic, task = local_topics.get_task(task_id)
    if not task:
        return {"ok": False, "error": "任务不存在"}
    d = db.save_topic_draft(
        task_id, topic_id=topic["id"],
        content=str((payload or {}).get("content") or ""),
        cursor_pos=int((payload or {}).get("cursor_pos") or 0),
        selected_paragraph=str((payload or {}).get("selected_paragraph") or ""),
        panel=str((payload or {}).get("panel") or "answer"),
        scroll=(payload or {}).get("scroll") if isinstance((payload or {}).get("scroll"), dict) else {})
    return {"ok": True, "draft": d}


def get_draft(task_id: str) -> dict:
    return {"ok": True, "draft": db.get_topic_draft(task_id)}


def verify_evidence(payload: dict) -> dict:
    p = payload or {}
    material_id = str(p.get("material_id") or "").strip()
    task_id = str(p.get("task_id") or "").strip()
    paras = None
    if task_id:
        topic, _ = local_topics.get_task(task_id)
        if topic:
            paras = topic["material"].get("paragraphs") or []
    if paras is None and material_id:
        for t in local_topics.list_topics():
            if str(t["material"]["id"]) == material_id:
                paras = t["material"].get("paragraphs") or []
                break
    if paras is None:
        return {"ok": False, "error": "材料不存在"}
    res = local_topics.locate_quote(paras, str(p.get("quote") or ""),
                                    str(p.get("paragraph_id") or ""))
    return {"ok": True, **res, "status": "已定位" if res["located"] else "待核"}


def _markdown(snapshot: dict, result: dict) -> str:
    lines = [
        f"## 总分：{result.get('score_display') or result.get('score', 0)}分",
        f"> 来源：{result.get('source_label', '')} · 材料 v{snapshot.get('material_version', 1)}"
        f" · 清单 v{snapshot.get('checklist_version', 1)}",
        "",
        "### 分项核对",
    ]
    for it in result.get("items") or []:
        ev = it.get("evidence") or {}
        ev_txt = ""
        if ev.get("located"):
            ev_txt = f"；材料{ev.get('paragraph_label', '')}：“{ev.get('quote', '')}”"
        elif it.get("pending"):
            ev_txt = f"；引文待核：{ev.get('reason', '')}"
        lines.append(
            f"- {it.get('name')}（{it.get('status')} {it.get('score', 0)}/{it.get('full', 0)}）"
            f"{ev_txt}")
    if result.get("review_note"):
        lines.append(f"\n> 复核说明：{result.get('review_note')}")
    return "\n".join(lines)


def _capability_summary(items: list[dict]) -> dict:
    out: dict[str, dict] = {}
    for it in items:
        cap = it.get("capability") or "未标注能力"
        row = out.setdefault(cap, {"capability": cap, "items": 0, "score": 0.0,
                                   "full": 0.0, "pending": 0})
        row["items"] += 1
        row["full"] += float(it.get("full") or 0)
        if it.get("pending"):
            row["pending"] += 1
        else:
            row["score"] += float(it.get("score") or 0)
    return out


def _snapshot_task_public(snapshot: dict) -> dict:
    return {
        "id": snapshot.get("task_id", ""), "topic_id": snapshot.get("topic_id", ""),
        "topic_title": snapshot.get("topic_title", ""),
        "code": snapshot.get("task_code", ""), "title": snapshot.get("task_title", ""),
        "target": snapshot.get("target", ""), "paper": snapshot.get("paper", ""),
        "target_name": snapshot.get("target_name", ""),
        "role": snapshot.get("role", ""), "doc_type": snapshot.get("doc_type", ""),
        "category": snapshot.get("category", ""),
        "question": snapshot.get("question", ""),
        "limit": snapshot.get("limit", 0),
        "full_score": snapshot.get("full_score", 10),
        "checklist_version": snapshot.get("checklist_version", 1),
        "material_id": snapshot.get("material_id", ""),
        "material_version": snapshot.get("material_version", 1),
        "material_title": snapshot.get("material_title", ""),
    }


def grade_detail(row: dict | int, replayed: bool = False) -> dict | None:
    if isinstance(row, int):
        row = db.get_essay_grade(row)
    if not row:
        return None
    snapshot = None
    if row.get("snapshot_json"):
        try:
            snapshot = json.loads(row.get("snapshot_json"))
        except (TypeError, ValueError):
            snapshot = None
    items = []
    if row.get("points_json"):
        try:
            items = json.loads(row.get("points_json"))
        except (TypeError, ValueError):
            items = []
    if not isinstance(items, list):
        items = []
    pending_items = [it for it in items if isinstance(it, dict) and it.get("pending")]
    pending_full = sum(float(it.get("full") or 0) for it in pending_items)
    score = float(row.get("score") or 0)
    total = float(row.get("total_score") or 10)
    display = f"{score:g}/{total:g}"
    if pending_full:
        display += f"（另有 {pending_full:g} 分待核）"
    src = row.get("source") or ""
    label = source_label(src, int(row.get("checklist_version") or 0), row.get("level") or "")
    submission = None
    if row.get("submission_id"):
        submission = db.get_topic_submission(row.get("submission_id"))
    parent = None
    if row.get("parent_submission_id"):
        parent = db.get_topic_submission(row.get("parent_submission_id"))
    weak_points = []
    for it in items:
        if isinstance(it, dict) and it.get("status") in ("缺失", "部分命中"):
            weak_points.append({
                "name": it.get("name", ""), "point_name": it.get("name", ""),
                "point_id": it.get("item_id") or it.get("id") or "",
                "status": it.get("status"), "score": it.get("score", 0),
                "full": it.get("full", 0), "capability": it.get("capability", ""),
                "evidence": it.get("evidence"),
                "answer_quote": it.get("answer_quote", ""),
                "missing_example": it.get("missing_example", ""),
                "comment": it.get("comment", ""),
            })
    out = {
        "ok": True,
        "grade_id": int(row["id"]),
        "replayed": bool(replayed),
        "revision_version": int((submission or {}).get("version") or 0),
        "task_id": row.get("task_id") or (snapshot or {}).get("task_id", ""),
        "topic_id": row.get("topic_id") or (snapshot or {}).get("topic_id", ""),
        "material_id": row.get("material_id") or (snapshot or {}).get("material_id", ""),
        "material_version": int(row.get("material_version") or
                                (snapshot or {}).get("material_version") or 0),
        "checklist_version": int(row.get("checklist_version") or
                                 (snapshot or {}).get("checklist_version") or 0),
        "submission_id": row.get("submission_id") or "",
        "parent_submission_id": row.get("parent_submission_id") or "",
        "revised_item_id": row.get("revised_item_id") or "",
        "review_scope": row.get("review_scope") or "",
        "hint_used": bool(row.get("hint_used")),
        "category": row.get("category") or "",
        "question": row.get("question") or (snapshot or {}).get("question", ""),
        "answer": row.get("answer") or "",
        "total": total, "score": round(score, 2),
        "pending_full": round(pending_full, 2),
        "score_display": display,
        "source": src,
        "source_label": label,
        "level": row.get("level") or "",
        "result": row.get("result") or "",
        "items": items,
        "weak_points": weak_points,
        "dims": _capability_summary(items),
        "snapshot": snapshot,
        "task_snapshot": _snapshot_task_public(snapshot) if snapshot else None,
        "material_snapshot": ({
            "id": snapshot.get("material_id", ""),
            "version": snapshot.get("material_version", 1),
            "title": snapshot.get("material_title", ""),
            "paragraphs": snapshot.get("paragraphs") or [],
        } if snapshot else None),
        "reference_answer": (snapshot or {}).get("reference_answer", ""),
        "submission": submission,
        "parent_submission": parent,
        "created_at": row.get("created_at") or 0,
        "legacy_no_snapshot": snapshot is None,
    }
    if snapshot is None and not src:
        out["source_label"] = "历史批改（记录有限）"
    return out


def grade_topic(payload: dict) -> dict:
    p = payload if isinstance(payload, dict) else {}
    task_id = str(p.get("task_id") or "").strip()
    topic, task = local_topics.get_task(task_id)
    if not task:
        return {"ok": False, "error": "任务不存在"}
    sid = str(p.get("submission_id") or "").strip() or ("sub-" + uuid.uuid4().hex[:12])
    existing = db.get_essay_grade_by_submission(sid)
    if existing:
        out = grade_detail(existing, replayed=True)
        out["replayed"] = True
        return out
    answer = str(p.get("answer") or "")[:8000]
    mode = str(p.get("mode") or "local").strip().lower()
    hint_used = bool(p.get("hint_used"))
    evidence_quotes = p.get("evidence_quotes") if isinstance(p.get("evidence_quotes"), dict) else None
    parent_sid = str(p.get("parent_submission_id") or "").strip()
    revised_item_id = str(p.get("revised_item_id") or "").strip()
    force_full = bool(p.get("force_full_review"))
    parent_grade = db.get_essay_grade_by_submission(parent_sid) if parent_sid else None
    if parent_sid and not parent_grade:
        return {"ok": False, "error": "找不到要修订的原批改版本"}
    parent_detail = grade_detail(parent_grade) if parent_grade else None
    parent_snapshot = None
    parent_items: list[dict] = []
    if parent_grade:
        try:
            parent_snapshot = json.loads(parent_grade.get("snapshot_json") or "null")
        except (TypeError, ValueError):
            parent_snapshot = None
        try:
            parent_items = json.loads(parent_grade.get("points_json") or "[]")
        except (TypeError, ValueError):
            parent_items = []
        if not isinstance(parent_items, list):
            parent_items = []
    snapshot = parent_snapshot if isinstance(parent_snapshot, dict) else local_topics.build_snapshot(topic, task)
    try:
        if mode == "self_eval":
            if parent_grade and revised_item_id:
                # 自评补写：仅改指定项，其余沿用原判
                self_items = p.get("self_items") if isinstance(p.get("self_items"), dict) else {}
                revised_eval = local_topics.evaluate_self(snapshot, answer, self_items)
                target = next((it for it in revised_eval["items"]
                               if str(it.get("item_id")) == revised_item_id), None)
                if not target:
                    return {"ok": False, "error": "评分项不存在"}
                merged = []
                for old in parent_items:
                    if str(old.get("item_id") or old.get("id")) == revised_item_id:
                        merged.append(target)
                    else:
                        merged.append(old)
                summary = local_topics._summarize_items(merged)
                result = {
                    "source": "self_eval", "source_label": "离线清单自评",
                    "mode": "self_eval", **summary, "items": merged,
                    "weak_points": local_topics._weak_points_from_items(merged),
                    "review_scope": "item", "revised_item_id": revised_item_id,
                    "review_note": f"仅复核受影响项「{target.get('name', '')}」，其余项沿用原判",
                }
            else:
                result = local_topics.evaluate_self(
                    snapshot, answer, p.get("self_items") if isinstance(p.get("self_items"), dict) else {})
        elif parent_grade:
            result = local_topics.evaluate_revision(
                snapshot, answer, revised_item_id, parent_items,
                evidence_quotes=evidence_quotes, full_review=force_full or not revised_item_id)
        else:
            result = local_topics.evaluate_snapshot(snapshot, answer, evidence_quotes=evidence_quotes)
    except local_topics.LocalTopicError as exc:
        return {"ok": False, "error": str(exc)}

    category = snapshot.get("category") or task.get("category") or ""
    points_json = json.dumps(result["items"], ensure_ascii=False)
    dims_json = json.dumps(_capability_summary(result["items"]), ensure_ascii=False)
    snapshot_json = json.dumps(snapshot, ensure_ascii=False)
    markdown = _markdown(snapshot, result)
    try:
        gid = db.save_essay_grade(
            category, snapshot.get("question") or task.get("question") or "",
            answer, int(snapshot.get("full_score") or 10), markdown,
            score=float(result["score"]), level=result.get("source_label", ""),
            points_json=points_json, dims_json=dims_json,
            task_id=task_id, topic_id=topic["id"],
            material_id=snapshot.get("material_id", ""),
            material_version=int(snapshot.get("material_version") or 1),
            checklist_version=int(snapshot.get("checklist_version") or 1),
            submission_id=sid, source=result.get("source", "local_checklist"),
            snapshot_json=snapshot_json,
            parent_submission_id=parent_sid, revised_item_id=revised_item_id,
            hint_used=hint_used, review_scope=result.get("review_scope", "full"))
    except sqlite3.IntegrityError:
        # 并发双击：唯一索引保证只落一份批改，返回已存在记录
        existing = db.get_essay_grade_by_submission(sid)
        if existing:
            return grade_detail(existing, replayed=True)
        return {"ok": False, "error": "提交冲突，请重试"}
    version = 1
    if parent_grade:
        psub = parent_detail.get("submission") if parent_detail else None
        if psub:
            version = int(psub.get("version") or 1) + 1
    db.save_topic_submission(
        sid, task_id, topic_id=topic["id"],
        material_id=snapshot.get("material_id", ""),
        material_version=int(snapshot.get("material_version") or 1),
        checklist_version=int(snapshot.get("checklist_version") or 1),
        answer=answer, hint_used=hint_used, mode=mode,
        parent_submission_id=parent_sid, revised_item_id=revised_item_id,
        version=version, grade_id=gid)
    db.update_topic_submission_grade(sid, gid)
    # 失分入队：补写只记被复核项，避免未修改项重复累计
    weak_to_record = result.get("weak_points") or []
    if parent_grade and result.get("review_scope") == "item":
        weak_to_record = [w for w in weak_to_record
                          if str(w.get("point_id") or "") == revised_item_id]
    if parent_grade and result.get("review_scope") == "full":
        # 全文复核：仅记录状态变差或新出现的失分，避免原样重复计
        prev_status = {str(it.get("item_id") or it.get("id")): it.get("status")
                       for it in parent_items if isinstance(it, dict)}
        weak_to_record = [
            w for w in weak_to_record
            if prev_status.get(str(w.get("point_id") or "")) != "缺失"
            or w.get("status") == "缺失"
        ]
    created = db.record_essay_weak_points(
        gid, category, weak_to_record,
        context={"task_id": task_id, "topic_id": topic["id"],
                 "material_id": snapshot.get("material_id", ""),
                 "submission_id": sid})
    row = db.get_essay_grade(gid)
    out = grade_detail(row, replayed=False)
    out["review_note"] = result.get("review_note", "")
    out["weak_points_created"] = len(created)
    return out


def topic_history(task_id: str = "", topic_id: str = "", limit: int = 50) -> dict:
    rows = db.list_essay_grades(limit=max(1, min(200, int(limit or 50))))
    items = []
    for r in rows:
        if task_id and r.get("task_id") != task_id:
            continue
        if topic_id and r.get("topic_id") != topic_id:
            continue
        if not task_id and not topic_id and not r.get("task_id"):
            continue
        points = []
        try:
            points = json.loads(r.get("points_json") or "[]")
        except (TypeError, ValueError):
            points = []
        pending_full = sum(float(it.get("full") or 0) for it in points
                           if isinstance(it, dict) and it.get("pending"))
        display = f"{float(r.get('score') or 0):g}/{float(r.get('total_score') or 10):g}"
        if pending_full:
            display += f"（另有 {pending_full:g} 分待核）"
        items.append({
            "grade_id": r["id"], "task_id": r.get("task_id", ""),
            "topic_id": r.get("topic_id", ""),
            "submission_id": r.get("submission_id", ""),
            "parent_submission_id": r.get("parent_submission_id", ""),
            "revised_item_id": r.get("revised_item_id", ""),
            "review_scope": r.get("review_scope", ""),
            "score": float(r.get("score") or 0),
            "total_score": float(r.get("total_score") or 10),
            "pending_full": round(pending_full, 2),
            "score_display": display,
            "source": r.get("source", ""),
            "source_label": source_label(
                r.get("source", ""), int(r.get("checklist_version") or 0),
                r.get("level", "")),
            "checklist_version": int(r.get("checklist_version") or 0),
            "question": r.get("question", ""),
            "created_at": r.get("created_at") or 0,
        })
    return {"ok": True, "items": items, "total": len(items)}


def weak_detail_extended(wid: int) -> dict | None:
    d = db.get_essay_weak_detail(wid)
    if not d:
        return None
    d["ok"] = True
    return d

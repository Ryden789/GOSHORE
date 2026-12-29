"""EXAM-P1-002 双考日程、换题复测与分目标周报服务（桌面/移动共用）。

职责：
  * 双目标日期/来源解析、滚动计划、过期归档、两考冲突；
  * 每日分钟预算排期（到期复习优先、共通先扣、2∶1 分配、完整材料组顺延）；
  * 稳定任务标识、生成版本、重生成只替换未开始未锁定任务、幂等；
  * 换题复测候选（同能力考点、留卷/历史/材料排除、普通训练单列）；
  * 练习事件记录与分目标周报指标。

所有状态写入个人库（按账号隔离）；纯算法在 `app.planner`。
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json

from . import db, exam_targets, local_topics, planner

DEFAULT_DAILY_MINUTES = 45
DEFAULT_RATIO = (2, 1)
MOCK_MINUTES = 120

# 申论/地方专题任务按文种估算分钟（无个人样本时）
ESSAY_DOC_MINUTES = {
    "通知": 20, "应用文": 20, "执行清单": 10, "提纲": 10,
    "分析建议": 25, "对策": 20, "执法服务": 20, "评估建议": 20,
}
ESSAY_RETEST_MINUTES = 9


# ---------------- 目标与日期 ----------------

def resolve_targets(settings: dict | None) -> dict:
    st = settings if isinstance(settings, dict) else {}
    cur = st.get("exam_targets") if isinstance(st.get("exam_targets"), dict) else {}
    tg = exam_targets.normalize_targets(cur)
    active = [tg["primary"]] + ([tg["secondary"]] if tg.get("secondary") else [])
    return {
        "primary": tg["primary"],
        "secondary": tg.get("secondary") or "",
        "active": active,
        "papers": dict(tg.get("papers") or {}),
        "years": dict(tg.get("years") or {}),
        "dates": dict(tg.get("dates") or {}),
        "date_sources": dict(tg.get("date_sources") or {}),
    }


def settings_patch_from_payload(payload: dict, settings: dict) -> dict:
    """把入参里的 targets/exam_dates/ratio 归一成设置补丁（不传则不动）。"""
    patch: dict = {}
    cur = settings.get("exam_targets") if isinstance(settings.get("exam_targets"), dict) \
        else exam_targets.default_targets()
    raw = dict(cur)
    changed = False
    if isinstance(payload.get("targets"), dict):
        t_in = payload["targets"]
        for k in ("primary", "secondary", "papers", "years", "dates", "date_sources"):
            if k in t_in:
                raw[k] = t_in[k]
        changed = True
    if isinstance(payload.get("exam_dates"), dict):
        dates = dict(raw.get("dates") or {})
        sources = dict(raw.get("date_sources") or {})
        for t, d in payload["exam_dates"].items():
            dates[t] = d
            if not d:
                sources[t] = "unknown"
            elif str(sources.get(t) or "") in ("", "unknown"):
                sources[t] = "user"
        raw["dates"] = dates
        raw["date_sources"] = sources
        changed = True
    if isinstance(payload.get("date_sources"), dict):
        sources = dict(raw.get("date_sources") or {})
        sources.update(payload["date_sources"])
        raw["date_sources"] = sources
        changed = True
    if changed:
        patch["exam_targets"] = exam_targets.normalize_targets(raw)
    if payload.get("daily_minutes") is not None:
        try:
            patch["plan_daily_minutes"] = max(5, min(600, int(payload["daily_minutes"])))
        except (TypeError, ValueError):
            pass
    if payload.get("ratio") is not None:
        try:
            r = payload["ratio"]
            p, s = int(r[0]), int(r[1])
            if p > 0 and s > 0:
                patch["plan_ratio"] = [p, s]
        except (TypeError, ValueError, IndexError):
            pass
    return patch


def _parse_date(s: str):
    try:
        return _dt.date.fromisoformat(str(s or "").strip())
    except (ValueError, TypeError):
        return None


def _horizon_for(days: int, exam_date: str, today: _dt.date) -> int:
    d = _parse_date(exam_date)
    if not d or d <= today:
        return max(1, int(days))
    return max(1, min(int(days), (d - today).days))


def detect_conflicts(targets: dict, today: _dt.date) -> list[dict]:
    """两场考试临近（<=3 天）或同日 → 列出冲突与可选处理。"""
    active = targets.get("active") or []
    dates = targets.get("dates") or {}
    dated = [(t, _parse_date(dates.get(t))) for t in active]
    dated = [(t, d) for t, d in dated if d and d >= today]
    if len(dated) < 2:
        return []
    (t1, d1), (t2, d2) = dated[0], dated[1]
    gap = abs((d1 - d2).days)
    if gap > 3:
        return []
    return [{
        "targets": [t1, t2], "dates": {t1: d1.isoformat(), t2: d2.isoformat()},
        "gap_days": gap,
        "options": ["keep_primary", "keep_secondary", "reschedule_secondary"],
        "message": f"两场考试相隔 {gap} 天（{d1.isoformat()} / {d2.isoformat()}），"
                   f"考前模考时段冲突：可保留主攻一场，或为第二目标另选时段",
    }]


# ---------------- 用时估计 ----------------

def estimate_minutes(conn, module: str, kind: str = "first") -> dict:
    """个人用时估计：最近 30 次同模块独立作答有效用时中位数，少于 5 次标样本不足。"""
    default = planner.DEFAULT_MIN_PER_Q.get(module, 1.0)
    try:
        rows = conn.execute(
            "SELECT actual_minutes, meta_json FROM plan_events"
            " WHERE module=? AND independent=1 AND actual_minutes>0"
            " ORDER BY occurred_at DESC, event_id DESC LIMIT 30",
            (str(module or ""),)).fetchall()
    except Exception:  # noqa: BLE001
        rows = []
    vals: list[float] = []
    for r in rows:
        try:
            meta = json.loads(r["meta_json"] or "{}")
        except (TypeError, ValueError):
            meta = {}
        if meta.get("paused") or meta.get("abnormal") or meta.get("background"):
            continue        # 暂停/切后台/异常中断剔除
        try:
            v = float(r["actual_minutes"] or 0)
        except (TypeError, ValueError):
            v = 0.0
        if v > 0:
            vals.append(v)
    vals = vals[:30]
    if len(vals) < 5:
        return {"minutes": default, "samples": len(vals), "insufficient": True,
                "label": "样本不足", "source": "默认时长"}
    vals.sort()
    mid = len(vals) // 2
    med = vals[mid] if len(vals) % 2 else (vals[mid - 1] + vals[mid]) / 2
    return {"minutes": round(med, 2), "samples": len(vals), "insufficient": False,
            "label": "个人中位数", "source": f"最近 {len(vals)} 次独立作答"}


def _per_q_map(conn) -> dict[str, float]:
    out = {}
    for m in planner.BUDGET_MODULE_ORDER:
        est = estimate_minutes(conn, m)
        out[m] = float(est["minutes"] or 1.0)
    return out


# ---------------- 候选题（目标内） ----------------

def _essay_candidates(conn, target: str, paper: str, priority: int = 5) -> list[dict]:
    """地方专题中属于该目标/卷别的申论任务（各用自身材料与分值）。"""
    out: list[dict] = []
    try:
        topics = local_topics.list_topics()
    except Exception:  # noqa: BLE001
        return out
    for topic in topics:
        mat = topic.get("material") or {}
        for task in topic.get("tasks") or []:
            if str(task.get("target") or "") != target:
                continue
            if paper and str(task.get("paper") or "") and str(task.get("paper")) != paper:
                continue
            doc_type = str(task.get("doc_type") or task.get("title") or "")
            mins = ESSAY_DOC_MINUTES.get(doc_type, 20)
            out.append({
                "module": "申论",
                "title": str(task.get("title") or ""),
                "kaodian": doc_type,
                "n": 1,
                "minutes": mins,
                "priority": priority,
                "kind": "essay",
                "purpose": "专题写作",
                "task_ref": str(task.get("id") or ""),
                "material_group": "",
                "meta": {
                    "topic_id": topic.get("id", ""),
                    "material_id": mat.get("id", ""),
                    "material_title": mat.get("title", ""),
                    "full_score": float(task.get("full_score", 10) or 10),
                    "capabilities": [str(it.get("capability") or "")
                                     for it in task.get("items") or []],
                },
            })
    return out


def build_target_candidates(conn, target: str, paper: str, year: str,
                            radar: list[dict], budget: int,
                            day_index: int = 0) -> list[dict]:
    """按年度模板占比 × 弱项系数，为一个目标生成当日候选题块。"""
    cfg = exam_targets.template_for(target, paper, year)
    cands: list[dict] = []
    if cfg.get("ok") and cfg.get("parts"):
        shares = planner.template_shares(cfg["parts"], radar)
        per_q = _per_q_map(conn)
        blocks = planner.module_minutes(shares, budget, per_q)
        # 分额越大越先排；同分额按固定模块顺序
        blocks.sort(key=lambda b: (-b["share"], planner.BUDGET_MODULE_ORDER.index(b["module"])
                                   if b["module"] in planner.BUDGET_MODULE_ORDER else 99))
        for i, b in enumerate(blocks):
            cands.append({
                "module": b["module"], "n": b["n"], "minutes": b["minutes"],
                "kaodian": "", "priority": i, "kind": "practice",
                "purpose": "弱项强化", "share": b["share"],
                "meta": {"template_year": cfg.get("year", ""),
                         "template_verified": bool(cfg.get("verified", True)),
                         "per_q": b["per_q"]},
            })
    # 申论专题任务：综应弱或未练时优先，否则排在客观题之后
    essay_rate = next((r.get("rate") for r in (radar or [])
                       if r.get("module") == "综应"), None)
    essay_pri = 0 if (essay_rate is None or float(essay_rate) < 0.7) else len(cands) + 2
    cands.extend(_essay_candidates(conn, target, paper, priority=essay_pri))
    return cands


# ---------------- 共通任务与复测 ----------------

def collect_common_tasks(conn, targets: dict, today: _dt.date,
                         horizon: int = 14) -> list[dict]:
    """到期复习优先；再按近 14 天首答错题生成延迟复测（+2 天到期）。"""
    active = targets.get("active") or []
    out: list[dict] = []
    # 1) 到期错题（每道 3 分钟，含复盘）
    try:
        due = db.due_reviews()
    except Exception:  # noqa: BLE001
        due = []
    if due:
        by_mod: dict[str, list] = {}
        for d in due:
            by_mod.setdefault(str(d.get("module") or "错题"), []).append(d)
        for mod, docs in by_mod.items():
            out.append({
                "day": today.isoformat(),
                "module": mod, "n": len(docs), "minutes": 3 * len(docs),
                "kaodian": "", "kind": "review", "purpose": "到期复习",
                "priority": 0, "task_ref": json.dumps(
                    [int(d.get("doc_id") or d.get("id") or 0) for d in docs]),
                "meta": {"review_docs": len(docs), "reason": "到期错题优先"},
            })
    # 2) 延迟复测（首答答错后约 2 天到期）
    try:
        evs = conn.execute(
            "SELECT * FROM plan_events WHERE kind='first' AND correct=0"
            " ORDER BY occurred_at DESC LIMIT 100").fetchall()
    except Exception:  # noqa: BLE001
        evs = []
    done_retests = set()
    try:
        for r in conn.execute(
                "SELECT task_ref FROM plan_tasks WHERE kind='retest'").fetchall():
            done_retests.add(str(r["task_ref"] or ""))
    except Exception:  # noqa: BLE001
        done_retests = set()
    seen_keys: set[str] = set()
    for r in evs:
        ev = db._plan_event_dict(r)
        key = f"{ev.get('module')}|{ev.get('kaodian')}|{ev.get('capability')}|{ev.get('doc_id')}"
        if key in seen_keys or key in done_retests:
            continue
        seen_keys.add(key)
        try:
            base = _dt.date.fromisoformat(str(ev.get("local_day") or ""))
        except ValueError:
            base = today
        due_day = base + _dt.timedelta(days=2)
        if due_day < today:
            due_day = today
        if (due_day - today).days >= horizon:
            continue
        tgs = ev.get("targets") or ([ev.get("target")] if ev.get("target") else [])
        tgs = [t for t in tgs if t in active] or list(active)
        is_common = len(tgs) > 1
        out.append({
            "day": due_day.isoformat(),
            "module": ev.get("module") or "资料分析",
            "n": 1, "minutes": ESSAY_RETEST_MINUTES,
            "kaodian": ev.get("kaodian") or "",
            "kind": "retest", "purpose": "延迟复测",
            "priority": 0, "task_ref": key,
            "targets": tgs, "target_key": "common" if is_common else tgs[0],
            "common": is_common,
            "meta": {"capability": ev.get("capability") or "",
                     "origin_event": ev.get("event_id") or "",
                     "origin_doc_id": ev.get("doc_id") or 0,
                     "stage": "delay_retest"},
        })
    return out


# ---------------- 换题复测候选 ----------------

def retest_candidates(origin_doc_id: int = 0, module: str = "", kaodian: str = "",
                      target: str = "", paper: str = "", year: str = "",
                      difficulty: str = "", capability: str = "",
                      task_id: str = "", limit: int = 10) -> dict:
    """换题复测候选：同能力考点 + 允许题源难度，排除原题/已练材料/留卷保护。"""
    conn = db.connect()
    try:
        origin = None
        if origin_doc_id:
            origin = conn.execute(
                f"SELECT id, qid, title, {db._eff_module_sql()} module, kaodian,"
                " difficulty, exam, material_fp FROM documents WHERE id=?",
                (int(origin_doc_id),)).fetchone()
        if origin is not None:
            module = module or str(origin["module"] or "")
            kaodian = kaodian or str(origin["kaodian"] or "")
            difficulty = difficulty or str(origin["difficulty"] or "")
        # 申论跨材料复测：按能力匹配地方专题任务
        if not module and capability:
            tasks = local_topics.find_tasks_by_capability(capability)
            return {
                "ok": True, "kind": "essay", "origin_doc_id": int(origin_doc_id or 0),
                "capability": capability,
                "candidates": tasks[:limit],
                "ordinary_training": [],
                "protected_excluded": 0,
                "excluded": {"same_qid": 0, "same_material": 0,
                             "protected": 0, "missing_relation": 0, "hinted": 0},
                "message": "" if tasks else "暂无可独立复测的题",
            }
        if not module:
            return {"ok": False, "error": "缺少复测模块或原题"}

        hist = db._history_sets(conn)
        protected = db.protected_doc_ids(conn)
        names = db._allowed_exam_names(conn, target, paper, year)
        if names is not None and not names:
            return {"ok": True, "kind": "objective", "candidates": [],
                    "ordinary_training": [], "protected_excluded": 0,
                    "excluded": {"same_qid": 0, "same_material": 0,
                                 "protected": 0, "missing_relation": 0, "hinted": 0},
                    "message": "当前题源范围内没有可用的换题候选"}
        where = ["d.kind='真题'"]
        args: list = []
        frag, margs = db._module_where(module, "d")
        where.append(frag)
        args.extend(margs)
        big = (kaodian or "").split(" / ")[0].strip()
        if big:
            where.append("d.kaodian LIKE ?")
            args.append(big + "%")
        exam_sql, exam_args = db._exam_in_clause(names, "d.exam")
        args.extend(exam_args)
        rows = conn.execute(
            f"""SELECT d.id, d.qid, d.title, d.kaodian, d.difficulty, d.exam,
                       d.material_fp, {db._eff_module_sql('d')} module
                FROM documents d WHERE {' AND '.join(where)}""",
            tuple(args)).fetchall()

        # 提示后作答的记录：对应题不再作为独立复测优先项（归辅助）
        hinted_docs: set[int] = set()
        try:
            for r in conn.execute(
                    "SELECT doc_id FROM plan_events WHERE hint_used=1 AND doc_id>0"):
                hinted_docs.add(int(r["doc_id"] or 0))
        except Exception:  # noqa: BLE001
            hinted_docs = set()

        origin_qid = str(origin["qid"] or "").strip() if origin is not None else ""
        origin_id = int(origin["id"]) if origin is not None else int(origin_doc_id or 0)
        origin_fp = str(origin["material_fp"] or "").strip() if origin is not None else ""
        excluded = {"same_qid": 0, "same_material": 0, "protected": 0,
                    "missing_relation": 0, "hinted": 0}
        ordinary: list[dict] = []
        eligible: list[dict] = []
        protected_in_scope = 0
        for r in rows:
            did = int(r["id"])
            qid = str(r["qid"] or "").strip()
            fp = str(r["material_fp"] or "").strip()
            is_origin = did == origin_id or (origin_qid and qid and qid == origin_qid)
            if is_origin or (qid and (qid in hist["qids"] or did in hist["ids"])):
                excluded["same_qid"] += 1
                continue
            if (fp and (fp in hist["fps"] or fp == origin_fp)):
                excluded["same_material"] += 1
                continue
            if did in protected:
                excluded["protected"] += 1
                protected_in_scope += 1
                continue
            # 题号或材料关系无法核对 → 普通训练单列，不冒充独立复测
            missing_rel = (not qid) or (module == "资料分析" and not fp)
            item = {
                "doc_id": did, "qid": qid, "title": r["title"] or "",
                "module": r["module"] or module, "kaodian": r["kaodian"] or "",
                "difficulty": r["difficulty"] or "", "exam": r["exam"] or "",
                "material_fp": fp,
                "independent": did not in hinted_docs,
            }
            if missing_rel:
                excluded["missing_relation"] += 1
                item["reason"] = "题号或材料关系无法核对，标为普通训练"
                ordinary.append(item)
                continue
            eligible.append(item)

        # 排序：独立首答 > 难度相近 > 资料完整
        want_diff = difficulty or (str(origin["difficulty"] or "") if origin is not None else "")
        eligible.sort(key=lambda x: (
            0 if x["independent"] else 1,
            0 if (want_diff and x["difficulty"] == want_diff) else 1,
            0 if x["material_fp"] else 1,
            x["doc_id"]))
        cands = eligible[:max(1, int(limit))]
        for c in cands:
            c["reason"] = "独立首答可用，能力与考点匹配"
        msg = ""
        if not cands:
            msg = "暂无可独立复测的题"
            if protected_in_scope:
                msg += f"（受留卷保护排除 {protected_in_scope} 道）"
        return {
            "ok": True, "kind": "objective", "module": module,
            "kaodian": kaodian, "origin_doc_id": origin_id,
            "candidates": cands, "ordinary_training": ordinary[:max(1, int(limit))],
            "protected_excluded": protected_in_scope,
            "excluded": excluded,
            "message": msg,
        }
    finally:
        conn.close()


def essay_retest(task_id: str = "", capability: str = "") -> dict:
    """申论换材料复测：两套任务各用自身材料与分值，返回匹配能力项。"""
    topic = task = None
    if task_id:
        topic, task = local_topics.get_task(task_id)
    caps: list[str] = []
    if task:
        caps = [str(it.get("capability") or "") for it in task.get("items") or []]
    if capability and capability not in caps:
        caps = [capability] + caps
    caps = [c for c in dict.fromkeys(caps) if c]
    out: list[dict] = []
    seen: set[str] = set()
    for cap in caps:
        for t in local_topics.find_tasks_by_capability(
                cap, exclude_topic_id=str(topic.get("id") or "") if topic else ""):
            if t["task_id"] in seen:
                continue
            seen.add(t["task_id"])
            t2, task2 = local_topics.get_task(t["task_id"])
            mat = (t2 or {}).get("material") or {}
            items = [it for it in (task2 or {}).get("items") or []
                     if str(it.get("capability") or "") == cap]
            out.append({
                **t,
                "capability": cap,
                "material_id": mat.get("id", ""),
                "material_title": mat.get("title", ""),
                "material_version": int(mat.get("version") or 1),
                "full_score": float((task2 or {}).get("full_score", 10) or 10),
                "capability_full": round(sum(float(it.get("full") or 0) for it in items), 2),
                "capability_items": [
                    {"id": it.get("id"), "name": it.get("name"),
                     "full": float(it.get("full") or 0)} for it in items],
                "note": "两套任务各用自身材料与分值",
            })
    return {
        "ok": True, "origin_task_id": task_id, "capabilities": caps,
        "candidates": out,
        "message": "" if out else "暂无可独立复测的题",
    }


# ---------------- 计划生成 ----------------

def _task_id_for(generation_id: str, seq: int, t: dict) -> str:
    raw = f"{generation_id}|{seq}|{t.get('day')}|{t.get('target_key')}|{t.get('module')}|{t.get('kind')}|{t.get('title') or ''}"
    return "pt-" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:14]


def _normalize_task(t: dict, generation_id: str, seq: int) -> dict:
    out = dict(t)
    out.setdefault("task_id", _task_id_for(generation_id, seq, out))
    out.setdefault("generation_id", generation_id)
    out.setdefault("targets", [out["target_key"]] if out.get("target_key") and
                   out["target_key"] != "common" else [])
    out.setdefault("common", bool(out.get("common")))
    out.setdefault("kind", "practice")
    out.setdefault("purpose", "")
    out.setdefault("kaodian", "")
    out.setdefault("n", 0)
    out.setdefault("minutes", 0)
    out.setdefault("locked", False)
    out.setdefault("done", False)
    out.setdefault("status", "planned")
    out.setdefault("source", "generated")
    out.setdefault("order_idx", seq)
    return out


def _replacement_filter(existing: list[dict], replace_targets: list[str]) -> list[str]:
    """返回需要删除的旧任务 task_id：只删目标内未开始、未完成、未锁定、非手动的任务；
    共通任务仍被另一目标引用时保留。"""
    rep = set(replace_targets)
    remove: list[str] = []
    for t in existing:
        if t.get("done") or t.get("locked") or float(t.get("started_at") or 0) > 0:
            continue
        if str(t.get("source") or "") == "manual":
            continue
        if str(t.get("status") or "") in ("started", "done", "archived"):
            continue
        tgs = set(t.get("targets") or [])
        if not (tgs & rep):
            continue
        if t.get("common") and len(tgs) > len(tgs & rep):
            continue        # 仍被另一目标引用 → 保留
        remove.append(t["task_id"])
    return remove


def generate(payload: dict, settings: dict, today: _dt.date | None = None,
             legacy_builder=None) -> dict:
    """生成双考日程。不传 daily_minutes 时回落旧题量算法（保持旧接口行为）。

    payload 关键字段：days, daily_n, exam_date, daily_minutes, ratio,
    replace_target, preview, generation_id, idempotency_key, mock_enabled,
    continue_after_exam, common_tasks, candidates（测试/预览注入）,
    start_day。
    """
    payload = payload or {}
    today = today or _parse_date(payload.get("start_day") or "") or _dt.date.today()
    daily_minutes = payload.get("daily_minutes")
    if daily_minutes in (None, "") and payload.get("dual"):
        daily_minutes = settings.get("plan_daily_minutes")
    if daily_minutes in (None, ""):
        # 旧题量方式：沿用原算法（单目标/五模块），旧接口行为不变
        return _generate_legacy(payload, settings, today, legacy_builder)
    try:
        daily_minutes = max(5, min(600, int(daily_minutes or DEFAULT_DAILY_MINUTES)))
    except (TypeError, ValueError):
        daily_minutes = DEFAULT_DAILY_MINUTES

    ratio = payload.get("ratio") or settings.get("plan_ratio") or list(DEFAULT_RATIO)
    try:
        ratio = (int(ratio[0]), int(ratio[1]))
        if ratio[0] <= 0 or ratio[1] <= 0:
            ratio = DEFAULT_RATIO
    except (TypeError, ValueError, IndexError):
        ratio = DEFAULT_RATIO

    days = max(1, min(60, int(payload.get("days") or 14)))
    replace_target = str(payload.get("replace_target") or "").strip()
    idem = str(payload.get("idempotency_key") or payload.get("generation_id") or "").strip()
    preview = bool(payload.get("preview"))
    mock_enabled = bool(payload.get("mock_enabled", False))
    continue_after = bool(payload.get("continue_after_exam"))

    # 幂等：同一幂等键直接返回已生成版本
    if idem and not preview:
        gen = db.find_plan_generation_by_key(idem)
        if gen:
            tasks = db.list_study_plan()
            return {"ok": True, "replayed": True, "generation_id": gen["generation_id"],
                    "tasks": tasks, "items": tasks,
                    "days": (gen.get("summary") or {}).get("days") or [],
                    "summary": (gen.get("summary") or {}).get("summary") or {},
                    "targets": (gen.get("summary") or {}).get("targets") or {},
                    "deferred": (gen.get("summary") or {}).get("deferred") or [],
                    "gaps": (gen.get("summary") or {}).get("gaps") or [],
                    "conflicts": (gen.get("summary") or {}).get("conflicts") or [],
                    "archived": (gen.get("summary") or {}).get("archived") or [],
                    "rolling": (gen.get("summary") or {}).get("rolling") or []}

    targets = resolve_targets(settings)
    active = list(targets["active"])
    archived: list[dict] = []
    rolling: list[str] = []
    exam_dates: dict[str, str] = {}
    gen_targets: list[str] = []
    for tg in active:
        d = _parse_date(targets["dates"].get(tg))
        if d and d < today:
            archived.append({"target": tg, "exam_date": d.isoformat(),
                             "reason": "考试日期已过，已归档历史；如需继续备考请选择继续"})
            if not continue_after:
                if not preview:
                    db.archive_plan_tasks(tg, today.isoformat())
                continue
        if d:
            exam_dates[tg] = d.isoformat()
        else:
            rolling.append(tg)
        gen_targets.append(tg)
    if replace_target:
        gen_targets = [t for t in gen_targets if t == replace_target] or gen_targets
    if not gen_targets:
        return {"ok": True, "replayed": False, "generation_id": "",
                "tasks": [], "items": [], "days": [], "summary": {},
                "deferred": [], "gaps": [], "conflicts": [],
                "archived": archived, "rolling": rolling,
                "message": "所有目标考试日期已过，已归档；如需继续备考请勾选继续"}

    horizon = max(_horizon_for(days, exam_dates.get(tg, ""), today) for tg in gen_targets) \
        if exam_dates else days
    conflicts = detect_conflicts({**targets, "active": gen_targets}, today)

    conn = db.connect()
    try:
        radar = db.ability_radar()
        common_tasks = payload.get("common_tasks")
        if common_tasks is None:
            common_tasks = collect_common_tasks(conn, {**targets, "active": gen_targets},
                                                today, horizon)
        candidates_override = payload.get("candidates")
        # 每日候选：按目标预算（扣除共通后）动态计算
        candidates_by_target: dict[str, list[dict]] = {}
        if isinstance(candidates_override, dict):
            for tg in gen_targets:
                candidates_by_target[tg] = list(candidates_override.get(tg) or [])
        else:
            common_total = sum(int(c.get("minutes") or 0) for c in common_tasks)
            alloc, _ = planner.split_budget(daily_minutes, common_total, gen_targets, ratio)
            for tg in gen_targets:
                candidates_by_target[tg] = build_target_candidates(
                    conn, tg, targets["papers"].get(tg, ""), targets["years"].get(tg, ""),
                    radar, int(alloc.get(tg, 0)))
    finally:
        conn.close()

    plan = planner.build_budget_plan(
        today, horizon, daily_minutes, gen_targets, common_tasks,
        candidates_by_target, ratio=ratio, exam_dates=exam_dates,
        mock_minutes=MOCK_MINUTES, mock_enabled=mock_enabled)

    gen_id = str(payload.get("generation_id") or "").strip() or (
        "gen-" + hashlib.sha1(
            f"{idem}|{today.isoformat()}|{days}|{daily_minutes}|{ratio}|{replace_target}"
            .encode()).hexdigest()[:12])
    new_tasks: list[dict] = []
    seq = 0
    for day_sum in plan["days"]:
        for t in day_sum["tasks"]:
            nt = _normalize_task(t, gen_id, seq)
            # 复测/复习任务由共通收集，保持归属与用途
            new_tasks.append(nt)
            seq += 1

    existing = db.list_study_plan()
    replace_targets = gen_targets
    remove_ids = _replacement_filter(existing, replace_targets)
    kept = [t for t in existing if t["task_id"] not in set(remove_ids)]

    days_summary = []
    for d in plan["days"]:
        days_summary.append({
            "day": d["day"], "budget": d["budget"],
            "common_minutes": d["common_minutes"],
            "allocations": d["allocations"], "coverage": d["coverage"],
            "deferred": d["deferred"], "gaps": d["gaps"],
        })
    all_conflicts = conflicts + [
        c for c in plan["conflicts"]
        if not any(c.get("day") == x.get("day") and c.get("targets") == x.get("targets")
                   for x in conflicts)]
    summary = {
        "days": days_summary,
        "summary": db.study_plan_summary(today.isoformat()),
        "targets": targets,
        "deferred": plan["deferred"], "gaps": plan["gaps"],
        "conflicts": all_conflicts, "archived": archived,
        "rolling": rolling,
    }
    if preview:
        preview_tasks = kept + new_tasks
        return {"ok": True, "preview": True, "replayed": False,
                "generation_id": gen_id, "tasks": preview_tasks,
                "items": preview_tasks, "new_tasks": new_tasks,
                "affected": remove_ids, "days": days_summary,
                "summary": summary["summary"], "targets": targets,
                "deferred": plan["deferred"], "gaps": plan["gaps"],
                "conflicts": all_conflicts, "archived": archived,
                "rolling": rolling}

    # 写入：先记录旧计划差异，再删旧插新（作答事件保留）
    version = len(db.list_plan_generations(100)) + 1
    db.save_plan_generation(gen_id, gen_targets, {
        "days": days, "daily_minutes": daily_minutes, "ratio": list(ratio),
        "replace_target": replace_target, "start_day": today.isoformat(),
    }, summary, idempotency_key=idem or gen_id)
    db.delete_plan_tasks(remove_ids)
    db.insert_plan_tasks(new_tasks, gen_id, plan_version=version)
    current = db.list_study_plan()
    summary["summary"] = db.study_plan_summary(today.isoformat())
    return {"ok": True, "replayed": False, "generation_id": gen_id,
            "tasks": current, "items": current, "new_tasks": new_tasks,
            "affected": remove_ids, "days": days_summary,
            "summary": summary["summary"], "targets": targets,
            "deferred": plan["deferred"], "gaps": plan["gaps"],
            "conflicts": all_conflicts, "archived": archived,
            "rolling": rolling}


def _generate_legacy(payload: dict, settings: dict, today: _dt.date,
                     legacy_builder=None) -> dict:
    """旧题量方式：沿用 planner.build_plan + save_study_plan。"""
    exam_date = str(payload.get("exam_date") or settings.get("exam_date") or "").strip()
    if db.exam_days_left(exam_date) is None:
        exam_date = ""
    radar = db.ability_radar()
    pool = legacy_builder() if callable(legacy_builder) else {}
    items = planner.build_plan(
        radar, exam_date=exam_date,
        days=max(1, min(60, int(payload.get("days") or 14))),
        daily_n=max(10, min(200, int(payload.get("daily_n") or 30))),
        kaodian_pool=pool, start=today)
    n = db.save_study_plan(items)
    return {"ok": True, "legacy": True, "n": n,
            "items": db.list_study_plan(),
            "summary": db.study_plan_summary(today.isoformat()),
            "today": today.isoformat(), "exam_date": exam_date}


# ---------------- 预算变更预览 ----------------

def preview_budget_change(day: str, new_minutes: int, target: str = "") -> dict:
    """当天时间调小：保留已做/进行中/锁定/手动，预览顺延；超预算停止自动追加。"""
    tasks = [t for t in db.list_study_plan() if str(t.get("day") or "") == str(day or "")]
    if target:
        tasks = [t for t in tasks if target in (t.get("targets") or [])
                 or t.get("target_key") == target or t.get("common")]
    kept, deferred = [], []
    invested = 0.0
    budget_left = max(0, int(new_minutes or 0))
    for t in tasks:
        mins = int(t.get("minutes") or 0)
        must_keep = (t.get("done") or t.get("locked") or t.get("status") == "started"
                     or float(t.get("started_at") or 0) > 0
                     or str(t.get("source") or "") == "manual")
        if must_keep:
            kept.append(t)
            if t.get("done") or t.get("status") == "started":
                invested += mins
            budget_left -= mins
        elif mins <= budget_left:
            kept.append(t)
            budget_left -= mins
        else:
            deferred.append({
                "task_id": t["task_id"], "module": t.get("module"),
                "minutes": mins, "targets": t.get("targets") or [],
                "reason": f"需 {mins} 分钟，剩余预算 {max(0, budget_left)} 分钟，顺延到次日",
                "next_day": (_parse_date(day) + _dt.timedelta(days=1)).isoformat()
                if _parse_date(day) else "",
            })
    over = invested > float(new_minutes or 0)
    return {
        "ok": True, "day": day, "daily_minutes": int(new_minutes or 0),
        "kept": [t["task_id"] for t in kept],
        "kept_tasks": kept, "deferred": deferred,
        "invested_minutes": round(invested, 1),
        "remaining_minutes": max(0, budget_left),
        "over_budget": over,
        "auto_append_stopped": over,
        "message": ("已投入时间超过新预算，已停止自动追加；可继续当前题" if over else
                    (f"已保留 {len(kept)} 项，顺延 {len(deferred)} 项" if deferred else
                     "当前任务均在预算内")),
    }


# ---------------- 页面数据与周报 ----------------

def study_plan_payload(settings: dict, today: str = "") -> dict:
    today = today or _dt.date.today().isoformat()
    tasks = db.list_study_plan()
    archived = [t for t in db.list_study_plan(include_archived=True)
                if float(t.get("archived_at") or 0) > 0]
    targets = resolve_targets(settings)
    today_d = _parse_date(today) or _dt.date.today()
    return {
        "items": tasks, "tasks": tasks,
        "summary": db.study_plan_summary(today),
        "today": today,
        "exam_date": settings.get("exam_date", "") or "",
        "targets": targets,
        "conflicts": detect_conflicts(targets, today_d),
        "generations": db.list_plan_generations(10),
        "archived": archived,
        "ratio": list(settings.get("plan_ratio") or DEFAULT_RATIO),
        "daily_minutes": int(settings.get("plan_daily_minutes") or DEFAULT_DAILY_MINUTES),
    }


def weekly_report_payload(target: str = "all") -> dict:
    t = str(target or "all").strip()
    if t not in exam_targets.TARGETS:
        t = "all"
    return db.weekly_report(t)

"""内蒙古地方专题原创资产（EXAM-P1-001）。

独立目录 `data/local_topics/topics.json`，与真题库 `data/real_exams` 隔离：
  * 来源统一标为「原创模拟」，不进入真题索引与真题统计；
  * 沿用固定采分点硬校验：任务/材料/清单版本可追溯、分项分值合计等于满分、
    材料证据必须能定位到指定段落；
  * 提供离线清单核分、证据定位与待核标记、自评与局部补写复算（不依赖模型）。
"""
from __future__ import annotations

import copy
import json
import os
import re
from functools import lru_cache
from pathlib import Path

from . import config
from .essay_rubric import RUBRICS
from .exam_targets import TARGETS

_SOURCE_TYPE = "original_simulation"
_BANNED_SOURCE = ("官方标准答案", "官方答案", "标准答案", "官方评分标准")
_PLACEHOLDER = ("待补充", "todo", "tbd", "???")
_SCORE_EPS = 1e-6
_FULL_SCORE = 10.0
_PUNCT_RE = re.compile(r"[^\w\u4e00-\u9fff]+", re.UNICODE)
_SENT_RE = re.compile(r"[^。！？；\n]+[。！？；]?")


class LocalTopicError(RuntimeError):
    """专题资产不合规（加载/校验期抛出）。"""


def topics_dir() -> Path:
    raw = (os.environ.get("GOSHORE_LOCAL_TOPIC_DIR") or "").strip()
    if raw:
        return Path(raw).expanduser()
    user = Path(config.DATA_DIR) / "local_topics"
    if (user / "topics.json").exists():
        return user
    bundled = Path(config.BUNDLE_DIR) / "data" / "local_topics"
    if (bundled / "topics.json").exists():
        return bundled
    return user


def _norm(text: str) -> str:
    """空白与标点规范化（用于引文/关键词定位）。"""
    return _PUNCT_RE.sub("", str(text or "")).lower()


def _text(value) -> str:
    return str(value or "").strip()


def _num(value) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v <= 0 or v != v:
        return None
    return v


def _check_text(value, where: str) -> str:
    s = _text(value)
    if not s or any(h in s.lower() for h in _PLACEHOLDER):
        raise LocalTopicError(f"{where} 为空或仍是占位符（{value!r}）")
    return s


def _validate_item(item: dict, task: dict, para_map: dict, tag: str) -> None:
    if not isinstance(item, dict):
        raise LocalTopicError(f"{tag} 评分项不是对象")
    _check_text(item.get("id"), f"{tag} 的 id")
    _check_text(item.get("name"), f"{tag} 的 name")
    full = _num(item.get("full"))
    if full is None:
        raise LocalTopicError(f"{tag} 的 full 必须是正数")
    _check_text(item.get("capability"), f"{tag} 的 capability")
    _check_text(item.get("missing_example"), f"{tag} 的 missing_example")
    pids = item.get("evidence_paragraphs")
    if not isinstance(pids, list) or not pids:
        raise LocalTopicError(f"{tag} 缺 evidence_paragraphs")
    for pid in pids:
        if str(pid) not in para_map:
            raise LocalTopicError(f"{tag} 证据段落 {pid!r} 不在材料中")
    quote = _check_text(item.get("evidence_quote"), f"{tag} 的 evidence_quote")
    nq = _norm(quote)
    if not nq:
        raise LocalTopicError(f"{tag} 的 evidence_quote 规范化后为空")
    if not any(nq in _norm(para_map[str(pid)]) for pid in pids):
        raise LocalTopicError(f"{tag} 的 evidence_quote 无法定位到指定段落")
    groups = item.get("groups")
    if not isinstance(groups, list) or not groups:
        raise LocalTopicError(f"{tag} 缺 groups（离线核分动作组）")
    for g in groups:
        if not isinstance(g, list) or not [x for x in g if _norm(x)]:
            raise LocalTopicError(f"{tag} 的 groups 每项必须是非空关键词数组")


def _validate_topic(topic: dict) -> None:
    if not isinstance(topic, dict):
        raise LocalTopicError("专题不是对象")
    tid = _check_text(topic.get("id"), "专题 id")
    _check_text(topic.get("title"), f"{tid} title")
    _check_text(topic.get("review_date"), f"{tid} review_date")
    source = topic.get("source")
    if not isinstance(source, dict):
        raise LocalTopicError(f"{tid} 缺 source")
    _check_text(source.get("title"), f"{tid} source.title")
    if source.get("source_type") != _SOURCE_TYPE:
        raise LocalTopicError(f"{tid} source_type 必须是 {_SOURCE_TYPE}")
    # EXAM-P2-001 §5.1：地方专题须登记授权范围（出处、核查日期已有）
    _check_text(source.get("authorization"), f"{tid} source.authorization")
    material = topic.get("material")
    if not isinstance(material, dict):
        raise LocalTopicError(f"{tid} 缺 material")
    _check_text(material.get("id"), f"{tid} material.id")
    if int(material.get("version") or 0) <= 0:
        raise LocalTopicError(f"{tid} material.version 必须为正整数")
    _check_text(material.get("title"), f"{tid} material.title")
    paras = material.get("paragraphs")
    if not isinstance(paras, list) or not paras:
        raise LocalTopicError(f"{tid} material.paragraphs 必须非空")
    para_map: dict[str, str] = {}
    for p in paras:
        if not isinstance(p, dict):
            raise LocalTopicError(f"{tid} 材料段落不是对象")
        pid = _check_text(p.get("id"), f"{tid} 段落 id")
        if pid in para_map:
            raise LocalTopicError(f"{tid} 段落 id 重复：{pid}")
        _check_text(p.get("label"), f"{tid} 段落 {pid} label")
        para_map[pid] = _check_text(p.get("text"), f"{tid} 段落 {pid} text")
    tasks = topic.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        raise LocalTopicError(f"{tid} tasks 必须非空")
    seen_tasks: set[str] = set()
    for task in tasks:
        if not isinstance(task, dict):
            raise LocalTopicError(f"{tid} 任务不是对象")
        task_id = _check_text(task.get("id"), f"{tid} task.id")
        if task_id in seen_tasks:
            raise LocalTopicError(f"{tid} 任务 id 重复：{task_id}")
        seen_tasks.add(task_id)
        tag = f"{tid}/{task_id}"
        _check_text(task.get("code"), f"{tag} code")
        _check_text(task.get("title"), f"{tag} title")
        _check_text(task.get("question"), f"{tag} question")
        _check_text(task.get("reference_answer"), f"{tag} reference_answer")
        target = _text(task.get("target"))
        paper = _text(task.get("paper"))
        if target not in TARGETS:
            raise LocalTopicError(f"{tag} target={target!r} 不在目标目录")
        if paper and paper not in (TARGETS[target].get("papers") or {}):
            raise LocalTopicError(f"{tag} paper={paper!r} 不在 {target} 卷别目录")
        category = _text(task.get("category"))
        if category not in RUBRICS:
            raise LocalTopicError(f"{tag} category={category!r} 不在 RUBRICS")
        if int(task.get("limit") or 0) <= 0:
            raise LocalTopicError(f"{tag} limit 必须为正整数")
        if int(task.get("checklist_version") or 0) <= 0:
            raise LocalTopicError(f"{tag} checklist_version 必须为正整数")
        full_score = _num(task.get("full_score", _FULL_SCORE))
        if full_score is None or abs(full_score - _FULL_SCORE) > _SCORE_EPS:
            raise LocalTopicError(f"{tag} full_score 必须为 10")
        items = task.get("items")
        if not isinstance(items, list) or not items:
            raise LocalTopicError(f"{tag} items 必须非空")
        seen_items: set[str] = set()
        total = 0.0
        for it in items:
            _validate_item(it, task, para_map, f"{tag} 评分项")
            iid = _text(it.get("id"))
            if iid in seen_items:
                raise LocalTopicError(f"{tag} 评分项 id 重复：{iid}")
            seen_items.add(iid)
            total += float(it["full"])
        if abs(total - full_score) > _SCORE_EPS:
            raise LocalTopicError(f"{tag} 评分项合计 {total:g} != {full_score:g}")
    calcs = topic.get("calc") or []
    if not isinstance(calcs, list):
        raise LocalTopicError(f"{tid} calc 必须是数组")
    seen_calc: set[str] = set()
    for c in calcs:
        _validate_calc(c, tid)
        cid = _text(c["id"])
        if cid in seen_calc:
            raise LocalTopicError(f"{tid} calc.id 重复：{cid}")
        seen_calc.add(cid)
    iv = topic.get("interview")
    if iv is not None:
        if not isinstance(iv, dict):
            raise LocalTopicError(f"{tid} interview 必须是对象")
        _check_text(iv.get("question"), f"{tid} interview.question")
        if not isinstance(iv.get("followups") or [], list):
            raise LocalTopicError(f"{tid} interview.followups 必须是数组")


@lru_cache(maxsize=8)
def _load_asset_from(path_str: str) -> dict:
    path = Path(path_str)
    if not path.exists():
        raise LocalTopicError(f"缺少专题资产文件：{path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise LocalTopicError(f"专题资产不是合法 JSON：{path}（{exc}）") from exc
    if not isinstance(data, dict):
        raise LocalTopicError(f"专题资产顶层必须是对象：{path}")
    if data.get("source_type") != _SOURCE_TYPE:
        raise LocalTopicError(f"专题资产 source_type 必须是 {_SOURCE_TYPE}")
    topics = data.get("topics")
    if not isinstance(topics, list) or not topics:
        raise LocalTopicError("专题资产 topics 必须是非空数组")
    seen: set[str] = set()
    for t in topics:
        _validate_topic(t)
        tid = str(t["id"])
        if tid in seen:
            raise LocalTopicError(f"专题 id 重复：{tid}")
        seen.add(tid)
    return data


def load_asset() -> dict:
    return _load_asset_from(str(topics_dir() / "topics.json"))


def clear_cache() -> None:
    _load_asset_from.cache_clear()


def validate_asset() -> dict:
    """显式校验资产（测试/CI/双端发布前检查）。"""
    data = load_asset()
    tasks = [t for topic in data["topics"] for t in topic["tasks"]]
    calcs = [c for topic in data["topics"] for c in topic.get("calc") or []]
    return {
        "ok": True,
        "version": data.get("version", ""),
        "topics": len(data["topics"]),
        "tasks": len(tasks),
        "items": sum(len(t["items"]) for t in tasks),
        "calc": len(calcs),
        "source_type": data.get("source_type"),
    }


def list_topics() -> list[dict]:
    return load_asset().get("topics", [])


def get_topic(topic_id: str) -> dict | None:
    tid = _text(topic_id)
    for t in list_topics():
        if str(t.get("id")) == tid:
            return t
    return None


def get_task(task_id: str) -> tuple[dict | None, dict | None]:
    tid = _text(task_id)
    for topic in list_topics():
        for task in topic.get("tasks") or []:
            if str(task.get("id")) == tid:
                return topic, task
    return None, None


def find_tasks_by_capability(capability: str, exclude_topic_id: str = "") -> list[dict]:
    cap = _text(capability)
    out: list[dict] = []
    for topic in list_topics():
        if exclude_topic_id and str(topic.get("id")) == exclude_topic_id:
            continue
        for task in topic.get("tasks") or []:
            if any(_text(it.get("capability")) == cap for it in task.get("items") or []):
                out.append({
                    "topic_id": topic["id"], "topic_title": topic["title"],
                    "task_id": task["id"], "code": task["code"],
                    "title": task["title"], "target_name": task.get("target_name", ""),
                    "question": task.get("question", ""),
                })
    return out


# ---------------- 计算题逐题复算（EXAM-P2-001） ----------------

CALC_KINDS = {"weighted_rate", "loss_diff", "pp_change", "weighted_mean",
              "union_coverage"}


def _fmt(v: float) -> str:
    return f"{round(float(v), 2):g}"


def recompute_calc(item: dict) -> dict:
    """按输入重算计算题，返回数值、展示口径与复算步骤。"""
    kind = _text(item.get("kind"))
    inputs = item.get("inputs") or {}
    out = {
        "id": item.get("id", ""), "kind": kind,
        "question": item.get("question", ""), "inputs": copy.deepcopy(inputs),
        "steps": [str(s) for s in item.get("steps") or []],
        "ok": False, "value": None, "display": "", "extras": {},
    }
    try:
        if kind == "weighted_rate":
            parts = inputs.get("parts") or []
            total = sum(float(p["count"]) for p in parts)
            alive = sum(float(p["count"]) * float(p["rate"]) for p in parts)
            v = alive / total * 100
            naive = sum(float(p["rate"]) for p in parts) / len(parts) * 100
            out.update(value=round(v, 2), display=f"{_fmt(v)}%",
                       extras={"total": _fmt(total), "alive": _fmt(alive),
                               "naive_avg": round(naive, 2)})
        elif kind == "loss_diff":
            parts = inputs.get("parts") or []
            amounts = [float(p["count"]) * float(p["rate"]) for p in parts]
            v = amounts[0] - amounts[1]
            out.update(value=round(v, 2), display=f"{_fmt(v)} 吨",
                       extras={"amounts": [round(a, 2) for a in amounts]})
            if len(parts) == 2:
                rate_pp = (float(parts[0]["rate"]) - float(parts[1]["rate"])) * 100
                drop = (amounts[0] - amounts[1]) / amounts[0] * 100
                out["extras"].update({"rate_diff_pp": round(rate_pp, 2),
                                      "amount_drop_pct": round(drop, 2)})
        elif kind == "pp_change":
            a, b = inputs.get("a") or {}, inputs.get("b") or {}
            ap = float(a["num"]) / float(a["den"]) * 100
            bp = float(b["num"]) / float(b["den"]) * 100
            v = bp - ap
            word = "下降" if v < 0 else "上升"
            out.update(value=round(v, 2), display=f"{word} {_fmt(abs(v))} 个百分点",
                       extras={"a_pct": round(ap, 2), "b_pct": round(bp, 2)})
        elif kind == "weighted_mean":
            parts = inputs.get("parts") or []
            total = sum(float(p["count"]) for p in parts)
            total_min = sum(float(p["count"]) * float(p["mean"]) for p in parts)
            v = total_min / total
            out.update(value=round(v, 2), display=f"{_fmt(v)} 分钟",
                       extras={"count": _fmt(total)})
            prev = inputs.get("prev_mean")
            if prev:
                out["extras"]["drop_pct"] = round(
                    (float(prev) - v) / float(prev) * 100, 2)
        elif kind == "union_coverage":
            total = float(inputs["total"])
            a, b = float(inputs["a"]), float(inputs["b"])
            both = float(inputs["both"])
            covered = a + b - both
            v = covered / total * 100
            out.update(value=round(v, 2), display=f"{_fmt(v)}%",
                       extras={"covered": _fmt(covered),
                               "uncovered": _fmt(total - covered)})
        else:
            out["reason"] = f"未知计算类型：{kind}"
            return out
    except (KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
        out["reason"] = f"输入不完整：{exc}"
        return out
    out["ok"] = True
    return out


def public_calc(item: dict) -> dict:
    calc = recompute_calc(item)
    calc["expect"] = dict(item.get("expect") or {})
    return calc


def _validate_calc(item, tid: str) -> None:
    if not isinstance(item, dict):
        raise LocalTopicError(f"{tid} calc 不是对象")
    _check_text(item.get("id"), f"{tid} calc.id")
    kind = _text(item.get("kind"))
    if kind not in CALC_KINDS:
        raise LocalTopicError(f"{tid} calc.kind={kind!r} 不在 {sorted(CALC_KINDS)}")
    _check_text(item.get("question"), f"{tid} calc 的 question")
    if not item.get("steps"):
        raise LocalTopicError(f"{tid} calc 缺 steps（复算步骤）")
    expect = item.get("expect")
    if not isinstance(expect, dict):
        raise LocalTopicError(f"{tid} calc 缺 expect")
    calc = recompute_calc(item)
    if not calc["ok"]:
        raise LocalTopicError(f"{tid} calc 无法重算：{calc.get('reason')}")
    try:
        want = float(expect.get("value"))
    except (TypeError, ValueError):
        raise LocalTopicError(f"{tid} calc.expect.value 必须是数字")
    if abs(want - float(calc["value"])) > 1e-6:
        raise LocalTopicError(
            f"{tid} calc 期望 {want:g} 与重算 {calc['value']:g} 不一致")
    text = _check_text(expect.get("text"), f"{tid} calc.expect.text")
    if calc["display"].replace(" ", "") not in text.replace(" ", ""):
        raise LocalTopicError(
            f"{tid} calc 期望文本 {text!r} 不含重算口径 {calc['display']!r}")
    for key, val in (expect.get("extras") or {}).items():
        got = (calc.get("extras") or {}).get(key)
        if got is None or abs(float(got) - float(val)) > 1e-6:
            raise LocalTopicError(
                f"{tid} calc 附加项 {key} 期望 {val} 与重算 {got} 不一致")


def public_task(task: dict, include_reference: bool = False) -> dict:
    items = []
    for it in task.get("items") or []:
        items.append({
            "id": it["id"], "name": it["name"], "full": float(it["full"]),
            "capability": it.get("capability", ""),
            "evidence_paragraphs": list(it.get("evidence_paragraphs") or []),
            "evidence_quote": it.get("evidence_quote", ""),
            "missing_example": it.get("missing_example", ""),
            "acceptable": list(it.get("acceptable") or []),
        })
    out = {
        "id": task["id"], "code": task["code"], "title": task["title"],
        "target": task.get("target", ""), "paper": task.get("paper", ""),
        "target_name": task.get("target_name", ""), "role": task.get("role", ""),
        "doc_type": task.get("doc_type", ""), "category": task.get("category", ""),
        "question": task.get("question", ""), "limit": int(task.get("limit") or 0),
        "full_score": float(task.get("full_score", _FULL_SCORE)),
        "checklist_version": int(task.get("checklist_version") or 1),
        "items": items,
    }
    if include_reference:
        out["reference_answer"] = task.get("reference_answer", "")
    return out


def public_topic(topic: dict, include_reference: bool = False) -> dict:
    material = topic["material"]
    return {
        "id": topic["id"], "title": topic.get("title", ""),
        "summary": topic.get("summary", ""),
        "review_date": topic.get("review_date", ""),
        "source": dict(topic.get("source") or {}),
        "abilities": list(topic.get("abilities") or []),
        "material": {
            "id": material["id"], "version": int(material.get("version") or 1),
            "title": material.get("title", ""),
            "paragraphs": [dict(p) for p in material.get("paragraphs") or []],
        },
        "calc": [public_calc(c) for c in topic.get("calc") or []],
        "interview": dict(topic.get("interview") or {}),
        "tasks": [public_task(t, include_reference) for t in topic.get("tasks") or []],
    }


def build_snapshot(topic: dict, task: dict) -> dict:
    """评分时冻结任务、材料与清单版本（旧批改回放不读新版资产）。"""
    return {
        "topic_id": topic["id"], "topic_title": topic.get("title", ""),
        "task_id": task["id"], "task_code": task.get("code", ""),
        "task_title": task.get("title", ""),
        "target": task.get("target", ""), "paper": task.get("paper", ""),
        "target_name": task.get("target_name", ""), "role": task.get("role", ""),
        "doc_type": task.get("doc_type", ""), "category": task.get("category", ""),
        "question": task.get("question", ""), "limit": int(task.get("limit") or 0),
        "full_score": float(task.get("full_score", _FULL_SCORE)),
        "checklist_version": int(task.get("checklist_version") or 1),
        "material_id": topic["material"]["id"],
        "material_version": int(topic["material"].get("version") or 1),
        "material_title": topic["material"].get("title", ""),
        "paragraphs": copy.deepcopy(topic["material"].get("paragraphs") or []),
        "source": copy.deepcopy(topic.get("source") or {}),
        "reference_answer": task.get("reference_answer", ""),
        "items": copy.deepcopy(task.get("items") or []),
    }


def locate_quote(material_or_paras, quote: str, paragraph_id: str = "") -> dict:
    """在材料段落中定位引文（空白/标点规范化后包含即视为定位）。"""
    if isinstance(material_or_paras, dict):
        paras = material_or_paras.get("paragraphs") or []
    else:
        paras = material_or_paras or []
    raw = _text(quote)
    nq = _norm(raw)
    base = {"located": False, "quote": raw, "normalized_quote": nq,
            "paragraph_id": "", "paragraph_label": "", "paragraph_text": "",
            "reason": ""}
    if not raw or not nq:
        base["reason"] = "引文为空，无法核对材料"
        return base
    ordered = []
    if paragraph_id:
        ordered = [p for p in paras if str(p.get("id")) == str(paragraph_id)]
    ordered += [p for p in paras if p not in ordered]
    for p in ordered:
        if nq in _norm(p.get("text", "")):
            base.update({
                "located": True, "paragraph_id": p.get("id", ""),
                "paragraph_label": p.get("label", ""),
                "paragraph_text": p.get("text", ""),
            })
            return base
    base["reason"] = "引文经空白与标点规范化后仍无法定位到材料，已标记待核"
    return base


def _extract_answer_quote(answer: str, keywords: list[str]) -> str:
    text = str(answer or "")
    if not text.strip():
        return ""
    for sent in _SENT_RE.findall(text):
        s = sent.strip()
        if not s:
            continue
        ns = _norm(s)
        if any(_norm(k) and _norm(k) in ns for k in keywords):
            return s[:120]
    return ""


def _score_status(ratio: float, full: float) -> tuple[str, float]:
    if ratio >= 0.999:
        return "命中", float(full)
    if ratio > 0:
        return "部分命中", round(float(full) / 2.0, 2)
    return "缺失", 0.0


def evaluate_item(item: dict, answer: str, paragraphs: list[dict],
                  evidence_quotes: dict | None = None) -> dict:
    """按固定清单核一个评分项：命中=满分 / 部分命中=半分 / 缺失=零分 / 待核。"""
    iid = str(item.get("id"))
    full = float(item.get("full") or 0)
    # 材料依据（清单自带，必须可定位）
    expected = locate_quote(
        paragraphs, item.get("evidence_quote", ""),
        (item.get("evidence_paragraphs") or [""])[0])
    evidence = dict(expected)
    pending = False
    comment = ""
    proposed_quote = ""
    if isinstance(evidence_quotes, dict) and iid in evidence_quotes:
        proposed_quote = _text(evidence_quotes.get(iid))
        if proposed_quote:
            got = locate_quote(paragraphs, proposed_quote)
            if not got["located"]:
                pending = True
                comment = "模型引文待核：" + (got.get("reason") or "无法定位")
                evidence = got
            else:
                evidence = got
    if pending:
        status, score = "待核", 0.0
        matched_keywords: list[str] = []
    else:
        na = _norm(answer)
        groups = item.get("groups") or []
        hit_groups = 0
        matched_keywords = []
        for g in groups:
            hit = next((str(k) for k in g if _norm(k) and _norm(k) in na), "")
            if hit:
                hit_groups += 1
                matched_keywords.append(hit)
        ratio = (hit_groups / len(groups)) if groups else 0.0
        status, score = _score_status(ratio, full)
        if status == "部分命中":
            comment = f"已答到部分动作（{hit_groups}/{len(groups)}），按清单给半分"
        elif status == "缺失":
            comment = "未答到该项要求的动作，按清单给零分"
        else:
            comment = "已覆盖该项要求"
    answer_quote = _extract_answer_quote(answer, matched_keywords) if matched_keywords else ""
    return {
        "item_id": iid, "id": iid, "name": item.get("name", ""),
        "full": full, "score": round(float(score), 2), "status": status,
        "capability": item.get("capability", ""),
        "pending": pending, "pending_full": full if pending else 0.0,
        "comment": comment,
        "answer_quote": answer_quote,
        "missing_example": item.get("missing_example", ""),
        "acceptable": list(item.get("acceptable") or []),
        "evidence": evidence,
        "expected_evidence": expected,
        "proposed_quote": proposed_quote,
        "evidence_status": "待核" if pending else ("已定位" if evidence.get("located") else "待核"),
        "basis": "材料" if not pending else "待核对",
    }


def _summarize_items(items: list[dict]) -> dict:
    total = sum(float(it.get("full") or 0) for it in items)
    confirmed = sum(float(it.get("score") or 0) for it in items
                    if it.get("status") != "待核")
    pending_full = sum(float(it.get("full") or 0) for it in items
                       if it.get("status") == "待核")
    pending_count = sum(1 for it in items if it.get("status") == "待核")
    display = f"{confirmed:g}/{total:g}"
    if pending_full:
        display += f"（另有 {pending_full:g} 分待核）"
    return {
        "score": round(confirmed, 2),
        "total": round(total, 2),
        "pending_full": round(pending_full, 2),
        "pending_count": pending_count,
        "score_display": display,
    }


def evaluate_snapshot(snapshot: dict, answer: str,
                      evidence_quotes: dict | None = None) -> dict:
    paras = snapshot.get("paragraphs") or []
    items = [evaluate_item(it, answer, paras, evidence_quotes)
             for it in snapshot.get("items") or []]
    summary = _summarize_items(items)
    return {
        "source": "local_checklist",
        "source_label": f"原创清单 v{int(snapshot.get('checklist_version') or 1)}",
        "mode": "local",
        **summary,
        "items": items,
        "weak_points": _weak_points_from_items(items),
    }


def evaluate_self(snapshot: dict, answer: str, self_items: dict) -> dict:
    """离线清单自评：按用户勾选状态计分，来源明确标为自评。"""
    paras = snapshot.get("paragraphs") or []
    status_map = self_items if isinstance(self_items, dict) else {}
    items = []
    for it in snapshot.get("items") or []:
        iid = str(it.get("id"))
        raw = str(status_map.get(iid) or status_map.get(str(it.get("name"))) or "缺失")
        status = "部分命中" if ("部分" in raw or "半" in raw) else (
            "命中" if ("命中" in raw or "对" in raw or "会" in raw) else "缺失")
        full = float(it.get("full") or 0)
        score = full if status == "命中" else (round(full / 2.0, 2) if status == "部分命中" else 0.0)
        ev = locate_quote(paras, it.get("evidence_quote", ""),
                          (it.get("evidence_paragraphs") or [""])[0])
        items.append({
            "item_id": iid, "id": iid, "name": it.get("name", ""),
            "full": full, "score": score, "status": status,
            "capability": it.get("capability", ""),
            "pending": False, "pending_full": 0.0,
            "comment": "自评：" + status,
            "answer_quote": _extract_answer_quote(
                answer, [k for g in (it.get("groups") or []) for k in g]),
            "missing_example": it.get("missing_example", ""),
            "acceptable": list(it.get("acceptable") or []),
            "evidence": ev, "expected_evidence": ev, "proposed_quote": "",
            "evidence_status": "已定位" if ev.get("located") else "待核",
            "basis": "自评",
        })
    summary = _summarize_items(items)
    return {
        "source": "self_eval",
        "source_label": "离线清单自评",
        "mode": "self_eval",
        **summary,
        "items": items,
        "weak_points": _weak_points_from_items(items),
    }


def evaluate_revision(snapshot: dict, answer: str, revised_item_id: str,
                      parent_items: list[dict], evidence_quotes: dict | None = None,
                      full_review: bool = False) -> dict:
    """局部补写：只复核指定评分项，其余项沿用原判，原首答记录不改。"""
    paras = snapshot.get("paragraphs") or []
    if full_review or not revised_item_id:
        result = evaluate_snapshot(snapshot, answer, evidence_quotes)
        result["review_scope"] = "full"
        result["revised_item_id"] = ""
        result["review_note"] = "修改可能影响多段或文种，已复核全文"
        return result
    target = next((it for it in snapshot.get("items") or []
                   if str(it.get("id")) == str(revised_item_id)), None)
    if not target:
        raise LocalTopicError(f"评分项不存在：{revised_item_id}")
    new_item = evaluate_item(target, answer, paras, evidence_quotes)
    merged = []
    for old in parent_items:
        if str(old.get("item_id") or old.get("id")) == str(revised_item_id):
            merged.append(new_item)
        else:
            merged.append(copy.deepcopy(old))
    summary = _summarize_items(merged)
    return {
        "source": "local_checklist",
        "source_label": f"原创清单 v{int(snapshot.get('checklist_version') or 1)}",
        "mode": "local",
        **summary,
        "items": merged,
        "weak_points": _weak_points_from_items(merged),
        "review_scope": "item",
        "revised_item_id": str(revised_item_id),
        "review_note": f"仅复核受影响项「{new_item.get('name', '')}」，其余项沿用原判",
    }


def _weak_points_from_items(items: list[dict]) -> list[dict]:
    out = []
    for it in items:
        if it.get("status") not in ("缺失", "部分命中"):
            continue
        out.append({
            "name": it.get("name", ""),
            "point_name": it.get("name", ""),
            "point_id": it.get("item_id", ""),
            "status": it.get("status"),
            "score": it.get("score", 0),
            "full": it.get("full", 0),
            "capability": it.get("capability", ""),
            "evidence": it.get("evidence"),
            "answer_quote": it.get("answer_quote", ""),
            "missing_example": it.get("missing_example", ""),
            "comment": it.get("comment", ""),
        })
    return out

"""国考 / 内蒙古区考双目标目录、版本化模板与卷名归类。

纯逻辑模块（不连数据库、不读写设置文件），供桌面 `app/main.py` 与安卓独立版
`goshor_server.py` 共用，确保两端使用同一套目标解析、候选过滤与卷别判断。
"""
from __future__ import annotations

import re

POLITICAL_THEORY = "政治理论"
COMMON_SENSE = "常识判断"
POLITICAL_SRC = "01-政治理论"

# 目标稳定标识：primary / secondary 只能取这里的键。
TARGETS: dict[str, dict] = {
    "guokao": {
        "id": "guokao",
        "name": "国考",
        "full_name": "国家公务员考试",
        "aliases": ["国考", "国家公务员", "国考内蒙古职位"],
        "note": "国家机关在内蒙古的职位、国考内蒙古考区仍归国考",
        "rule_year": "2027",
        "rule_source": "国考 2027 年度公共科目笔试大纲",
        "subjects": {"行测": 120, "申论": 180},
        "default_paper": "city",
        "verified": True,
        "unverified": ["2027 年度题量"],
        "unverified_note": "2027 年度题量待公布，模板按 2026 年回忆卷配比练习",
        "papers": {
            "provincial": {
                "id": "provincial",
                "name": "省级以上综合管理类",
                "short": "省级以上",
                "aliases": ["副省级", "省级以上", "省部级"],
                "subject": "申论",
            },
            "city": {
                "id": "city",
                "name": "市地及以下综合管理类",
                "short": "市地级",
                "aliases": ["地市级", "市地及以下", "市地级"],
                "subject": "申论",
            },
            "enforcement": {
                "id": "enforcement",
                "name": "行政执法类",
                "short": "行政执法",
                "aliases": ["行政执法", "行政执法卷"],
                "subject": "申论",
            },
        },
    },
    "neimenggu": {
        "id": "neimenggu",
        "name": "内蒙古",
        "full_name": "内蒙古自治区公务员考试",
        "aliases": ["内蒙古", "内蒙", "区考", "省考"],
        "note": "自治区招录公告识别；行测共享对应年度区考题源，申论按机关层级分卷",
        "rule_year": "2026",
        "rule_source": "内蒙古 2026 年度普通招考简章",
        "subjects": {"行测": 120, "申论": 180},
        "default_paper": "county",
        "verified": True,
        "unverified": [],
        "unverified_note": "",
        "papers": {
            "league": {
                "id": "league",
                "name": "盟市以上机关",
                "short": "盟市以上",
                "aliases": ["盟市以上", "盟市"],
                "subject": "申论",
            },
            "county": {
                "id": "county",
                "name": "旗县以下机关",
                "short": "旗县以下",
                "aliases": ["旗县以下", "旗县"],
                "subject": "申论",
            },
        },
    },
    "shiye_c": {
        "id": "shiye_c",
        "name": "事业单位C类",
        "full_name": "事业单位联考 C 类（职测）",
        "aliases": ["事业单位", "事业编", "C类", "综应C"],
        "note": "沿用原有事业单位 C 类选择与 100 题 / 90 分钟职测模板",
        "rule_year": "2026",
        "rule_source": "事业单位联考 C 类职测既有规格",
        "subjects": {"职测": 90},
        "default_paper": "c",
        "verified": True,
        "unverified": [],
        "unverified_note": "",
        "papers": {
            "c": {
                "id": "c",
                "name": "C类职测",
                "short": "C类",
                "aliases": ["C类", "职测"],
                "subject": "职测",
            },
        },
    },
    "other": {
        "id": "other",
        "name": "拓展联考",
        "full_name": "其他省考 / 联考 / 自定义训练",
        "aliases": ["拓展联考", "联考", "省考", "自定义"],
        "note": "缺少匹配规则时按自定义训练处理，规则待核对",
        "rule_year": "",
        "rule_source": "",
        "subjects": {},
        "default_paper": "general",
        "verified": False,
        "unverified": ["规则", "题量"],
        "unverified_note": "规则待核对，可按自定义训练自由组卷",
        "papers": {
            "general": {
                "id": "general",
                "name": "通用训练",
                "short": "通用",
                "aliases": ["通用", "自定义"],
                "subject": "",
            },
        },
    },
}

TARGET_ORDER = ["guokao", "neimenggu", "shiye_c", "other"]
# 卷目筛选只展示三类范围（事业单位/选调/模拟归入拓展联考）
CATALOG_TARGETS = [
    {"id": "guokao", "name": "国考"},
    {"id": "neimenggu", "name": "内蒙古"},
    {"id": "other", "name": "拓展联考"},
]

_VERIFIED_SOURCE = {
    "guokao": "国考 2027 年度公共科目笔试大纲",
    "neimenggu": "内蒙古 2026 年度普通招考简章",
    "shiye_c": "事业单位联考 C 类职测既有规格",
}


def _parts(*pairs: tuple[str, int]) -> list[tuple[str, int]]:
    return [(m, int(n)) for m, n in pairs]


# 版本化模块配比：来源为设计文档 §3.1 的本地回忆卷抽查与既有 C 类规格。
# 键固定为 (target, paper, year)，year 是「练习卷年度」而不是目标招录年度。
PAPER_TEMPLATES: dict[tuple[str, str, str], dict] = {
    ("guokao", "provincial", "2026"): {
        "year": "2026",
        "minutes": 120,
        "parts": _parts(
            ("政治理论", 20), ("常识判断", 15), ("言语理解", 30),
            ("数量关系", 15), ("判断推理", 35), ("资料分析", 20),
        ),
        "rule_source": _VERIFIED_SOURCE["guokao"],
        "verified": True,
        "note": "按 2026 年国考副省级（省级以上综合管理类）回忆卷配比",
    },
    ("guokao", "city", "2026"): {
        "year": "2026",
        "minutes": 120,
        "parts": _parts(
            ("政治理论", 20), ("常识判断", 15), ("言语理解", 30),
            ("数量关系", 10), ("判断推理", 35), ("资料分析", 20),
        ),
        "rule_source": _VERIFIED_SOURCE["guokao"],
        "verified": True,
        "note": "按 2026 年国考地市级（市地及以下综合管理类）回忆卷配比",
    },
    ("guokao", "enforcement", "2026"): {
        "year": "2026",
        "minutes": 120,
        "parts": _parts(
            ("政治理论", 20), ("常识判断", 15), ("言语理解", 30),
            ("数量关系", 10), ("判断推理", 35), ("资料分析", 20),
        ),
        "rule_source": _VERIFIED_SOURCE["guokao"],
        "verified": True,
        "note": "按 2026 年国考行政执法类回忆卷配比",
    },
    ("neimenggu", "league", "2026"): {
        "year": "2026",
        "minutes": 120,
        "parts": _parts(
            ("政治理论", 14), ("常识判断", 14), ("言语理解", 35),
            ("数量关系", 10), ("判断推理", 32), ("资料分析", 15),
        ),
        "rule_source": _VERIFIED_SOURCE["neimenggu"],
        "verified": True,
        "note": "按 2026 年内蒙古区考行测回忆卷配比（行测按年度共享，申论按机关层级分卷）",
    },
    ("neimenggu", "county", "2026"): {
        "year": "2026",
        "minutes": 120,
        "parts": _parts(
            ("政治理论", 14), ("常识判断", 14), ("言语理解", 35),
            ("数量关系", 10), ("判断推理", 32), ("资料分析", 15),
        ),
        "rule_source": _VERIFIED_SOURCE["neimenggu"],
        "verified": True,
        "note": "按 2026 年内蒙古区考行测回忆卷配比（行测按年度共享，申论按机关层级分卷）",
    },
    ("neimenggu", "league", "2025"): {
        "year": "2025",
        "minutes": 120,
        "parts": _parts(
            ("政治理论", 15), ("常识判断", 15), ("言语理解", 35),
            ("数量关系", 10), ("判断推理", 35), ("资料分析", 15),
        ),
        "rule_source": _VERIFIED_SOURCE["neimenggu"],
        "verified": True,
        "note": "按 2025 年内蒙古区考行测回忆卷配比",
    },
    ("neimenggu", "county", "2025"): {
        "year": "2025",
        "minutes": 120,
        "parts": _parts(
            ("政治理论", 15), ("常识判断", 15), ("言语理解", 35),
            ("数量关系", 10), ("判断推理", 35), ("资料分析", 15),
        ),
        "rule_source": _VERIFIED_SOURCE["neimenggu"],
        "verified": True,
        "note": "按 2025 年内蒙古区考行测回忆卷配比",
    },
    ("shiye_c", "c", "2026"): {
        "year": "2026",
        "minutes": 90,
        "parts": _parts(
            ("常识判断", 20), ("言语理解", 25), ("数量关系", 15),
            ("判断推理", 30), ("综合分析", 10),
        ),
        "rule_source": _VERIFIED_SOURCE["shiye_c"],
        "verified": True,
        "note": "事业单位 C 类职测 100 题 / 90 分钟",
    },
}


DATE_SOURCES = ("official", "estimated", "user", "unknown")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def default_targets() -> dict:
    """旧用户默认沿用事业单位 C 类选择（直到主动切换）。"""
    return {
        "primary": "shiye_c",
        "secondary": "",
        "papers": {"shiye_c": "c"},
        "years": {"shiye_c": "2026"},
        "dates": {"shiye_c": ""},
        "date_sources": {"shiye_c": "unknown"},
    }


def _valid_date(value) -> str:
    """考试日期只接受 YYYY-MM-DD 或空串（未定），其余一律视为未定。"""
    s = str(value or "").strip()
    if not s:
        return ""
    if not _DATE_RE.match(s):
        return ""
    try:
        import datetime as _dt
        _dt.date.fromisoformat(s)
    except ValueError:
        return ""
    return s


def _valid_source(value, has_date: bool) -> str:
    s = str(value or "").strip().lower()
    if s not in DATE_SOURCES:
        return "user" if has_date else "unknown"
    if not has_date:
        return "unknown"
    return s


def _valid_paper(target: str, paper) -> str:
    papers = TARGETS[target]["papers"]
    if isinstance(paper, str) and paper in papers:
        return paper
    return TARGETS[target]["default_paper"]


def _valid_year(target: str, year) -> str:
    if isinstance(year, str) and re.fullmatch(r"(?:19|20)\d{2}", year.strip()):
        return year.strip()
    if year == "":
        return ""
    return str(TARGETS[target].get("rule_year") or "")


def normalize_targets(value) -> dict:
    """把任意入参归一成稳定的 exam_targets 设置结构。

    - 非法/缺失一律回落到事业单位 C 类；
    - 只为当前 primary/secondary 保留 papers/years，避免脏键堆积；
    - 年度允许空串（待公布），但默认填目标规则年度。
    """
    if not isinstance(value, dict):
        return default_targets()
    primary = value.get("primary")
    if primary not in TARGETS:
        primary = "shiye_c"
    secondary = value.get("secondary")
    if not isinstance(secondary, str) or secondary not in TARGETS or secondary == primary:
        secondary = ""
    active = [primary] + ([secondary] if secondary else [])
    papers_in = value.get("papers") if isinstance(value.get("papers"), dict) else {}
    years_in = value.get("years") if isinstance(value.get("years"), dict) else {}
    dates_in = value.get("dates") if isinstance(value.get("dates"), dict) else {}
    sources_in = value.get("date_sources") if isinstance(value.get("date_sources"), dict) else {}
    papers: dict[str, str] = {}
    years: dict[str, str] = {}
    dates: dict[str, str] = {}
    date_sources: dict[str, str] = {}
    for t in active:
        papers[t] = _valid_paper(t, papers_in.get(t))
        years[t] = _valid_year(t, years_in.get(t, TARGETS[t].get("rule_year", "")))
        d = _valid_date(dates_in.get(t))
        dates[t] = d
        date_sources[t] = _valid_source(sources_in.get(t), bool(d))
    return {"primary": primary, "secondary": secondary,
            "papers": papers, "years": years,
            "dates": dates, "date_sources": date_sources}


def target_info(target: str) -> dict | None:
    return TARGETS.get(target or "")


def paper_info(target: str, paper: str) -> dict | None:
    t = TARGETS.get(target or "")
    if not t:
        return None
    return t["papers"].get(paper or "")


def target_label(target: str, paper: str = "") -> str:
    t = TARGETS.get(target or "")
    if not t:
        return ""
    p = t["papers"].get(paper or t["default_paper"])
    return f"{t['name']} · {p['short']}" if p else t["name"]


def template_years(target: str = "", paper: str = "") -> list[str]:
    ys = {
        y for (t, p, y) in PAPER_TEMPLATES
        if (not target or t == target) and (not paper or p == paper)
    }
    return sorted(ys, reverse=True)


def template_for(target: str, paper: str = "", year: str = "") -> dict:
    """解析目标模板。

    返回结构包含 target/paper/year（练习卷年度）/target_year（目标年度）/
    parts/minutes/rule_source/verified/unverified/note。请求年度没有已核对配比时
    回落到最近的历史回忆卷配比，并把 verified 置 False、给出待公布提示。
    """
    if target not in TARGETS:
        return {"ok": False, "error": "未知考试目标"}
    t = TARGETS[target]
    paper = _valid_paper(target, paper)
    target_year = _valid_year(target, year) if year is not None and year != "" \
        else str(t.get("rule_year") or "")
    if not target_year:
        target_year = str(t.get("rule_year") or "")
    exact = PAPER_TEMPLATES.get((target, paper, target_year))
    if exact:
        out = dict(exact)
        out.update({
            "ok": True, "target": target, "paper": paper,
            "target_year": target_year,
            "unverified": [],
            "parts": list(exact["parts"]),
        })
        return out
    # 找同一目标/卷别下最近的历史配比
    cands = sorted(
        (y for (t, p, y) in PAPER_TEMPLATES if t == target and p == paper),
        reverse=True,
    )
    if not cands:
        return {
            "ok": False,
            "error": "该目标暂无匹配的配比规则，请使用自定义训练（规则待核对）",
            "target": target, "paper": paper, "target_year": target_year,
            "verified": False,
            "unverified": ["规则", "题量"],
            "note": t.get("unverified_note") or "规则待核对",
        }
    use_year = cands[0]
    base = PAPER_TEMPLATES[(target, paper, use_year)]
    return {
        "ok": True,
        "target": target, "paper": paper,
        "year": use_year,
        "target_year": target_year,
        "minutes": base["minutes"],
        "parts": list(base["parts"]),
        "rule_source": base["rule_source"],
        "verified": False,
        "unverified": ["题量"],
        "note": f"{target_year} 年度题量待公布/待核对，按 {use_year} 年回忆卷配比练习",
        "fallback_from": target_year,
    }


def catalog() -> dict:
    """给前端目标选择器/筛选器使用的公开目录。"""
    targets = []
    for tid in TARGET_ORDER:
        t = TARGETS[tid]
        targets.append({
            "id": tid,
            "name": t["name"],
            "full_name": t["full_name"],
            "aliases": list(t["aliases"]),
            "note": t["note"],
            "rule_year": t["rule_year"],
            "rule_source": t["rule_source"],
            "subjects": dict(t["subjects"]),
            "default_paper": t["default_paper"],
            "verified": t["verified"],
            "unverified": list(t["unverified"]),
            "unverified_note": t["unverified_note"],
            "papers": [
                {"id": p["id"], "name": p["name"], "short": p["short"],
                 "aliases": list(p["aliases"]), "subject": p["subject"]}
                for p in t["papers"].values()
            ],
        })
    templates = []
    for (t, p, y), cfg in sorted(PAPER_TEMPLATES.items()):
        templates.append({
            "target": t, "paper": p, "year": y,
            "minutes": cfg["minutes"],
            "total": sum(n for _, n in cfg["parts"]),
            "parts": [{"module": m, "want": n} for m, n in cfg["parts"]],
            "verified": bool(cfg.get("verified", True)),
        })
    return {
        "targets": targets,
        "defaults": default_targets(),
        "filter_targets": [dict(x) for x in CATALOG_TARGETS],
        "template_years": template_years(),
        "templates": templates,
    }


# ---------------- 卷名归类与筛选 ----------------

_YEAR_RE = re.compile(r"((?:19|20)\d{2})\s*年")


def _exam_year(exam: str) -> str:
    m = _YEAR_RE.search(exam or "")
    if m:
        return m.group(1)
    m = re.search(r"(?<!\d)((?:19|20)\d{2})(?!\d)", exam or "")
    return m.group(1) if m else ""


def _exam_subject(exam: str) -> str:
    if "申论" in exam:
        return "申论"
    if exam.startswith("AI模拟"):
        return "模拟"
    return "行测"


def _exam_target_paper(exam: str, subject: str) -> tuple[str, str]:
    if exam.startswith("AI模拟"):
        return "other", ""
    # 国考优先：国家机关在内蒙古的职位、国考内蒙古考区仍归国考
    if "国家公务员" in exam or "国考" in exam:
        if "行政执法" in exam:
            return "guokao", "enforcement"
        if "副省级" in exam or "省级以上" in exam or "省部级" in exam:
            return "guokao", "provincial"
        if "地市级" in exam or "市地及以下" in exam or "市地级" in exam:
            return "guokao", "city"
        return "guokao", ""
    if "内蒙古" in exam or "内蒙" in exam:
        if subject == "申论":
            if "盟市" in exam:
                return "neimenggu", "league"
            if "旗县" in exam:
                return "neimenggu", "county"
        # 行测按年度共享，不按机关层级分卷
        return "neimenggu", ""
    return "other", ""


def classify_exam(exam: str, count: int | None = None) -> dict:
    """把卷名归类为目标/卷别/年度/科目/状态/来源，供目录筛选与整卷元数据使用。"""
    exam = str(exam or "")
    year = _exam_year(exam)
    is_ai = exam.startswith("AI模拟")
    subject = _exam_subject(exam)
    target, paper = _exam_target_paper(exam, subject)
    region = "neimenggu" if (target == "guokao" and ("内蒙古" in exam or "内蒙" in exam)) else ""
    tinfo = TARGETS[target]
    pinfo = tinfo["papers"].get(paper)
    paper_name = pinfo["name"] if pinfo else ("行测共用" if target == "neimenggu" else "")
    paper_short = pinfo["short"] if pinfo else ("行测共用" if target == "neimenggu" else "")

    expected = None
    if target == "guokao" and paper and year:
        tpl = template_for(target, paper, year)
        if tpl.get("ok"):
            expected = sum(n for _, n in tpl["parts"])
    elif target == "neimenggu" and subject == "行测" and year:
        tpl = template_for(target, "county", year)
        if tpl.get("ok"):
            expected = sum(n for _, n in tpl["parts"])

    if is_ai:
        status = "原创模拟"
    elif expected and count is not None:
        if count < expected * 0.5:
            status = "残卷"
        elif count < expected:
            status = "待核完整性"
        else:
            status = "回忆版" if "回忆" in exam else "待核完整性"
    else:
        status = "回忆版" if "回忆" in exam else "待核完整性"

    # 该卷命中的目标年度规则是否已核定（用于 T02 提示）
    rule_year = str(tinfo.get("rule_year") or "")
    rule_verified = bool(tinfo.get("verified")) and (
        not year or not rule_year or year == rule_year or bool(expected)
    )
    note = ""
    if not tinfo.get("verified"):
        note = tinfo.get("unverified_note") or "规则待核对"
    elif year and rule_year and year != rule_year and target in ("guokao", "neimenggu"):
        note = tinfo.get("unverified_note") or ""

    return {
        "exam": exam,
        "is_ai": is_ai,
        "year": year,
        "subject": subject,
        "target": target,
        "target_name": tinfo["name"],
        "target_full_name": tinfo["full_name"],
        "paper": paper,
        "paper_name": paper_name,
        "paper_short": paper_short,
        "region": region,
        "region_label": "内蒙古考区/职位" if region else "",
        "region_note": REGION_NOTE if region else "",
        "expected": expected,
        "status": status,
        "rule_year": rule_year,
        "rule_source": tinfo.get("rule_source") or "",
        "rule_verified": rule_verified,
        "note": note,
        "origin": "mock" if is_ai else "paper",
    }


# ---------------- 年度登记与卷目目录（EXAM-P2-001） ----------------

# 年度状态：verified 已核对 / partial 部分待核 / pending 待核 / sample 历史样本
YEAR_STATUS_LABELS = {
    "verified": "已核对",
    "partial": "部分待核",
    "pending": "待核",
    "sample": "历史样本",
}

# 每个年度单独登记：已确认项、待核字段、实际样本年与核对来源。
# 公告更新时先在此制表对照，再改 PAPER_TEMPLATES。
YEAR_REGISTRY: dict[tuple[str, str], dict] = {
    ("guokao", "2027"): {
        "status": "partial",
        "confirmed": ["科目", "时限"],
        "unverified_fields": ["题量", "模块配比"],
        "sample_year": "2026",
        "source": "国考 2027 年度公共科目笔试大纲（题量待发布）",
        "checked_at": "",
        "note": "2027 年度题量未公布，按 2026 年回忆卷配比练习",
    },
    ("guokao", "2026"): {
        "status": "verified", "confirmed": ["科目", "时限", "题量", "模块配比"],
        "unverified_fields": [], "sample_year": "2026",
        "source": _VERIFIED_SOURCE["guokao"], "checked_at": "2026-12-28",
        "note": "按 2026 年国考回忆卷配比核定",
    },
    ("neimenggu", "2027"): {
        "status": "pending",
        "confirmed": ["科目"],
        "unverified_fields": ["题量", "模块配比", "层级卷别"],
        "sample_year": "2026",
        "source": "内蒙古 2027 年度招考简章（待发布）",
        "checked_at": "",
        "note": "2027 年度简章未发布，按 2026 年配比练习，层级卷别待核",
    },
    ("neimenggu", "2026"): {
        "status": "verified", "confirmed": ["科目", "时限", "题量", "模块配比"],
        "unverified_fields": [], "sample_year": "2026",
        "source": _VERIFIED_SOURCE["neimenggu"], "checked_at": "2026-12-28",
        "note": "行测按年度共享，申论按机关层级分卷",
    },
    ("neimenggu", "2025"): {
        "status": "sample", "confirmed": ["题量", "模块配比"],
        "unverified_fields": [], "sample_year": "2025",
        "source": _VERIFIED_SOURCE["neimenggu"], "checked_at": "2026-12-28",
        "note": "2025 年回忆卷配比，可作历史样本对照",
    },
    ("shiye_c", "2026"): {
        "status": "verified", "confirmed": ["科目", "时限", "题量", "模块配比"],
        "unverified_fields": [], "sample_year": "2026",
        "source": _VERIFIED_SOURCE["shiye_c"], "checked_at": "2026-12-28",
        "note": "事业单位 C 类职测 100 题 / 90 分钟",
    },
}

# 卷目目录：登记来源版本、原始题位与缺图缺题，供导入核对与目录展示。
PAPER_CATALOG: dict[str, dict] = {
    "guokao-2026-provincial": {
        "target": "guokao", "paper": "provincial", "year": "2026",
        "source_version": "网友回忆版", "original_order": True,
        "missing": [], "kind": "回忆版",
        "note": "题号、材料与配图已核对，可作整卷模考",
    },
    "guokao-2026-city": {
        "target": "guokao", "paper": "city", "year": "2026",
        "source_version": "网友回忆版", "original_order": True,
        "missing": [], "kind": "回忆版",
        "note": "题号、材料与配图已核对，可作整卷模考",
    },
    "guokao-2026-enforcement": {
        "target": "guokao", "paper": "enforcement", "year": "2026",
        "source_version": "网友回忆版", "original_order": True,
        "missing": [], "kind": "回忆版",
        "note": "题号、材料与配图已核对，可作整卷模考",
    },
    "neimenggu-2026-league": {
        "target": "neimenggu", "paper": "league", "year": "2026",
        "source_version": "网友回忆版", "original_order": True,
        "missing": [], "kind": "回忆版",
        "note": "行测按年度共享，申论按机关层级",
    },
    "neimenggu-2026-county": {
        "target": "neimenggu", "paper": "county", "year": "2026",
        "source_version": "网友回忆版", "original_order": True,
        "missing": [], "kind": "回忆版",
        "note": "行测按年度共享，申论按机关层级",
    },
    "neimenggu-2024-league": {
        "target": "neimenggu", "paper": "league", "year": "2024",
        "source_version": "", "original_order": False,
        "missing": ["卷名缺口：未获异名与来源核对", "申论按层级卷别待核"],
        "kind": "待核",
        "note": "补录前继续显示实际可练量，不按满卷估算",
    },
}

REGION_NOTE = "国考内蒙古考区与驻内蒙古职位仍按国考规则选卷；区考行测按年度共享、申论按机关层级"

# 招录规则登记（招录机关、职位类别、适用范围；年度与来源在 YEAR_REGISTRY 中逐年度登记）
RULE_INFO: dict[str, dict] = {
    "guokao": {
        "agency": "国家公务员局",
        "position_types": ["中央机关及其省级直属机构综合管理类",
                           "市（地）级及以下直属机构综合管理类", "行政执法类"],
        "scope": "国考公共科目（行测、申论）；驻内蒙古职位与内蒙古考区按国考规则选卷",
    },
    "neimenggu": {
        "agency": "内蒙古自治区公务员局",
        "position_types": ["盟市以上机关", "旗县以下机关"],
        "scope": "区考行测按年度共享，申论按机关层级分卷",
    },
    "shiye_c": {
        "agency": "内蒙古自治区人力资源和社会保障厅",
        "position_types": ["事业单位 C 类"],
        "scope": "职业能力倾向测验（C 类）",
    },
}


def year_status(target: str, year: str) -> dict:
    """查询某个目标年度的登记状态（未登记时为待核）。"""
    t = TARGETS.get(target or "")
    y = str(year or "").strip()
    rule_info = dict(RULE_INFO.get(target) or {})
    rec = YEAR_REGISTRY.get((target, y))
    if rec:
        out = {
            "target": target, "year": y,
            "status": rec["status"],
            "status_label": YEAR_STATUS_LABELS.get(rec["status"], rec["status"]),
            "verified": rec["status"] == "verified",
            "confirmed": list(rec.get("confirmed") or []),
            "unverified_fields": list(rec.get("unverified_fields") or []),
            "sample_year": str(rec.get("sample_year") or ""),
            "source": rec.get("source") or "",
            "checked_at": rec.get("checked_at") or "",
            "note": rec.get("note") or "",
        }
        out["agency"] = rule_info.get("agency", "")
        out["rule"] = {
            "agency": rule_info.get("agency", ""),
            "year": y,
            "position_types": list(rule_info.get("position_types") or []),
            "scope": rule_info.get("scope", ""),
            "source": out["source"],
            "checked_at": out["checked_at"],
        }
        return out
    out = {
        "target": target, "year": y,
        "status": "pending", "status_label": YEAR_STATUS_LABELS["pending"],
        "verified": False, "confirmed": [],
        "unverified_fields": ["规则", "题量"],
        "sample_year": template_years(target)[0] if template_years(target) else "",
        "source": (t or {}).get("rule_source") or "",
        "checked_at": "",
        "note": "该年度尚未登记，规则与题量待核对",
    }
    out["agency"] = rule_info.get("agency", "")
    out["rule"] = {
        "agency": rule_info.get("agency", ""), "year": y,
        "position_types": list(rule_info.get("position_types") or []),
        "scope": rule_info.get("scope", ""), "source": out["source"],
        "checked_at": "",
    }
    return out


def year_diff(target: str, old_year: str, new_year: str) -> dict:
    """年度变更对照表：把两个年度的登记项逐项对比，公告更新先看变更项。"""
    a = year_status(target, old_year)
    b = year_status(target, new_year)
    fields = [
        ("status_label", "核对状态"),
        ("confirmed", "已确认项"),
        ("unverified_fields", "待核字段"),
        ("sample_year", "实际样本年"),
        ("source", "核对来源"),
        ("checked_at", "核对日期"),
        ("note", "备注"),
    ]
    items = []
    for key, label in fields:
        before, after = a.get(key), b.get(key)
        items.append({"field": key, "label": label, "before": before,
                      "after": after, "changed": before != after})
    ra, rb = a.get("rule") or {}, b.get("rule") or {}
    for key, label in (("agency", "招录机关"), ("position_types", "职位类别"),
                       ("scope", "适用范围")):
        before, after = ra.get(key), rb.get(key)
        items.append({"field": f"rule.{key}", "label": label, "before": before,
                      "after": after, "changed": before != after})
    return {
        "target": target, "old": old_year, "new": new_year,
        "old_status": a.get("status_label"), "new_status": b.get("status_label"),
        "items": items,
        "changed_count": sum(1 for x in items if x["changed"]),
    }


def year_options(target: str, paper: str = "") -> list[dict]:
    """列出可选年度及核对状态：已核对 / 部分待核 / 待核 / 历史样本。"""
    if target not in TARGETS:
        return []
    years = set(template_years(target, paper))
    years.update(y for (t, y) in YEAR_REGISTRY if t == target)
    rule_year = str(TARGETS[target].get("rule_year") or "")
    if rule_year:
        years.add(rule_year)
    out = []
    for y in sorted(years, reverse=True):
        st = year_status(target, y)
        has_tpl = any(t == target and (not paper or p == paper) and yy == y
                      for (t, p, yy) in PAPER_TEMPLATES)
        st["has_template"] = has_tpl
        st["sample_year"] = st["sample_year"] or (y if has_tpl else "")
        out.append(st)
    return out


def paper_preview(target: str, paper: str = "", year: str = "") -> dict:
    """组卷/年度预览：模板配比 + 待核字段 + 实际样本年 + 卷目登记。"""
    tpl = template_for(target, paper, year)
    if not tpl.get("ok"):
        return tpl
    st = year_status(target, str(tpl.get("target_year") or year))
    tpl["actual_year"] = str(tpl.get("year") or tpl.get("target_year") or "")
    tpl["sample_year"] = tpl["actual_year"] or st.get("sample_year", "")
    tpl["year_status"] = st["status"]
    tpl["status_label"] = st["status_label"]
    tpl["confirmed"] = st["confirmed"]
    if tpl.get("verified"):
        tpl["unverified_fields"] = []
    else:
        tpl["unverified_fields"] = st.get("unverified_fields") or ["题量"]
    tpl["checked_at"] = st.get("checked_at", "")
    if tpl.get("unverified_fields"):
        extra = f"待核字段：{'、'.join(tpl['unverified_fields'])}"
        base = str(tpl.get("note") or "").strip()
        tpl["note"] = (f"{base}；{extra}" if base else
                       f"按 {tpl['sample_year']} 年配比练习；{extra}")
    return tpl


def catalog_record(exam: str, count: int | None = None) -> dict:
    """卷目登记：在归类结果上补来源版本、原始题位、缺图缺题与登记状态。"""
    meta = classify_exam(exam, count)
    key = f"{meta.get('target')}-{meta.get('year')}-{meta.get('paper') or 'all'}"
    rec = PAPER_CATALOG.get(key)
    meta["catalog_key"] = key
    meta["registered"] = bool(rec)
    meta["source_version"] = (rec or {}).get("source_version", "")
    meta["original_order"] = bool((rec or {}).get("original_order"))
    meta["missing"] = list((rec or {}).get("missing") or [])
    meta["kind"] = (rec or {}).get("kind") or meta.get("status", "")
    meta["catalog_note"] = (rec or {}).get("note", "")
    return meta


def _match_query(meta: dict, q: str) -> bool:
    words = [w for w in re.split(r"\s+", (q or "").strip()) if w]
    if not words:
        return True
    # 国考驻内蒙古职位仍归国考：同时搜「国考 + 内蒙古」时不把内蒙古当区考限制
    if any(w in ("国考", "国家公务员") for w in words):
        words = [w for w in words if w not in ("内蒙古", "内蒙", "区考")]
    exam = meta.get("exam", "").lower()
    for w in words:
        lw = w.lower()
        if w in ("国考", "国家公务员") or lw == "guokao":
            if meta.get("target") != "guokao":
                return False
        elif w in ("区考", "内蒙", "内蒙古"):
            if meta.get("target") != "neimenggu":
                return False
        elif w == "省考":
            if meta.get("target") not in ("neimenggu", "other"):
                return False
            if not any(k in meta.get("exam", "") for k in ("公务员", "联考", "省考")):
                return False
        elif w in ("事业编", "事业单位"):
            if not any(k in meta.get("exam", "") for k in ("事业单位", "事业编", "职测")):
                return False
        elif w == "行测":
            if meta.get("subject") != "行测":
                return False
        elif w == "申论":
            if meta.get("subject") != "申论":
                return False
        else:
            hay = " ".join([
                exam,
                meta.get("target_name", "").lower(),
                meta.get("paper_name", "").lower(),
                meta.get("year", ""),
            ])
            if lw not in hay:
                return False
    return True


def matches_filters(meta: dict, target: str = "", year: str = "",
                    paper: str = "", subject: str = "", status: str = "",
                    q: str = "") -> bool:
    """判断一条卷目元数据是否命中目录筛选条件。"""
    t = (target or "").strip()
    if t and t not in ("all", "全部"):
        if t == "shiye_c":
            t = "other"
        if t in ("guokao", "neimenggu"):
            if meta.get("target") != t:
                return False
        elif t == "other":
            if meta.get("target") != "other":
                return False
        elif meta.get("target") != t:
            return False
    if year and meta.get("year") != str(year).strip():
        return False
    p = (paper or "").strip()
    if p:
        if meta.get("target") == "neimenggu" and meta.get("subject") == "行测":
            # 行测按年度共享：两类申论卷别都可见
            pass
        elif meta.get("target") == "guokao":
            if meta.get("paper") != p:
                return False
        elif meta.get("target") == "other":
            if meta.get("paper") not in ("", p, "general"):
                return False
        elif meta.get("paper") != p:
            return False
    if subject and meta.get("subject") != subject:
        return False
    if status and meta.get("status") != status:
        return False
    if q and not _match_query(meta, q):
        return False
    return True


def exam_filter_match(exam: str, target: str = "", paper: str = "",
                      year: str = "") -> bool:
    """只按目标/卷别/年度判断一份卷是否属于目标范围（组卷候选过滤用）。"""
    if not (target or paper or year):
        return True
    meta = classify_exam(exam)
    if year and meta.get("year") != str(year).strip():
        return False
    if target in ("guokao", "neimenggu"):
        if meta.get("target") != target:
            return False
    elif target in ("other", "shiye_c"):
        if meta.get("target") != "other":
            return False
    if paper:
        if meta.get("target") == "guokao":
            if meta.get("paper") != paper:
                return False
        elif meta.get("target") == "neimenggu" and meta.get("subject") == "行测":
            pass
        elif meta.get("target") == "other":
            pass
        elif meta.get("paper") != paper:
            return False
    return True

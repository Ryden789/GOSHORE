"""EXAM-P2-001 结构化面试追问会话（纯逻辑模块，双端共用）。

四套原创情境：每个情境有首问、两轮追问候选分支、通用兜底分支、参考要点与自评清单。
追问按「首答是否覆盖关键行动」选择：先看缺失组（组内关键词都未出现才算缺失），
再看命中组（至少一个关键词出现）；候选按声明顺序取第一个命中，并记录触发原因与
被引用的原答原句。无法定位原句时回落到通用分支。

评分沿用内容 40% / 逻辑 30% / 表达 30% 的训练权重：每轮先加权，再对已有效评分的
轮次取平均；无有效评分只显示已完成轮数。重说不覆盖原答，另存一条记录并给出句级
前后对照。
"""
from __future__ import annotations

import copy
import difflib
import re

SCENARIO_VERSION = 1
ROUNDS_PLANNED = 3          # 首答 + 两轮追问
SCORE_WEIGHTS = {"content": 0.4, "logic": 0.3, "express": 0.3}

SCENARIOS: list[dict] = [
    {
        "id": "gk_general",
        "title": "试点报修量翻倍",
        "role": "国考综合管理岗位",
        "target": "guokao",
        "paper": "city",
        "category": "综合分析",
        "situation": "你所在的市局在两个区试点便民报修。推广后报修量增长一倍，平均停水时间下降。"
                     "负责人要求你明天给出是否全面推广的意见。",
        "facts": ["报修量增长一倍", "平均停水时间下降", "两个试点设施老化程度不同",
                  "明天要给出是否推广的意见"],
        "question": "负责人让你明天给出是否推广的意见，你如何准备？",
        "branches": {
            "1": [
                {"id": "b1_data_missing", "kind": "missing_action",
                 "when": {"all_missing": [["数据", "口径", "统计", "指标"]]},
                 "ask": "今晚最先向谁要哪两项数据？",
                 "reason": "首答只说要加大调研，没说明今晚先要哪些数据",
                 "focus": ["数据来源", "统计口径"]},
                {"id": "b1_compare", "kind": "new_constraint",
                 "when": {"any_terms": [["数据", "口径", "统计", "指标"]],
                          "all_missing": [["老化", "设施条件", "可比", "相近"]]},
                 "ask": "两个试点设施老化程度不同，如何比较？",
                 "reason": "首答已给出数据来源，尚未处理两类试点的可比性",
                 "focus": ["可比性", "分组对照"]},
            ],
            "2": [
                {"id": "b2_ranking_missing", "kind": "missing_action",
                 "when": {"all_missing": [["排名", "局限", "不能", "误用"]]},
                 "ask": "会上有人要求根据报修量给基层排名，你怎样解释指标的局限？",
                 "reason": "首答未涉及指标误用与排名风险",
                 "focus": ["指标局限", "排名风险"]},
                {"id": "b2_ranking", "kind": "new_constraint",
                 "when": {"any_terms": [["排名", "局限"]]},
                 "ask": "如果领导坚持用报修量排名，你会提出哪些替代或补充指标？",
                 "reason": "首答已提到排名风险，继续追问替代指标",
                 "focus": ["替代指标", "考核口径"]},
            ],
        },
        "fallback": {
            "1": {"ask": "如果只能用一个指标判断是否推广，你选哪个？为什么？",
                  "reason": "首答没有可定位的关键行动，按通用分支继续"},
            "2": {"ask": "会上有人要求根据报修量给基层排名，你怎样解释指标的局限？",
                  "reason": "首答没有可定位的原句，按通用分支继续"},
        },
        "reference": "①核实统计口径，分开分析故障变化与渠道改善；②选择设备条件相近的地区，"
                     "对照修复时长和回访情况；③说明可推广条件与尚待核实事项；④对排名要求说明"
                     "报修量同时受渠道畅通程度影响，不能直接比较基层工作水平。",
        "self_check": ["说明数据来源与统计口径", "区分故障变化与渠道改善",
                       "选择设备条件相近的地区对照", "给出可推广条件与待核事项"],
    },
    {
        "id": "gk_enforcement",
        "title": "举报照片无法识别设备",
        "role": "国考行政执法岗位",
        "target": "guokao",
        "paper": "enforcement",
        "category": "应急应变",
        "situation": "群众举报设备被替换，照片模糊，企业要求立即消除影响。你是接访人员。",
        "facts": ["举报照片模糊，无法辨认设备编号", "企业要求立即消除影响",
                  "线索可能超出本部门职责"],
        "question": "群众举报设备被替换，照片模糊，企业要求立即消除影响。你作为接访人员，如何处理？",
        "branches": {
            "1": [
                {"id": "b1_conclusion", "kind": "missing_action",
                 "when": {"any_terms": [["确认", "认定", "属实", "确实替换"]],
                          "all_missing": [["证据", "编号", "核实", "核查", "记录"]]},
                 "ask": "哪条现有证据足以确认设备身份？",
                 "reason": "首答直接下结论，未说明可支撑结论的证据",
                 "focus": ["证据来源", "结论边界"]},
                {"id": "b1_transfer", "kind": "missing_action",
                 "when": {"all_missing": [["职责", "移送", "转办", "交接"]]},
                 "ask": "如果线索超出本部门职责，如何交接？",
                 "reason": "首答未交代职责核对与移送办法",
                 "focus": ["职责核对", "移送交接"]},
                {"id": "b1_evidence", "kind": "new_constraint",
                 "when": {"any_terms": [["职责", "移送", "核查", "记录"]]},
                 "ask": "现有照片无法辨认设备编号，你会再核哪些材料？",
                 "reason": "首答已交代职责与核查，继续追问证据来源",
                 "focus": ["多源证据", "核对材料"]},
            ],
            "2": [
                {"id": "b2_response_missing", "kind": "missing_action",
                 "when": {"all_missing": [["说明", "回应", "解释", "依据"]]},
                 "ask": "举报人要求马上在群里公布企业名单，你如何现场回应？",
                 "reason": "首答未涉及对外回应口径",
                 "focus": ["现场回应", "公布边界"]},
                {"id": "b2_response", "kind": "new_constraint",
                 "when": {"any_terms": [["回应", "说明", "依据"]]},
                 "ask": "企业要求当天消除影响，你怎样在回应里区分已核事实和待查线索？",
                 "reason": "首答已有回应意识，继续检验事实与线索的区分",
                 "focus": ["已核事实", "待查线索"]},
            ],
        },
        "fallback": {
            "1": {"ask": "照片模糊的情况下，你最先固定哪两项证据？",
                  "reason": "首答没有可定位的关键行动，按通用分支继续"},
            "2": {"ask": "举报人要求马上在群里公布企业名单，你如何现场回应？",
                  "reason": "首答没有可定位的原句，按通用分支继续"},
        },
        "reference": "①登记事实和诉求，核对职责与材料；②按规定核查或移送，并告知办理去向；"
                     "③对举报人与企业分别说明办理方式和反馈渠道，区分已核事实与待查线索；"
                     "④不在查实前公布企业名单，说明公布的条件与依据。",
        "self_check": ["登记事实与诉求", "核对职责与材料", "按规定核查或移送",
                       "向相关方说明办理方式与反馈渠道", "区分已核事实与待查线索"],
    },
    {
        "id": "nm_coordination",
        "title": "高峰接驳与牧民通行",
        "role": "内蒙古盟市协调岗位",
        "target": "neimenggu",
        "paper": "league",
        "category": "应急应变",
        "situation": "节日期间景区入口拥堵，游客排队，周边居民反映出行受影响。给你半天时间组织协调。",
        "facts": ["景区入口和核心观景点在高峰时段排队", "周边居民出行受影响",
                  "短期没有新增车辆"],
        "question": "节日期间景区入口拥堵，游客排队，周边居民反映出行受影响。给你半天时间组织协调，"
                    "你安排哪些工作？",
        "branches": {
            "1": [
                {"id": "b1_only_bus", "kind": "missing_action",
                 "when": {"any_terms": [["增车", "加车", "增加车辆"]],
                          "all_missing": [["调度", "分流", "错峰", "通行", "信息发布"]]},
                 "ask": "短期没有新增车辆，先调整哪两个环节？",
                 "reason": "首答只安排增车，未考虑无新增车辆时的调度与分流",
                 "focus": ["调度调整", "现场分流"]},
                {"id": "b1_notice_missing", "kind": "missing_action",
                 "when": {"all_missing": [["告知", "通知", "发布", "提示"]]},
                 "ask": "如何让居民和游客都及时知道调整方案？",
                 "reason": "首答未说明信息发布方式",
                 "focus": ["信息发布", "告知渠道"]},
                {"id": "b1_priority", "kind": "new_constraint",
                 "when": {"any_terms": [["调度", "分流", "通行"]]},
                 "ask": "居民通行和游客排队同时出现，你先保哪一头？依据是什么？",
                 "reason": "首答已安排调度分流，继续检验优先级判断",
                 "focus": ["优先级", "依据"]},
            ],
            "2": [
                {"id": "b2_verify_missing", "kind": "missing_action",
                 "when": {"all_missing": [["核实", "数据", "客流", "比较", "等待时长"]]},
                 "ask": "景区说客流增长证明服务变好，如何核实？",
                 "reason": "首答未给出核实服务成效的方法",
                 "focus": ["成效核实", "指标对比"]},
                {"id": "b2_verify", "kind": "new_constraint",
                 "when": {"any_terms": [["核实", "比较", "数据"]]},
                 "ask": "如果等待时长下降但投诉变多，你怎样判断服务是否真的变好？",
                 "reason": "首答已提出核实，继续检验指标冲突时的判断",
                 "focus": ["指标冲突", "综合判断"]},
            ],
        },
        "fallback": {
            "1": {"ask": "半天时间里，你先协调哪三个单位？",
                  "reason": "首答没有可定位的关键行动，按通用分支继续"},
            "2": {"ask": "景区说客流增长证明服务变好，如何核实？",
                  "reason": "首答没有可定位的原句，按通用分支继续"},
        },
        "reference": "①先核实人流、车流与重点路段；②协调公交调度、景区分流、居民通行与信息发布；"
                     "③比较等待时长、滞留点、投诉和应急通道可用性；④说明不能以客流增长直接"
                     "证明服务变好。",
        "self_check": ["核实人流车流与重点路段", "协调调度、分流、通行与信息发布",
                       "比较等待时长、滞留点和投诉", "检查应急通道可用性"],
    },
    {
        "id": "nm_county",
        "title": "老人错过清运车",
        "role": "内蒙古旗县现场岗位",
        "target": "neimenggu",
        "paper": "county",
        "category": "应急应变",
        "situation": "收运日期临时调整，老人没收到消息，站在服务点质疑工作人员推诿。",
        "facts": ["收运日期临时调整", "通知没有送到老人", "老人情绪激动，认为是推诿"],
        "question": "收运日期临时调整，老人没收到消息，站在服务点质疑工作人员推诿。"
                    "请直接向老人说明你接下来会怎样处理。",
        "branches": {
            "1": [
                {"id": "b1_phone_gap", "kind": "new_constraint",
                 "when": {"any_terms": [["没有手机", "不会用", "智能手机", "没有智能"]]},
                 "ask": "老人没有智能手机，你会用哪些线下渠道联系，并怎样把结果反馈给他？",
                 "reason": "首答已提到老人不会用手机，继续追问线下渠道与反馈",
                 "focus": ["线下渠道", "反馈办法"]},
                {"id": "b1_phone_only", "kind": "missing_action",
                 "when": {"any_terms": [["手机", "小程序", "微信群", "线上"]],
                          "all_missing": [["电话", "上门", "入户", "当面", "村务栏"]]},
                 "ask": "老人没有智能手机怎么办？",
                 "reason": "首答只建议用手机，未提供线下替代渠道",
                 "focus": ["替代渠道", "可及性"]},
                {"id": "b1_register_missing", "kind": "missing_action",
                 "when": {"all_missing": [["登记", "记录", "地址"]]},
                 "ask": "负责的车队暂时联系不上，现场怎样回复？",
                 "reason": "首答未说明登记信息与暂时联系不上时的回复办法",
                 "focus": ["登记信息", "临时回复"]},
            ],
            "2": [
                {"id": "b2_report_missing", "kind": "missing_action",
                 "when": {"all_missing": [["汇报", "报告", "负责人", "复盘", "名单"]]},
                 "ask": "类似情况在三个嘎查重复出现，你会怎样向负责人汇报并防止再次发生？",
                 "reason": "首答未涉及重复问题的汇报与预防",
                 "focus": ["汇报对象", "防止再发"]},
                {"id": "b2_report", "kind": "new_constraint",
                 "when": {"any_terms": [["汇报", "报告", "防止", "复盘", "名单"]]},
                 "ask": "汇报里你会写哪两项可以核对的数据，说明问题不是偶发？",
                 "reason": "首答已有汇报意识，继续追问可核对的数据",
                 "focus": ["可核数据", "重复次数"]},
            ],
        },
        "fallback": {
            "1": {"ask": "老人现在最需要你当场回复哪两件事？",
                  "reason": "首答没有可定位的关键行动，按通用分支继续"},
            "2": {"ask": "三个嘎查重复出现同样问题，你先改哪一个环节？",
                  "reason": "首答没有可定位的原句，按通用分支继续"},
        },
        "reference": "①先了解地址与漏收时间，耐心听完诉求，不争辩；②登记并协助联系车队，"
                     "约定可兑现的下一次反馈时间；③用电话或线下联络补足渠道，核对班表变更与"
                     "通知名单；④向负责人汇报重复出现的嘎查与数据，推动建立变更通知核对环节。",
        "self_check": ["先了解地址与漏收时间", "登记并协助联系", "约定可兑现的反馈时间",
                       "用电话或线下联络补足渠道", "核对班表变更与通知名单"],
    },
]

_SCENARIO_MAP = {s["id"]: s for s in SCENARIOS}
_PUNCT_RE = re.compile(r"\s+")

# 版本存档：发布时冻结当前内容；旧会话继续练习与回放始终用其会话版本。
_ARCHIVE: dict[tuple[str, int], dict] = {
    (s["id"], SCENARIO_VERSION): copy.deepcopy(s) for s in SCENARIOS
}


def scenario_list() -> list[dict]:
    """公开情境列表（不含参考要点与自评清单）。"""
    return [public_scenario(s["id"]) for s in SCENARIOS]


def get_scenario(scid: str, version: int | None = None) -> dict | None:
    """按会话版本取情境内容；未指定版本取当前版本。"""
    sid = str(scid or "")
    if version:
        arch = _ARCHIVE.get((sid, int(version)))
        if arch:
            return arch
        if int(version) != SCENARIO_VERSION:
            return None
    return _SCENARIO_MAP.get(sid)


def public_scenario(scid: str, version: int | None = None) -> dict | None:
    """练习进行中可见的情境信息：只给已知事实与首问，参考要点留到结束。"""
    s = get_scenario(scid, version)
    if not s:
        return None
    return {
        "id": s["id"], "title": s["title"], "role": s["role"],
        "target": s["target"], "paper": s["paper"], "category": s["category"],
        "situation": s["situation"], "facts": list(s["facts"]),
        "question": s["question"], "rounds_planned": ROUNDS_PLANNED,
        "scenario_version": SCENARIO_VERSION if version is None else int(version),
    }


def _sentences(text: str) -> list[str]:
    return [x.strip() for x in re.split(r"[。！？；\n]+", str(text or "")) if x.strip()]


def _quote(answer: str, terms: list[str]) -> str:
    for sent in _sentences(answer):
        if any(t in sent for t in terms):
            return sent[:120]
    return ""


def _flatten(when: dict) -> list[str]:
    out: list[str] = []
    for key in ("all_missing", "any_terms"):
        for group in when.get(key) or []:
            out.extend(group)
    return out


def _match_branch(branch: dict, answer: str) -> bool:
    text = _PUNCT_RE.sub("", str(answer or ""))
    when = branch.get("when") or {}
    holes = when.get("all_missing") or []
    if any(any(t in text for t in group) for group in holes):
        return False        # 该组关键词已出现 → 不算缺失，本分支不成立
    any_terms = when.get("any_terms") or []
    if any_terms and not any(any(t in text for t in group) for group in any_terms):
        return False
    return True


def next_question(scid: str, round_no: int, answer: str,
                  version: int | None = None) -> dict:
    """根据上一轮回答选择下一轮追问。

    `round_no` 是刚提交的轮次（0 = 首答），返回的是第 `round_no + 1` 轮问题。
    返回 source=branch 表示命中情境分支，general 表示回落到通用分支。
    分支由回答中的关键词触发时必须能定位到原答原句（`quote`），
    定位不到就跳过该分支；全部候选都定位不到时回落到通用分支。
    """
    s = get_scenario(scid, version)
    if not s:
        return {"ok": False, "error": "未知情境"}
    target_round = int(round_no) + 1
    if target_round >= ROUNDS_PLANNED:
        return {"ok": True, "finished": True, "round_no": target_round}
    cands = (s.get("branches") or {}).get(str(target_round)) or []
    for b in cands:
        if not _match_branch(b, answer):
            continue
        when = b.get("when") or {}
        quote = _quote(answer, _flatten(when))
        if when.get("any_terms") and not quote:
            continue        # 回答命中关键词却找不到可核原句 → 不用该分支
        return {
            "ok": True, "finished": False, "round_no": target_round,
            "question": b["ask"], "source": "branch", "branch_id": b["id"],
            "kind": b.get("kind", ""), "reason": b.get("reason", ""),
            "quote": quote, "focus": list(b.get("focus") or []),
        }
    fb = (s.get("fallback") or {}).get(str(target_round)) or {}
    return {
        "ok": True, "finished": False, "round_no": target_round,
        "question": fb.get("ask") or s["question"], "source": "general",
        "branch_id": "", "kind": "general",
        "reason": fb.get("reason", "无法定位可核原句，回落到通用分支"),
        "quote": "", "focus": [],
    }


def hints(scid: str, version: int | None = None) -> dict:
    """点评失败时的降级内容：预置追问与自评清单（不给参考要点）。"""
    s = get_scenario(scid, version)
    if not s:
        return {"ok": False, "error": "未知情境"}
    preset: list[dict] = []
    for rnd in ("1", "2"):
        for b in (s.get("branches") or {}).get(rnd) or []:
            preset.append({"round_no": int(rnd), "question": b["ask"],
                           "focus": list(b.get("focus") or [])})
        fb = (s.get("fallback") or {}).get(rnd) or {}
        if fb.get("ask"):
            preset.append({"round_no": int(rnd), "question": fb["ask"],
                           "focus": []})
    return {
        "ok": True, "scenario": s["id"], "title": s["title"],
        "self_check": list(s["self_check"]),
        "preset_followups": preset,
        "note": "在线点评不可用时，可先按预置追问与自评清单自查；恢复网络后可对任一已答轮次补评。",
    }


def _num(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def round_total(content, logic, express) -> float:
    """单轮加权分（内容 40% / 逻辑 30% / 表达 30%）。"""
    return round(_num(content) * SCORE_WEIGHTS["content"]
                 + _num(logic) * SCORE_WEIGHTS["logic"]
                 + _num(express) * SCORE_WEIGHTS["express"], 1)


def aggregate(rounds: list[dict]) -> dict:
    """对已有效评分的作答轮次求均值；重说记录另列修订表现，不计入首次成绩。"""
    answers = [r for r in rounds if str(r.get("kind") or "answer") != "retell"]
    graded = [r for r in answers if str(r.get("grade_status") or "") == "graded"]
    per_round = [{
        "round_no": r.get("round_no"), "total": round_total(
            r.get("content_score"), r.get("logic_score"), r.get("express_score")),
        "content": _num(r.get("content_score")),
        "logic": _num(r.get("logic_score")),
        "express": _num(r.get("express_score")),
    } for r in graded]
    retells = [{
        "round_no": r.get("round_no"), "attempt": r.get("attempt") or 1,
        "graded": str(r.get("grade_status") or "") == "graded",
        "total": (round_total(r.get("content_score"), r.get("logic_score"),
                              r.get("express_score"))
                  if str(r.get("grade_status") or "") == "graded" else None),
        "content": _num(r.get("content_score")),
        "logic": _num(r.get("logic_score")),
        "express": _num(r.get("express_score")),
        "change": r.get("change") or {},
    } for r in rounds if str(r.get("kind") or "") == "retell"]

    def _avg(key):
        if not per_round:
            return None
        return round(sum(x[key] for x in per_round) / len(per_round), 1)

    retell_totals = [x["total"] for x in retells if x["total"] is not None]
    return {
        "rounds": len(answers),
        "graded": len(graded),
        "avg_total": _avg("total"),
        "avg_content": _avg("content"),
        "avg_logic": _avg("logic"),
        "avg_express": _avg("express"),
        "per_round": per_round,
        "ungraded": len(answers) - len(graded),
        "retells": retells,
        "retell_graded": len(retell_totals),
        "retell_avg_total": (round(sum(retell_totals) / len(retell_totals), 1)
                             if retell_totals else None),
    }


def retell_change(before: str, after: str) -> dict:
    """重说前后对照：定位第一处被替换的句子，给出原句与改后句。"""
    a = _sentences(before)
    b = _sentences(after)
    sm = difflib.SequenceMatcher(None, a, b)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag in ("replace", "delete", "insert"):
            return {
                "changed": tag != "equal",
                "kind": tag,
                "before": "".join(a[i1:i2])[:160],
                "after": "".join(b[j1:j2])[:160],
                "ratio": round(sm.ratio(), 3),
            }
    return {"changed": False, "kind": "equal", "before": before[:160],
            "after": after[:160], "ratio": 1.0}


def report(scid: str, rounds: list[dict], version: int | None = None) -> dict:
    """结束后才给出的报告：参考要点、自评清单、逐轮与聚合成绩、重说修订表现。"""
    s = get_scenario(scid, version)
    if not s:
        return {"ok": False, "error": "未知情境"}
    agg = aggregate(rounds)
    return {
        "ok": True,
        "scenario": s["id"],
        "title": s["title"],
        "rounds_planned": ROUNDS_PLANNED,
        "rounds_done": agg["rounds"],
        "reference": s["reference"],
        "self_check": list(s["self_check"]),
        "scores": agg,
        "retells": agg["retells"],
        "note": ("在线点评不可用时可按自评清单自评，本轮不计入成绩；"
                 "时限与形式以招录机关当年面试公告为准。"),
    }

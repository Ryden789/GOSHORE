#!/usr/bin/env python
"""申论批改稳定性与准确性评测：固定题目/材料/作答，连批 N 次。

这是**联网**脚本（需要 DeepSeek API Key，优先读设置，其次环境变量 DEEPSEEK_API_KEY），
一次性人工跑，不进 CI：

    python scripts/eval_grade_consistency.py                     # 默认 3 次
    python scripts/eval_grade_consistency.py --runs 5            # 多批几次更稳
    python scripts/eval_grade_consistency.py --category sl_dazuowen --total 40
    python scripts/eval_grade_consistency.py --no-bank           # 无真题采分点（AI 自拟）
    python scripts/eval_grade_consistency.py --no-bank \
        --human-score 13 --human-points "延伸产业链,机械化智能化,科技支撑,销售渠道" \
        --report-json logs/eval_grade_nobank.json --report-md logs/eval_grade_nobank.md

门槛（设计文档 G1）：
  - 总分标准差 ≤ 1.5
  - 得分点名称两两 Jaccard ≥ 0.7

低于门槛退出码 1，方便肉眼判断这次改动是否让评分更漂。
稳定性（标准差、Jaccard）与准确性（相对人工参考的分数偏差、要点覆盖）分节报告。
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import itertools
import json
import os
import re
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import ai, essay_rubric, exam_bank  # noqa: E402

# 默认用 2023 四川省市卷第 1 题（填空式归纳概括，采分点最清楚）

QUESTION = ("请根据\"给定资料1\"，归纳概括A省推进农业高质量发展的举措。（15分）"
            "要求：全面准确，条理清晰，语言简洁。不超过200字。")

MATERIAL = (
    "材料1\n"
    "A省是农业大省。近年来，A省围绕棉花、葡萄酒、骆驼奶等特色产业做文章："
    "把棉花从种植延伸到纺织、服装，建成全产业链；葡萄酒产业与文旅结合，"
    "打造酒庄集群；骆驼奶从养殖到加工再到品牌销售，形成闭环。"
    "在种植端，北斗导航自动驾驶拖拉机、无人机植保大面积推开，"
    "高标准农田连片建设，节水滴灌覆盖塔河流域，水资源按方计量。"
    "省里还组建了农业科技特派员队伍，把技术送到田间地头；"
    "与科研院所共建试验站，推广耐旱品种。"
    "销售端，冷链物流和电商直播把农产品卖到全国；"
    "区域公用品牌统一包装、统一标准，溢价明显。"
)

ANSWER = (
    "一是延伸产业链。围绕棉花、葡萄酒、骆驼奶等特色产业，从种养延伸到加工、销售，"
    "建成全产业链。二是推进机械化智能化。推广北斗导航自动驾驶、无人机植保，"
    "建设高标准农田，配套节水滴灌与水资源计量。三是强化科技支撑。"
    "组建科技特派员队伍，与科研院所共建试验站，推广耐旱品种。"
    "四是打通销售渠道。建设冷链物流，发展电商直播，打造区域公用品牌，"
    "统一包装与标准。"
)

# 固定评测用例：default 为 P2 基线；gx/fj 为独立复测题（不同试卷、不同材料与作答）
CASES = {
    "default": {
        "question": QUESTION,
        "material": MATERIAL,
        "answer": ANSWER,
        "category": "sl_guina",
        "total": 15.0,
        "human_score": 13.0,
        "human_points": ["延伸产业链", "机械化智能化", "科技支撑", "销售渠道"],
        "human_note": "评测者人工参考（非阅卷专家）",
    },
    "gx": {
        "question": ('根据"给定资料1"，概括C市在推进城乡融合发展方面的主要做法。（15分）\n'
                     '要求：（1）全面准确，条理清晰；（2）不超过200字。'),
        "material": (
            "材料1\nC市推进城乡融合发展：推动交通基础设施互联互通，开通城际公交，方便群众出行；"
            "建立人才双向交流机制，选派干部挂职锻炼；推动产业协同发展，共建产业项目，打造企业生态圈；"
            "推进公共服务资源共享，实施跨区域供水工程，推动基本公共服务均等化。"
        ),
        "answer": (
            "一是推动交通基础设施互联互通。开通城际公交，便利城乡群众出行。"
            "二是建立人才双向交流机制。选派干部挂职锻炼，促进城乡人才流动。"
            "三是推动产业协同发展。共建产业项目，打造企业生态圈。"
            "四是推进公共服务资源共享。实施跨区域供水工程，推动基本公共服务均等化。"
        ),
        "category": "sl_guina",
        "total": 15.0,
        "human_score": 14.0,
        "human_points": ["交通基础设施互联互通", "人才双向交流机制", "产业协同发展", "公共服务资源共享"],
        "human_note": "评测者人工参考（非阅卷专家；独立复测题）",
    },
    "fj": {
        "question": ('请根据"给定资料1"，谈谈曾林社区是如何做好"村改居"后半篇文章的。（15分）'
                     '要求：全面、准确、有条理。不超过300字。'),
        "material": (
            "材料1\n曾林社区以“近邻”“聚邻”“惠邻”三邻工作法推进“党建+”邻里中心建设："
            "建设一心多点便民服务圈，打造居家养老服务；挖掘本土文化，建设人才驿站；"
            "建立红色网格组织体系，推动服务下沉网格；引入社工组织，搭建线上线下议事平台；"
            "联合共建卫生健康服务站，推动资源人员下沉，常态化开展服务活动。"
        ),
        "answer": (
            "一是近邻服务便民。建设一心多点便民服务圈，完善居家养老照料服务，挖掘本土文化，建设人才驿站。"
            "二是聚邻组织聚力。建立红色网格组织体系，推动服务下沉网格，引入社工组织，搭建线上线下议事平台。"
            "三是惠邻健康惠民。联合共建卫生健康服务站，推动资源人员下沉，常态化开展服务活动。"
        ),
        "category": "sl_guina",
        "total": 15.0,
        "human_score": 12.5,
        "human_points": ["近邻", "聚邻", "惠邻"],
        "human_note": "评测者人工参考（非阅卷专家；独立复测题）",
    },
}


def get_case(name: str) -> dict:
    if name not in CASES:
        raise KeyError(name)
    return CASES[name]


def norm_name(name: str) -> str:
    """比对要点名称前先去掉序号/标点/空白，避免「一、」这类噪声拉低 Jaccard。"""
    return re.sub(r"[\s，。、；：（）()\[\]【】\"'“”·—\-0-9.①-⑳一二三四五六七八九十]+",
                  "", name or "")


def jaccard(a: set[str], b: set[str]) -> float:
    if not a and not b:
        return 1.0
    return len(a & b) / len(a | b)


def _point_overlap(a: str, b: str) -> float:
    """两个要点名的字面重合度：包含关系记 1，否则按字符集合重合系数（min 分母）。"""
    na, nb = norm_name(a), norm_name(b)
    if not na or not nb:
        return 0.0
    if na == nb or na in nb or nb in na:
        return 1.0
    sa, sb = set(na), set(nb)
    return len(sa & sb) / min(len(sa), len(sb))


def fuzzy_jaccard(a: set[str], b: set[str], threshold: float = 0.5) -> float:
    """要点内容模糊重合度（补充诊断）：允许同义改写，按最大匹配贪心配对。

    精确 Jaccard 仍作为门槛判定；该指标用于区分“内容漂移”和“只是命名措辞不同”。
    """
    left, right = list(a), list(b)
    if not left and not right:
        return 1.0
    pairs: list[tuple[float, int, int]] = []
    for i, x in enumerate(left):
        for j, y in enumerate(right):
            ov = _point_overlap(x, y)
            if ov >= threshold:
                pairs.append((ov, i, j))
    pairs.sort(reverse=True)
    used_i: set[int] = set()
    used_j: set[int] = set()
    matched = 0
    for _ov, i, j in pairs:
        if i in used_i or j in used_j:
            continue
        used_i.add(i)
        used_j.add(j)
        matched += 1
    union = len(left) + len(right) - matched
    return matched / union if union else 1.0


def resolve_reference(category: str, use_bank: bool, question: str = QUESTION,
                      material: str = MATERIAL) -> tuple[str, str]:
    """有真题命中就用固定子项清单；否则返回空串走 AI 自拟要点。"""
    if not use_bank:
        return "", "ai_generated"
    try:
        hit = exam_bank.match(question, material, category)
        if hit and hit["confidence"] == "high":
            return exam_bank.build_reference(hit["exam_id"], hit["q_no"]), "exam_bank"
    except exam_bank.ExamBankError as e:  # 数据坏了不该让评测莫名其妙挂掉
        print(f"真题库读取失败，回落 AI 自拟：{e}", file=sys.stderr)
    return "", "ai_generated"


async def grade_once(category: str, total: float, reference: str,
                     question: str = QUESTION, material: str = MATERIAL,
                     answer: str = ANSWER, material_guard: bool = True) -> dict | None:
    messages = essay_rubric.build_grade_messages(
        category, total, question, material, answer, reference)
    if not material_guard:
        # 仅用于 A/B 复测：去掉生产提示词里的材料一致性约束
        messages[1]["content"] = messages[1]["content"].replace(
            essay_rubric.MATERIAL_GUARD_NOTE, "")
    raw = await ai.chat_once(messages, temperature=0.2)
    return essay_rubric.parse_grade_json(raw)


def _load_rubric_cache(path: str) -> dict:
    if not path:
        return {}
    p = Path(path)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_rubric_cache(path: str, cache: dict) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")


async def resolve_cached_rubric(category: str, total: float, question: str,
                                material: str, cache_path: str) -> tuple[str, bool]:
    """无真题模式：按题目+材料取缓存固定要点；缺失则生成一次并落盘。"""
    if not cache_path or not material.strip():
        return "", False
    cache = _load_rubric_cache(cache_path)
    key = essay_rubric.rubric_cache_key(category, total, question, material)
    cached = cache.get(key)
    if isinstance(cached, str) and cached.strip():
        return cached, True
    try:
        raw = await ai.chat_once(
            essay_rubric.build_rubric_messages(category, total, question, material), 0.2)
    except RuntimeError:
        return "", False
    points = essay_rubric.parse_rubric_json(raw, total)
    if not points:
        return "", False
    ref = essay_rubric.render_rubric_reference(points)
    cache[key] = ref
    _save_rubric_cache(cache_path, cache)
    return ref, True


def parse_human_points(raw: str) -> list[str]:
    return [x.strip() for x in re.split(r"[,，;；\n]+", raw or "") if x.strip()]


def point_matches(ai_name: str, human_point: str) -> bool:
    """判断 AI 要点名是否覆盖人工参考要点：包含关系或字符重合系数 ≥ 0.7。"""
    a, h = norm_name(ai_name), norm_name(human_point)
    if not a or not h:
        return False
    if a == h or h in a or a in h:
        return True
    sa, sh = set(a), set(h)
    if not sa or not sh:
        return False
    return len(sa & sh) / min(len(sa), len(sh)) >= 0.7


def match_human_points(ai_names: set[str], human_points: list[str]) -> list[dict]:
    out = []
    for hp in human_points:
        hit = sorted(n for n in ai_names if point_matches(n, hp))
        out.append({"human_point": hp, "matched": bool(hit), "matched_ai_points": hit})
    return out


def build_stability(results: list[dict], max_std: float, min_jaccard: float) -> dict:
    scores = [float(p["score"]) for p in results]
    std = statistics.pstdev(scores) if len(scores) > 1 else 0.0
    names = [{norm_name(pt["name"]) for pt in p.get("points", [])} for p in results]
    pairs = list(itertools.combinations(range(len(names)), 2))
    jac = [jaccard(names[i], names[j]) for i, j in pairs]
    fuzzy = [fuzzy_jaccard(names[i], names[j]) for i, j in pairs]
    min_jac = min(jac) if jac else 1.0
    shared = set.intersection(*names) if names else set()
    return {
        "scores": scores,
        "mean_score": round(statistics.mean(scores), 4),
        "std": round(std, 4),
        "min_score": min(scores),
        "max_score": max(scores),
        "score_range": round(max(scores) - min(scores), 4),
        "min_jaccard": round(min_jac, 4),
        "mean_jaccard": round(statistics.mean(jac), 4) if jac else 1.0,
        "pair_jaccards": [round(x, 4) for x in jac],
        "fuzzy_min_jaccard": round(min(fuzzy), 4) if fuzzy else 1.0,
        "fuzzy_mean_jaccard": round(statistics.mean(fuzzy), 4) if fuzzy else 1.0,
        "fuzzy_pair_jaccards": [round(x, 4) for x in fuzzy],
        "shared_points": sorted(shared),
        "thresholds": {"max_std": max_std, "min_jaccard": min_jaccard},
        "passed": bool(std <= max_std and min_jac >= min_jaccard),
    }


def build_accuracy(results: list[dict], human_score: float | None,
                   human_points: list[str], human_note: str = "") -> dict | None:
    """准确性：相对人工参考的分数偏差与要点覆盖，与稳定性分开。"""
    if human_score is None and not human_points:
        return None
    scores = [float(p["score"]) for p in results]
    mean_score = statistics.mean(scores) if scores else 0.0
    union_names: set[str] = set()
    for p in results:
        union_names.update(norm_name(pt["name"]) for pt in p.get("points", []))
    out: dict = {
        "human_note": human_note or "评测者人工参考（非阅卷专家）",
        "human_score": human_score,
        "human_points": human_points,
    }
    if human_score is not None:
        errors = [s - human_score for s in scores]
        out.update({
            "mean_score": round(mean_score, 4),
            "mean_error": round(statistics.mean(errors), 4),
            "mean_abs_error": round(statistics.mean(abs(e) for e in errors), 4),
            "max_abs_error": round(max(abs(e) for e in errors), 4),
            "score_errors": [round(e, 4) for e in errors],
        })
    if human_points:
        matches = match_human_points(union_names, human_points)
        covered = [m["human_point"] for m in matches if m["matched"]]
        out.update({
            "point_matches": matches,
            "covered_count": len(covered),
            "human_point_count": len(human_points),
            "coverage": round(len(covered) / len(human_points), 4),
            "ai_point_union": sorted(union_names),
        })
    return out


def _fmt_points(p: dict) -> str:
    pts = p.get("points") or []
    return "；".join(
        f"{pt.get('name', '')}({pt.get('status', '')},{pt.get('score', '')}/{pt.get('full', '')})"
        for pt in pts) or "—"


def render_report_md(report: dict) -> str:
    st = report["stability"]
    ac = report.get("accuracy")
    lines: list[str] = []
    lines.append("# 申论批改稳定性与准确性评测报告")
    lines.append("")
    lines.append(f"- 生成时间：{report['generated_at']}")
    lines.append(f"- 标签：{report.get('label') or '—'}")
    lines.append(f"- 固定输入：用例 `{report.get('case', 'default')}`，题型 `{report['params']['category']}`，"
                 f"满分 {report['params']['total']:g}，连批 {report['params']['runs']} 次，"
                 f"采分点来源 `{report['reference_origin']}`"
                 + ("（A/B 临时关闭材料一致性约束）" if report["params"].get("legacy_guard") else "")
                 + ("（固定评分要点缓存生效）" if report["params"].get("rubric_cached") else ""))
    lines.append(f"- 可复跑参数：`{report['params']['command']}`")
    lines.append("- 说明：稳定性与准确性分开报告；准确性以固定人工参考核对，不把模型输出当金标。")
    lines.append("")
    lines.append("## 1. 稳定性")
    lines.append("")
    lines.append(f"- 总分序列：{'、'.join(f'{s:g}' for s in st['scores'])}")
    lines.append(f"- 均值 {st['mean_score']:.2f}，标准差 {st['std']:.2f}，极差 {st['score_range']:.2f}")
    lines.append(f"- 要点精确 Jaccard 两两最低 {st['min_jaccard']:.2f}，均值 {st['mean_jaccard']:.2f}")
    lines.append(f"- 要点内容模糊重合度（字面覆盖≥0.5，补充诊断）最低 {st.get('fuzzy_min_jaccard', 0):.2f}，"
                 f"均值 {st.get('fuzzy_mean_jaccard', 0):.2f}")
    lines.append(f"- 每次都出现的要点 {len(st['shared_points'])} 条："
                 + ("；".join(st["shared_points"]) or "—"))
    lines.append(f"- 门槛：标准差 ≤ {st['thresholds']['max_std']:g} 且 Jaccard ≥ "
                 f"{st['thresholds']['min_jaccard']:g} → **{'达标' if st['passed'] else '不达标'}**")
    lines.append("")
    lines.append("## 2. 准确性（人工参考核对）")
    lines.append("")
    if not ac:
        lines.append("本次未提供人工参考分数/要点，未计算准确性。")
    else:
        lines.append(f"- 人工参考：{ac.get('human_note', '')}")
        if ac.get("human_score") is not None:
            lines.append(f"- 人工参考分数 {ac['human_score']:g}；AI 均分 {ac.get('mean_score', 0):.2f}，"
                         f"均分偏差 {ac.get('mean_error', 0):+.2f}，平均绝对误差 {ac.get('mean_abs_error', 0):.2f}，"
                         f"最大绝对误差 {ac.get('max_abs_error', 0):.2f}")
        if ac.get("human_points"):
            lines.append(f"- 人工要点覆盖 {ac['covered_count']}/{ac['human_point_count']}"
                         f"（覆盖率 {ac['coverage'] * 100:.1f}%）")
            for m in ac.get("point_matches", []):
                status = "命中" if m["matched"] else "未命中"
                hit = "、".join(m["matched_ai_points"]) or "—"
                lines.append(f"  - {m['human_point']}：{status}（AI 对应：{hit}）")
    lines.append("")
    lines.append("## 3. 逐次明细")
    lines.append("")
    for i, p in enumerate(report["runs"], 1):
        lines.append(f"### 第 {i} 次")
        lines.append("")
        lines.append(f"- 总分 {p['score']:g}，档位 {p.get('level') or '未标档'}，"
                     f"要点 {len(p.get('points') or [])} 条")
        lines.append(f"- 要点：{_fmt_points(p)}")
        if p.get("summary"):
            lines.append(f"- 总评：{p['summary']}")
        lines.append("")
    lines.append("## 4. 固定输入")
    lines.append("")
    lines.append("### 题目")
    lines.append("")
    lines.append(report["fixed_input"]["question"])
    lines.append("")
    lines.append("### 作答")
    lines.append("")
    lines.append(report["fixed_input"]["answer"])
    lines.append("")
    ref = report["fixed_input"].get("reference") or ""
    lines.append("### 采分点参考")
    lines.append("")
    lines.append(ref if ref else "（无真题采分点，由 AI 自拟）")
    lines.append("")
    return "\n".join(lines)


def _ensure_api_key() -> bool:
    s = ai.load_settings()
    if s.get("deepseek_api_key"):
        return True
    env_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not env_key:
        return False
    orig = ai.load_settings

    def _patched():
        d = orig()
        if not d.get("deepseek_api_key"):
            d["deepseek_api_key"] = env_key
        return d

    ai.load_settings = _patched
    return True


def main() -> int:
    ap = argparse.ArgumentParser(description="申论批改稳定性与准确性评测（联网）")
    ap.add_argument("--runs", type=int, default=3, help="连批次数，默认 3")
    ap.add_argument("--case", default="default", choices=sorted(CASES),
                    help="固定用例：default 为 P2 基线；gx/fj 为独立复测题")
    ap.add_argument("--category", default="", help="默认取用例题型")
    ap.add_argument("--total", type=float, default=0.0, help="默认取用例满分")
    ap.add_argument("--min-jaccard", type=float, default=0.7)
    ap.add_argument("--max-std", type=float, default=1.5)
    ap.add_argument("--no-bank", action="store_true",
                    help="即使命中真题库也不用固定子项（测 AI 自拟要点的稳定性）")
    ap.add_argument("--legacy-guard", action="store_true",
                    help="仅用于 A/B 复测：临时去掉生产提示词的材料一致性约束")
    ap.add_argument("--human-score", type=float, default=None,
                    help="人工参考分数（仅用于准确性核对，不影响稳定性门槛）")
    ap.add_argument("--human-points", default=None,
                    help="人工参考要点，逗号/分号分隔；不传则取用例默认")
    ap.add_argument("--human-note", default="")
    ap.add_argument("--label", default="", help="报告标签，如 with_bank / no_bank")
    ap.add_argument("--report-json", default="", help="机读报告输出路径")
    ap.add_argument("--report-md", default="", help="人读报告输出路径")
    ap.add_argument("--rubric-cache", default="",
                    help="无真题模式固定评分要点缓存文件（首次生成并落盘，后续复用）")
    args = ap.parse_args()

    case = get_case(args.case)
    category = args.category or case["category"]
    total = args.total or case["total"]
    question = case["question"]
    material = case["material"]
    answer = case["answer"]
    human_score = args.human_score if args.human_score is not None else case["human_score"]
    human_points_raw = args.human_points if args.human_points is not None else ",".join(case["human_points"])
    human_note = args.human_note or case["human_note"]

    if category not in essay_rubric.RUBRICS:
        ap.error(f"未知题型 {category}，可选：{', '.join(essay_rubric.RUBRICS)}")
    if not _ensure_api_key():
        print("未配置 DeepSeek API Key，先在「设置」里填好或设置环境变量 DEEPSEEK_API_KEY 再跑（此脚本必须联网）。",
              file=sys.stderr)
        return 2

    reference, origin = resolve_reference(category, not args.no_bank, question, material)
    rubric_cached = False
    if origin == "ai_generated" and args.rubric_cache and material.strip():
        reference, rubric_cached = asyncio.run(resolve_cached_rubric(
            category, total, question, material, args.rubric_cache))
    print(f"用例：{args.case} · 采分点来源：{'真题库固定子项' if origin == 'exam_bank' else 'AI 自拟'}"
          + ("（固定要点缓存）" if rubric_cached else "")
          + (f"（{len(reference.splitlines())} 条子项）" if reference else ""),
          file=sys.stderr)

    results: list[dict] = []
    for i in range(args.runs):
        print(f"  · 第 {i + 1}/{args.runs} 次批改…", file=sys.stderr)
        p = asyncio.run(grade_once(
            category, total, reference, question, material, answer,
            material_guard=not args.legacy_guard))
        if p is None:
            print("解析失败（模型没按 JSON 契约返回），本次作废。", file=sys.stderr)
            return 2
        results.append(p)

    st = build_stability(results, args.max_std, args.min_jaccard)
    human_points = parse_human_points(human_points_raw)
    accuracy = build_accuracy(results, human_score, human_points, human_note)
    scores = st["scores"]

    print()
    print(f"用例 {args.case} · 题型 {category}（满分 {total:g}）· 采分点来源 {origin} · 连批 {args.runs} 次"
          + (" · 已临时关闭材料一致性约束" if args.legacy_guard else ""))
    print("  总分：" + "、".join(f"{s:g}" for s in scores))
    print(f"  均值 {st['mean_score']:.2f}　标准差 {st['std']:.2f}")
    print(f"  要点精确 Jaccard 两两最低 {st['min_jaccard']:.2f}")
    print(f"  要点内容模糊重合度最低 {st.get('fuzzy_min_jaccard', 0):.2f}")
    print(f"  每次都出现的要点 {len(st['shared_points'])} 条：" + ("；".join(st["shared_points"]) or "—"))
    for p in results:
        print(f"  · {p['score']:g} 分 / {p['level'] or '未标档'} / {len(p['points'])} 条要点")
    if accuracy:
        print("  准确性（人工参考）：", end="")
        parts = []
        if accuracy.get("human_score") is not None:
            parts.append(f"均分偏差 {accuracy['mean_error']:+.2f}，"
                         f"平均绝对误差 {accuracy['mean_abs_error']:.2f}")
        if accuracy.get("human_points"):
            parts.append(f"要点覆盖 {accuracy['covered_count']}/{accuracy['human_point_count']}"
                         f"（{accuracy['coverage'] * 100:.1f}%）")
        print("；".join(parts))

    ok = st["passed"]
    print()
    print(f"判定：{'达标' if ok else '不达标'}"
          f"（标准差 ≤{args.max_std:g} 且 Jaccard ≥{args.min_jaccard:g}）")

    if args.report_json or args.report_md:
        report = {
            "generated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "label": args.label or ("no_bank" if args.no_bank else "with_bank"),
            "case": args.case,
            "params": {
                "case": args.case,
                "category": category,
                "total": total,
                "runs": args.runs,
                "no_bank": args.no_bank,
                "legacy_guard": args.legacy_guard,
                "reference_origin": origin,
                "min_jaccard": args.min_jaccard,
                "max_std": args.max_std,
                "human_score": human_score,
                "human_points": human_points,
                "human_note": human_note,
                "rubric_cached": rubric_cached,
                "rubric_cache": args.rubric_cache,
                "command": "python scripts/eval_grade_consistency.py " + " ".join(sys.argv[1:]),
            },
            "reference_origin": origin,
            "fixed_input": {
                "question": question,
                "material": material,
                "answer": answer,
                "reference": reference,
            },
            "stability": st,
            "accuracy": accuracy,
            "runs": results,
        }
        if args.report_json:
            pj = Path(args.report_json)
            pj.parent.mkdir(parents=True, exist_ok=True)
            pj.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        if args.report_md:
            pm = Path(args.report_md)
            pm.parent.mkdir(parents=True, exist_ok=True)
            pm.write_text(render_report_md(report), encoding="utf-8")
        print(f"报告：{args.report_json or '—'} / {args.report_md or '—'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

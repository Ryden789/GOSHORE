"""评分一致性脚本的报告口径测试（纯函数，不联网）。"""
from __future__ import annotations

from scripts import eval_grade_consistency as eg


def _run(score: float, names: list[str]) -> dict:
    return {
        "score": score,
        "level": "一类",
        "summary": "测试总评",
        "points": [{"name": n, "status": "命中", "score": 1.0, "full": 1.0} for n in names],
    }


def test_parse_human_points():
    assert eg.parse_human_points("延伸产业链，机械化智能化; 科技支撑\n销售渠道") == [
        "延伸产业链", "机械化智能化", "科技支撑", "销售渠道"]
    assert eg.parse_human_points("") == []


def test_cases_have_required_fields():
    assert set(eg.CASES) == {"default", "gx", "fj"}
    for name in eg.CASES:
        c = eg.get_case(name)
        assert c["question"] and c["material"] and c["answer"]
        assert c["category"] in ("sl_guina", "sl_fenxi", "sl_yingyongwen", "sl_dazuowen")
        assert c["human_score"] > 0 and c["human_points"]
    assert eg.get_case("default")["question"] == eg.QUESTION


def test_point_matches_contains_and_overlap():
    assert eg.point_matches("延伸产业链", "延伸产业链")
    assert eg.point_matches("一、延伸产业链", "延伸产业链")
    assert eg.point_matches("特色产业全产业链", "产业链")
    assert not eg.point_matches("冷链物流与电商", "科技支撑")


def test_fuzzy_jaccard_allows_synonym_wording():
    a = {"特色产业全产业链", "农业机械化智能化", "冷链物流与电商"}
    b = {"特色产业", "农机智能化推广", "冷链物流"}
    assert eg.fuzzy_jaccard(a, b) >= 0.5
    assert eg.jaccard(a, b) == 0.0
    assert eg.fuzzy_jaccard(set(), set()) == 1.0


def test_build_stability_pass_and_fail():
    names = ["延伸产业链", "机械化智能化", "科技支撑", "销售渠道"]
    st = eg.build_stability([_run(9, names), _run(6, names), _run(7.5, names)], 1.5, 0.7)
    assert st["scores"] == [9.0, 6.0, 7.5]
    assert st["mean_score"] == 7.5
    assert st["std"] == 1.2247
    assert st["min_jaccard"] == 1.0
    assert st["shared_points"] == sorted(names)
    assert st["passed"] is True

    unstable = eg.build_stability(
        [_run(13, ["延伸产业链", "科技支撑"]), _run(13.5, ["特色产业全产业链", "科技特派员"])],
        1.5, 0.7)
    assert unstable["std"] <= 1.5
    assert unstable["min_jaccard"] == 0.0
    assert unstable["passed"] is False


def test_build_accuracy_score_and_points():
    results = [_run(12, ["延伸产业链", "科技支撑"]), _run(14, ["延伸产业链", "其他要点"])]
    ac = eg.build_accuracy(results, 13, ["延伸产业链", "科技支撑"])
    assert ac["mean_score"] == 13.0
    assert ac["mean_error"] == 0.0
    assert ac["mean_abs_error"] == 1.0
    assert ac["max_abs_error"] == 1.0
    assert ac["covered_count"] == 2
    assert ac["coverage"] == 1.0
    assert all(m["matched"] for m in ac["point_matches"])

    ac2 = eg.build_accuracy(results, None, [])
    assert ac2 is None


def test_render_report_md_sections():
    results = [_run(13, ["延伸产业链", "科技支撑"]), _run(14, ["延伸产业链", "科技支撑"])]
    st = eg.build_stability(results, 1.5, 0.7)
    ac = eg.build_accuracy(results, 13, ["延伸产业链", "科技支撑"])
    report = {
        "generated_at": "2026-12-27 22:00:00",
        "label": "no_bank",
        "params": {"category": "sl_guina", "total": 15.0, "runs": 2,
                   "command": "python scripts/eval_grade_consistency.py --no-bank"},
        "reference_origin": "ai_generated",
        "fixed_input": {"question": "题目", "material": "材料", "answer": "作答", "reference": ""},
        "stability": st,
        "accuracy": ac,
        "runs": results,
    }
    md = eg.render_report_md(report)
    assert "## 1. 稳定性" in md
    assert "## 2. 准确性（人工参考核对）" in md
    assert "## 3. 逐次明细" in md
    assert "均分偏差 +0.50" in md
    assert "人工要点覆盖 2/2" in md

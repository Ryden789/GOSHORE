"""OCR 评测口径、合成样本生成与报告结构测试（不跑真实 OCR 引擎）。"""
from __future__ import annotations

import json
import random
from pathlib import Path

from tools.ocr_toolkit import engine as ocr_engine
from tools.ocr_toolkit import evaluate as ev
from tools.ocr_toolkit import make_synth_eval, run_eval


class _FakeResult:
    def __init__(self, text: str, status: str = ocr_engine.STATUS_OK, error: str = ""):
        self.text = text
        self.lines = text.splitlines()
        self.scores = [0.9] * len(self.lines)
        self.engine = "fake"
        self.elapsed_ms = 12.5
        self.status = status
        self.error = error


def test_metrics_exact_and_substitution():
    exact = ev.evaluate_pair("第一段，测试。\n第二行", "第一段，测试。\n第二行")
    assert exact["cer"] == 0
    assert exact["char_accuracy"] == 1
    assert exact["line_accuracy"] == 1
    assert exact["manual_edit_chars"] == 0

    sub = ev.evaluate_pair("abc", "axc")
    assert sub["edit_distance"] == 1
    assert sub["manual_edit_chars"] == 1
    assert sub["substitutions"] == 1
    assert sub["insertions"] == 0 and sub["deletions"] == 0
    assert sub["cer"] == round(1 / 3, 6)
    assert sub["char_accuracy"] == round(2 / 3, 6)
    assert sub["confusion_pairs"] == [["b", "x", 1]]


def test_metrics_count_punctuation_and_whitespace():
    # 标点计入 CER；换行/空白不计
    r = ev.evaluate_pair("你好，世界。", "你好世界。")
    assert r["gold_chars"] == 6
    assert r["edit_distance"] == 1
    assert r["cer"] == round(1 / 6, 6)

    r2 = ev.evaluate_pair("第一行\n第二行", "第一行 第二行")
    assert r2["edit_distance"] == 0
    assert r2["char_accuracy"] == 1


def test_metrics_insert_delete_and_line_accuracy():
    ins = ev.evaluate_pair("abcd", "abXcd")
    assert (ins["insertions"], ins["deletions"], ins["substitutions"]) == (1, 0, 0)
    assert ins["manual_edit_chars"] == 1

    dele = ev.evaluate_pair("abcd", "abd")
    assert (dele["insertions"], dele["deletions"], dele["substitutions"]) == (0, 1, 0)

    merged = ev.evaluate_pair("第一行\n第二行", "第一行第二行")
    assert merged["line_accuracy"] == 0.0
    assert merged["matched_lines"] == 0 and merged["gold_lines"] == 2

    split = ev.evaluate_pair("第一行\n第二行", "第一行\n第二行\n")
    assert split["line_accuracy"] == 1.0


def test_aggregate_and_confusions():
    rows = [
        {"status": "OK", "gold_chars": 10, "edit_distance": 1, "cer": 0.1,
         "char_accuracy": 0.9, "line_accuracy": 1.0, "matched_lines": 2, "gold_lines": 2,
         "manual_edit_chars": 1, "elapsed_ms": 100.0, "confusion_pairs": [["甲", "乙", 2]]},
        {"status": "OK", "gold_chars": 20, "edit_distance": 1, "cer": 0.05,
         "char_accuracy": 0.95, "line_accuracy": 0.5, "matched_lines": 1, "gold_lines": 2,
         "manual_edit_chars": 1, "elapsed_ms": 300.0, "confusion_pairs": [["甲", "乙", 1], ["丙", "丁", 1]]},
        {"status": "INIT_FAILED", "gold_chars": 10, "edit_distance": 0, "cer": 0.0,
         "char_accuracy": 0.0, "line_accuracy": 0.0, "matched_lines": 0, "gold_lines": 0,
         "manual_edit_chars": 0, "elapsed_ms": 0.0, "confusion_pairs": []},
    ]
    agg = ev.aggregate(rows)
    assert agg["samples"] == 3 and agg["ok"] == 2 and agg["failed"] == 1
    assert agg["gold_chars"] == 30 and agg["edit_distance"] == 2
    assert agg["cer"] == round(2 / 30, 6)
    assert agg["char_accuracy"] == round(1 - 2 / 30, 6)
    assert agg["line_accuracy"] == round(3 / 4, 6)
    assert agg["mean_manual_edit_chars"] == 1.0
    assert agg["mean_elapsed_ms"] == 200.0
    assert ev.merge_confusions(rows, top=2) == [["甲", "乙", 3], ["丙", "丁", 1]]


def test_synth_dataset_deterministic_and_in_range(tmp_path: Path):
    m1 = make_synth_eval.generate_dataset(tmp_path / "a", per_split=1, seed=123)
    m2 = make_synth_eval.generate_dataset(tmp_path / "b", per_split=1, seed=123)
    assert [s["split"] for s in m1["samples"]] == list(make_synth_eval.SPLITS)
    assert m1["generator_version"] == "v2"
    assert m1 == m2
    for s in m1["samples"]:
        assert 400 <= s["chars"] <= 1000
        img = tmp_path / "a" / s["image"]
        label = tmp_path / "a" / s["label"]
        assert img.is_file() and label.is_file()
        assert len(ev.clean_text(label.read_text(encoding="utf-8"))) == s["chars"]
        assert (tmp_path / "a" / s["image"]).read_bytes() == (tmp_path / "b" / s["image"]).read_bytes()
        if s["split"] == "涂改":
            assert s["strike_marks"] > 0


def test_correction_tokens_exclude_struck_chars_from_gold():
    rng = random.Random(7)
    para = make_synth_eval.PARAGRAPHS[0]
    tokens = make_synth_eval._make_correction_tokens([para], rng)
    assert any(struck for _, struck in tokens)
    assert "".join(ch for ch, struck in tokens if not struck) == para


def test_run_eval_report_with_fake_engine(tmp_path: Path):
    make_synth_eval.generate_dataset(tmp_path / "data", per_split=1, seed=123)

    def fake_recognize(image_path: str, engine: str):
        img = Path(image_path)
        label = tmp_path / "data" / "labels" / f"{img.stem}.txt"
        return _FakeResult(label.read_text(encoding="utf-8"))

    report = run_eval.run_eval(
        tmp_path / "data", ["rapid"], top_confusions=5, worst=2,
        command="python tools/ocr_toolkit/run_eval.py --engines rapid",
        recognize_fn=fake_recognize)
    eng = report["engines"]["rapid"]
    assert eng["status"] == ocr_engine.STATUS_OK
    assert eng["overall"]["ok"] == 4
    assert eng["overall"]["char_accuracy"] == 1.0
    assert report["sample_scope"]["kind"] == "synthetic_handwriting"
    assert report["sample_scope"]["per_split"] == {"工整": 1, "快速": 1, "弱光": 1, "涂改": 1}
    md = run_eval.render_markdown(report)
    assert "## 1. 总览" in md and "## 4. 失败样例" in md and "合成" in md
    json.dumps(report, ensure_ascii=False)


def test_run_eval_reports_failed_engine(tmp_path: Path):
    make_synth_eval.generate_dataset(tmp_path / "data", per_split=1, seed=123)

    def failed_recognize(image_path: str, engine: str):
        return _FakeResult("", ocr_engine.STATUS_FAILED, "模拟初始化失败")

    report = run_eval.run_eval(
        tmp_path / "data", ["rapid"], recognize_fn=failed_recognize)
    eng = report["engines"]["rapid"]
    assert eng["status"] == ocr_engine.STATUS_FAILED
    assert eng["error"] == "模拟初始化失败"
    assert eng["overall"]["ok"] == 0 and eng["overall"]["failed"] == 4
    assert "模拟初始化失败" in run_eval.render_markdown(report)


def test_unknown_engine_returns_missing_status():
    res = ocr_engine.recognize("not-exist.jpg", "not-an-engine")
    assert res.status == ocr_engine.STATUS_MISSING
    assert "不支持的引擎" in res.error


def test_deepseek_engine_wrapper_uses_production_ocr(tmp_path: Path, monkeypatch):
    from app import config, ocr

    img = tmp_path / "sample.jpg"
    img.write_bytes(b"fake-jpeg")
    seen = {}

    monkeypatch.setattr(config, "load_settings", lambda: {
        "deepseek_api_key": "test-key", "deepseek_model": "fake-vision"})
    monkeypatch.setattr(config, "vision_model", lambda s=None: "fake-vision")

    async def fake_recognize(data_url, settings, mode="general"):
        seen.update(data_url=data_url, settings=settings, mode=mode)
        return {"text": "第一行\n第二行", "chars": 6, "mode": mode}

    monkeypatch.setattr(ocr, "recognize", fake_recognize)
    ocr_engine._ENGINES.pop("deepseek", None)
    ocr_engine._INIT_ERRORS.pop("deepseek", None)
    try:
        res = ocr_engine.recognize(str(img), "deepseek")
    finally:
        ocr_engine._ENGINES.pop("deepseek", None)
        ocr_engine._INIT_ERRORS.pop("deepseek", None)
    assert res.status == ocr_engine.STATUS_OK
    assert res.text == "第一行\n第二行" and res.lines == ["第一行", "第二行"]
    assert res.engine == "deepseek-vision"
    assert seen["mode"] == "essay"
    assert seen["data_url"].startswith("data:image/jpeg;base64,")
    assert seen["settings"]["deepseek_api_key"] == "test-key"

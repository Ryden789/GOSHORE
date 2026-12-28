"""OCR 词表纠错工具单测（OCR-001 P2 / OCR-002）。"""
from __future__ import annotations

import csv
import json
from pathlib import Path

from tools.ocr_toolkit import corrector, run_correct


def test_glossary_and_confusables_meet_minimum_scale():
    glossary = corrector.load_glossary()
    assert len(glossary) >= 150
    assert len(glossary) == len(set(glossary))
    assert all(len(w) >= 3 for w in glossary)
    assert "新质生产力" in glossary and "乡村振兴战略" in glossary
    raw = corrector.GLOSSARY_PATH.read_text(encoding="utf-8")
    assert "version: v1" in raw and "count:" in raw

    conf = corrector.load_confusables()
    assert len(conf) >= 30
    assert "声" in conf["生"] and "生" in conf["声"]
    assert "新" in conf["亲"] and "亲" in conf["新"]


def test_l2_fix_same_first_char_and_audit_fields():
    text = "新质声产力是核心"
    changes, suspicious = corrector.suggest_corrections(text)
    assert suspicious == []
    assert len(changes) == 1
    ch = changes[0]
    assert set(ch) == set(corrector.CHANGE_FIELDS)
    assert ch["line"] == 1 and ch["start"] == 0 and ch["end"] == 5
    assert ch["raw"] == "新质声产力" and ch["suggest"] == "新质生产力"
    assert ch["rule"] == "L2"
    assert "新质生产力" in ch["basis"]
    assert 0 < ch["confidence"] <= 1
    # 默认只建议不替换
    assert text == "新质声产力是核心"
    assert corrector.apply_changes(text, changes) == "新质生产力是核心"


def test_l3_fix_first_char_confusion():
    text = "亲质生产力需要加强"
    changes, _ = corrector.suggest_corrections(text)
    assert len(changes) == 1
    ch = changes[0]
    assert ch["rule"] == "L3"
    assert ch["raw"] == "亲质生产力" and ch["suggest"] == "新质生产力"
    assert "亲→新" in ch["basis"]
    assert corrector.apply_changes(text, changes) == "新质生产力需要加强"


def test_l2_requires_same_first_char_and_skips_exact_glossary():
    # 首字不同不能走 L2；且没有形近字候选时不产生建议
    changes, _ = corrector.suggest_corrections("资质生产力很重要")
    assert all(ch["rule"] != "L2" for ch in changes)

    clean = "新质生产力是核心，我们要学习新方法。"
    changes, suspicious = corrector.suggest_corrections(clean)
    assert changes == [] and suspicious == []
    assert corrector.apply_changes(clean, changes) == clean


def test_l4_low_confidence_line_marked_without_changes():
    text = "这是一段完全正常的普通文字"
    changes, suspicious = corrector.suggest_corrections(text, line_scores=[0.55])
    assert changes == []
    assert len(suspicious) == 1
    assert suspicious[0]["line"] == 1 and suspicious[0]["score"] == 0.55

    changes, suspicious = corrector.suggest_corrections(text, line_scores=[0.95])
    assert changes == [] and suspicious == []


def test_insertion_before_last_char_not_misreplaced():
    # 涂改插入字落在词末字之前时，整窗替换会重复末字，应跳过而不是误替换
    for text in ("以人民为中草心", "共建共治共误享"):
        changes, _ = corrector.suggest_corrections(text)
        assert changes == []
    # 插入字在词中时仍能修复
    changes, _ = corrector.suggest_corrections("文华化自信")
    assert [ch["suggest"] for ch in changes] == ["文化自信"]


def test_multiple_changes_non_overlapping_and_no_chain():
    text = "新质声产力推动乡村震兴战略"
    changes, _ = corrector.suggest_corrections(text)
    assert len(changes) == 2
    assert [ch["suggest"] for ch in changes] == ["新质生产力", "乡村振兴战略"]
    # 同一位置只保留一条
    assert len({(ch["line"], ch["start"]) for ch in changes}) == len(changes)
    assert corrector.apply_changes(text, changes) == "新质生产力推动乡村振兴战略"


def test_apply_changes_preserves_line_endings_and_skips_stale():
    text = "第一行\n新质声产力\r\n第三行"
    changes, _ = corrector.suggest_corrections(text)
    assert len(changes) == 1 and changes[0]["line"] == 2
    assert corrector.apply_changes(text, changes) == "第一行\n新质生产力\r\n第三行"
    stale = [{**changes[0], "raw": "不存在"}]
    assert corrector.apply_changes(text, stale) == text


def test_corrector_does_not_reference_labels():
    source = Path(corrector.__file__).read_text(encoding="utf-8")
    assert "labels" not in source.lower()


def test_single_cli_outputs_json_and_csv(tmp_path: Path, capsys):
    out_csv = tmp_path / "changes.csv"
    rc = run_correct.main(["--text", "新质声产力是核心", "--out-csv", str(out_csv)])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["change_count"] == 1 and payload["applied"] is False
    assert payload["changes"][0]["suggest"] == "新质生产力"
    with out_csv.open(encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 1
    for field in corrector.CHANGE_FIELDS:
        assert field in rows[0] and rows[0][field] != ""


def test_false_replacement_detection():
    gold = "新质生产力是核心"
    raw = "新质声产力是核心"
    good = {"line": 1, "start": 0, "end": 5, "raw": "新质声产力",
            "suggest": "新质生产力", "rule": "L2", "basis": "x", "confidence": 0.86}
    bad = {**good, "suggest": "新质资力"}
    assert run_correct._false_replacement(gold, raw, good) == (False, -1)
    is_false, delta = run_correct._false_replacement(gold, raw, bad)
    assert is_false is True and delta >= 0

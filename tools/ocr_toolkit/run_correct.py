"""词表纠错 CLI（OCR-001 P2）：单文本输出建议；批量评测输出纠错前后指标与 CSV。

用法：
    python tools/ocr_toolkit/run_correct.py --input answer.txt --out-csv logs/correct.csv
    python tools/ocr_toolkit/run_correct.py --text "新质声产力是核心"
    python tools/ocr_toolkit/run_correct.py --eval-dir data/ocr_eval --engine rapid \
        --out-csv logs/correct_20261228_ocr_v2_rapid.csv \
        --report-json logs/eval_20261228_ocr_v2_rapid_corrected.json \
        --report-md logs/eval_20261228_ocr_v2_rapid_corrected.md

说明：
- 纠错器只接收识别文本，不读取 labels/；批量模式由本 CLI 在纠错完成后读取金标做评测。
- 默认不改原文；批量报告中的「纠错后」指标是把建议显式 apply 后的上限参考，不代表自动替换上线。
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.ocr_toolkit import corrector  # noqa: E402
from tools.ocr_toolkit import engine as ocr_engine  # noqa: E402
from tools.ocr_toolkit.evaluate import aggregate, evaluate_pair  # noqa: E402

CSV_FIELDS = ["sample_id", *corrector.CHANGE_FIELDS, "correct"]


def _write_changes_csv(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, "") for k in CSV_FIELDS})


def _single_mode(args, glossary, confusables) -> int:
    if args.input:
        text = Path(args.input).read_text(encoding="utf-8")
    else:
        text = args.text or ""
    changes, suspicious = corrector.suggest_corrections(text, glossary, confusables)
    payload = {
        "change_count": len(changes),
        "changes": changes,
        "suspicious": suspicious,
        "applied": False,
        "note": "默认只输出建议，原文未被修改；人工确认后可调用 corrector.apply_changes",
    }
    if args.out_csv:
        _write_changes_csv(Path(args.out_csv), changes)
        payload["out_csv"] = args.out_csv
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _false_replacement(gold_text: str, text: str, change: dict) -> tuple[bool, int]:
    """单条建议应用后编辑距离是否变差/不变（正确修复应减少 1）。"""
    before = evaluate_pair(gold_text, text)["edit_distance"]
    after = evaluate_pair(gold_text, corrector.apply_changes(text, [change]))["edit_distance"]
    return after >= before, after - before


def _eval_mode(args, glossary, confusables) -> int:
    from tools.ocr_toolkit.run_eval import discover_samples

    data_dir = Path(args.eval_dir)
    samples, scope = discover_samples(data_dir)
    if args.limit:
        samples = samples[:args.limit]
    rows: list[dict] = []
    csv_rows: list[dict] = []
    sample_details: list[dict] = []
    total_changes = 0
    total_false = 0
    total_correct = 0
    total_correction_ms = 0.0

    for sample in samples:
        res = ocr_engine.recognize(str(sample["image_path"]), args.engine)
        if res.status != ocr_engine.STATUS_OK:
            sample_details.append({
                "id": sample["id"], "split": sample.get("split", ""),
                "status": res.status, "error": res.error,
            })
            continue
        raw_text = res.text
        t0 = time.perf_counter()
        changes, suspicious = corrector.suggest_corrections(raw_text, glossary, confusables)
        corr_ms = (time.perf_counter() - t0) * 1000.0
        total_correction_ms += corr_ms
        corrected_text = corrector.apply_changes(raw_text, changes)
        before = evaluate_pair(sample["gold_text"], raw_text)
        after = evaluate_pair(sample["gold_text"], corrected_text)
        false_count = 0
        for ch in changes:
            is_false, delta = _false_replacement(sample["gold_text"], raw_text, ch)
            if is_false:
                false_count += 1
            else:
                total_correct += 1
            csv_rows.append({
                "sample_id": sample["id"],
                **ch,
                "correct": "" if is_false else "yes",
            })
        total_changes += len(changes)
        total_false += false_count
        sample_details.append({
            "id": sample["id"],
            "split": sample.get("split", ""),
            "status": res.status,
            "before_char_accuracy": before["char_accuracy"],
            "after_char_accuracy": after["char_accuracy"],
            "before_edit_distance": before["edit_distance"],
            "after_edit_distance": after["edit_distance"],
            "changes": len(changes),
            "false_replacements": false_count,
            "suspicious": len(suspicious),
            "correction_ms": round(corr_ms, 2),
            "ocr_elapsed_ms": res.elapsed_ms,
            "change_list": changes,
        })
        rows.append({
            **before,
            "status": res.status,
            "after_edit_distance": after["edit_distance"],
            "after_char_accuracy": after["char_accuracy"],
        })

    agg_before = aggregate(rows)
    after_edits = sum(int(s.get("after_edit_distance", s["edit_distance"])) for s in rows)
    gold_chars = agg_before["gold_chars"]
    after_cer = after_edits / gold_chars if gold_chars else 0.0
    after_acc = 1.0 - after_cer
    delta_pp = (after_acc - agg_before["char_accuracy"]) * 100.0
    ok_samples = len(rows)
    report = {
        "generated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "mode": "ocr_corrector_eval",
        "engine": args.engine,
        "engine_label": ocr_engine.engine_label(args.engine),
        "engine_version": ocr_engine.engine_version(args.engine),
        "scope": scope,
        "glossary_count": len(glossary),
        "confusable_groups": len(confusables),
        "params": {
            "apply_mode": "explicit_apply_changes_for_metrics_only",
            "false_replacement_rule": "单条建议应用后编辑距离未减少（>= 原距离）计为误替换",
            "a3_threshold_pp": 1.5,
        },
        "overall": {
            "samples": len(samples),
            "ok": ok_samples,
            "gold_chars": gold_chars,
            "before_edit_distance": agg_before["edit_distance"],
            "after_edit_distance": after_edits,
            "before_cer": agg_before["cer"],
            "after_cer": round(after_cer, 6),
            "before_char_accuracy": agg_before["char_accuracy"],
            "after_char_accuracy": round(after_acc, 6),
            "char_accuracy_delta_pp": round(delta_pp, 4),
            "line_accuracy_before": agg_before["line_accuracy"],
            "changes": total_changes,
            "correct_changes": total_correct,
            "false_replacements": total_false,
            "suspicious": sum(int(s.get("suspicious", 0)) for s in sample_details),
            "mean_correction_ms": round(total_correction_ms / ok_samples, 2) if ok_samples else 0.0,
            "a3_met": bool(delta_pp >= 1.5 and total_false == 0),
        },
        "samples": sample_details,
    }

    if args.out_csv:
        _write_changes_csv(Path(args.out_csv), csv_rows)
        report["out_csv"] = args.out_csv
    if args.report_json:
        p = Path(args.report_json)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.report_md:
        _write_markdown(Path(args.report_md), report)

    ov = report["overall"]
    print(f"纠错评测：{report['engine_label']} 成功 {ov['ok']}/{ov['samples']}；"
          f"字准确率 {ov['before_char_accuracy'] * 100:.2f}% → {ov['after_char_accuracy'] * 100:.2f}%"
          f"（{ov['char_accuracy_delta_pp']:+.2f}pp）；changes {ov['changes']}，"
          f"误替换 {ov['false_replacements']}；平均纠错耗时 {ov['mean_correction_ms']:.1f} ms")
    if args.out_csv:
        print(f"CSV: {args.out_csv}")
    if args.report_json:
        print(f"JSON: {args.report_json}")
    if args.report_md:
        print(f"MD:   {args.report_md}")
    return 0


def _write_markdown(path: Path, report: dict) -> None:
    ov = report["overall"]
    lines = [
        "# OCR 词表纠错评测报告",
        "",
        f"- 生成时间：{report['generated_at']}",
        f"- 引擎：{report['engine_label']}（{report['engine_version']}）",
        f"- 样本：{ov['samples']} 份（成功 {ov['ok']}）；范围：{report['scope'].get('kind')}",
        f"- 词表：{report['glossary_count']} 条；形近字映射字符：{report['confusable_groups']}",
        "- 口径：纠错器只接收 OCR 文本，不读取 labels/；默认只建议不替换；"
        "「纠错后」指标为显式应用建议后的上限参考。",
        f"- 误替换口径：{report['params']['false_replacement_rule']}",
        "",
        "## 1. 总览",
        "",
        "| 指标 | 纠错前 | 纠错后 | 变化 |",
        "|---|---|---|---|",
        f"| 字准确率 | {ov['before_char_accuracy'] * 100:.2f}% | {ov['after_char_accuracy'] * 100:.2f}% | {ov['char_accuracy_delta_pp']:+.2f}pp |",
        f"| CER | {ov['before_cer'] * 100:.2f}% | {ov['after_cer'] * 100:.2f}% | — |",
        f"| 需人工修改字符 | {ov['before_edit_distance']} | {ov['after_edit_distance']} | {ov['after_edit_distance'] - ov['before_edit_distance']:+d} |",
        "",
        f"- changes 总数：{ov['changes']}（正确修复 {ov['correct_changes']}，误替换 {ov['false_replacements']}）",
        f"- suspicious 行数：{ov['suspicious']}；平均纠错耗时：{ov['mean_correction_ms']:.1f} ms/份",
        f"- A3（提升 ≥1.5pp 且误替换=0）：{'达标' if ov['a3_met'] else '未达标'}",
        "",
        "## 2. 逐样本明细",
        "",
        "| id | 类别 | 纠错前字准确率 | 纠错后字准确率 | 纠错前编辑 | 纠错后编辑 | changes | 误替换 | 耗时 ms |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for s in report["samples"]:
        if s.get("status") != ocr_engine.STATUS_OK:
            lines.append(f"| {s['id']} | {s.get('split', '')} | 失败 | — | — | — | — | — | — |")
            continue
        lines.append(
            f"| {s['id']} | {s.get('split', '')} | {s['before_char_accuracy'] * 100:.2f}% | "
            f"{s['after_char_accuracy'] * 100:.2f}% | {s['before_edit_distance']} | "
            f"{s['after_edit_distance']} | {s['changes']} | {s['false_replacements']} | "
            f"{s['correction_ms']:.1f} |")
    lines += ["", "## 3. 建议明细", ""]
    any_change = False
    for s in report["samples"]:
        for ch in s.get("change_list", []):
            any_change = True
            lines.append(
                f"- {s['id']} L{ch['line']} [{ch['start']}:{ch['end']}] "
                f"「{ch['raw']}」→「{ch['suggest']}」 {ch['rule']}（{ch['basis']}，"
                f"置信度 {ch['confidence']}）")
    if not any_change:
        lines.append("- 本批样本未产生纠错建议（合成 v2 的错误为涂改插入，非词表替换类）。")
    lines += [
        "",
        "## 4. 结论与边界",
        "",
        "- 纠错工具已按 OCR-001 §5.2 实现为只建议不替换，词表与形近字表可审计；",
        "- 合成 v2 基线 CER 仅 0.49%，理论最大提升不足 1.5pp，A3 需真实多书写者样本验证；",
        "- 本报告不改变生产 OCR/评分链路，不自动应用任何建议。",
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="申论 OCR 词表纠错（只建议不替换）")
    parser.add_argument("--text", default="", help="直接输入识别文本")
    parser.add_argument("--input", default="", help="输入文本文件路径")
    parser.add_argument("--out-csv", default="", help="输出建议 CSV 路径")
    parser.add_argument("--glossary", default="", help="自定义词表路径")
    parser.add_argument("--confusables", default="", help="自定义形近字表路径")
    parser.add_argument("--eval-dir", default="", help="批量评测目录（含 images/ 与 labels/）")
    parser.add_argument("--engine", default="rapid", help="批量评测 OCR 引擎（rapid/paddle/deepseek）")
    parser.add_argument("--limit", type=int, default=0, help="批量模式仅跑前 N 份（0=全部）")
    parser.add_argument("--report-json", default="", help="批量报告 JSON 路径")
    parser.add_argument("--report-md", default="", help="批量报告 Markdown 路径")
    args = parser.parse_args(argv)
    glossary = corrector.load_glossary(args.glossary or None)
    confusables = corrector.load_confusables(args.confusables or None)
    if args.eval_dir:
        return _eval_mode(args, glossary, confusables)
    if not args.text and not args.input:
        parser.error("需要 --text、--input 或 --eval-dir")
    return _single_mode(args, glossary, confusables)


if __name__ == "__main__":
    raise SystemExit(main())

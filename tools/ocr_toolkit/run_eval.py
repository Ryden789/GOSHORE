"""OCR 评测 CLI：读取 images/<split>/<id>.jpg + labels/<id>.txt，输出 JSON/MD 报告。

用法：
    python tools/ocr_toolkit/run_eval.py --engines rapid
    python tools/ocr_toolkit/run_eval.py --engines rapid,paddle \
        --out-json logs/eval_20261227_ocr.json --out-md logs/eval_20261227_ocr.md
    python tools/ocr_toolkit/run_eval.py --engines rapid --repeat-check 2
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.ocr_toolkit import engine as ocr_engine  # noqa: E402
from tools.ocr_toolkit.evaluate import aggregate, clean_text, evaluate_pair, merge_confusions  # noqa: E402

METRIC_NOTE = (
    "CER=字符级Levenshtein距离÷金标字数（去空白，标点计入）；字准确率=1−CER；"
    "行准确率=行级SequenceMatcher完全相同行数÷金标行数；"
    "需人工修改字符数=最小编辑距离（替换/插入/删除各计1）；"
    "端到端耗时=读图+引擎识别（不含初始化，初始化耗时单列）"
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def discover_samples(data_dir: Path, ids: list[str] | None = None,
                     categories: list[str] | None = None) -> tuple[list[dict], dict]:
    """返回 (样本清单, 样本范围元数据)。优先用 manifest，缺失时按目录扫描。"""
    manifest_path = data_dir / "manifest.json"
    manifest: dict = {}
    items: list[dict] = []
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        for s in manifest.get("samples", []):
            items.append(dict(s))
    if not items:
        images_root = data_dir / "images"
        for img in sorted(images_root.glob("*/*.*")) if images_root.is_dir() else []:
            if img.suffix.lower() not in (".jpg", ".jpeg", ".png", ".webp"):
                continue
            items.append({
                "id": img.stem,
                "split": img.parent.name,
                "image": img.relative_to(data_dir).as_posix(),
                "label": f"labels/{img.stem}.txt",
            })

    selected: list[dict] = []
    for s in items:
        if ids and s["id"] not in ids:
            continue
        if categories and s.get("split") not in categories:
            continue
        img_path = data_dir / s["image"]
        label_path = data_dir / s.get("label", f"labels/{s['id']}.txt")
        if not img_path.is_file() or not label_path.is_file():
            continue
        row = dict(s)
        row["image_path"] = img_path
        row["label_path"] = label_path
        row["gold_text"] = label_path.read_text(encoding="utf-8")
        selected.append(row)

    chars = [len(clean_text(r["gold_text"])) for r in selected]
    scope = {
        "kind": manifest.get("kind", "unknown"),
        "seed": manifest.get("seed"),
        "total": len(selected),
        "per_split": {sp: sum(1 for r in selected if r.get("split") == sp) for sp in sorted({r["split"] for r in selected})},
        "chars_min": min(chars) if chars else 0,
        "chars_max": max(chars) if chars else 0,
        "note": manifest.get("note", "未找到 manifest.json，按目录扫描"),
    }
    return selected, scope


def _first_mismatch(gold_text: str, pred_text: str) -> dict | None:
    gl = [x.strip() for x in gold_text.splitlines() if x.strip()]
    pl = [x.strip() for x in pred_text.splitlines() if x.strip()]
    for i in range(max(len(gl), len(pl))):
        g = gl[i] if i < len(gl) else ""
        p = pl[i] if i < len(pl) else ""
        if g != p:
            return {"line_no": i + 1, "gold": g[:80], "pred": p[:80]}
    return None


def run_engine(engine: str, samples: list[dict], top_confusions: int = 20,
               worst: int = 5, recognize_fn=None) -> dict:
    recognize_fn = recognize_fn or ocr_engine.recognize
    rows: list[dict] = []
    for s in samples:
        res = recognize_fn(str(s["image_path"]), engine)
        if res.status == ocr_engine.STATUS_OK:
            metrics = evaluate_pair(s["gold_text"], res.text)
            row = {
                "id": s["id"],
                "split": s.get("split", ""),
                "image": s["image"],
                "image_sha256": _sha256(s["image_path"]),
                "status": res.status,
                "error": "",
                "elapsed_ms": res.elapsed_ms,
                "pred_lines": len(res.lines),
                "gold_excerpt": clean_text(s["gold_text"])[:120],
                "pred_excerpt": clean_text(res.text)[:120],
                "first_mismatch": _first_mismatch(s["gold_text"], res.text),
                **metrics,
            }
        else:
            row = {
                "id": s["id"],
                "split": s.get("split", ""),
                "image": s["image"],
                "image_sha256": _sha256(s["image_path"]),
                "status": res.status,
                "error": res.error,
                "elapsed_ms": res.elapsed_ms,
                "pred_lines": len(res.lines),
                "gold_chars": len(clean_text(s["gold_text"])),
                "pred_chars": 0,
                "edit_distance": 0,
                "manual_edit_chars": 0,
                "substitutions": 0,
                "insertions": 0,
                "deletions": 0,
                "cer": 0.0,
                "char_accuracy": 0.0,
                "line_accuracy": 0.0,
                "matched_lines": 0,
                "gold_lines": 0,
                "confusion_pairs": [],
                "gold_excerpt": clean_text(s["gold_text"])[:120],
                "pred_excerpt": "",
                "first_mismatch": None,
            }
        rows.append(row)

    ok_rows = [r for r in rows if r["status"] == ocr_engine.STATUS_OK]
    by_split = {
        split: aggregate([r for r in rows if r["split"] == split])
        for split in sorted({r["split"] for r in rows})
    }
    worst_rows = sorted(
        ok_rows, key=lambda r: (r["char_accuracy"], r["line_accuracy"], r["id"]))[:worst]
    failed_status = next((r["status"] for r in rows if r["status"] != ocr_engine.STATUS_OK), "")
    failed_error = next((r["error"] for r in rows if r["error"]), "")
    status = ocr_engine.STATUS_OK if ok_rows else (failed_status or ocr_engine.STATUS_FAILED)
    return {
        "engine": engine,
        "label": ocr_engine.engine_label(engine),
        "version": ocr_engine.package_version("rapidocr" if engine == "rapid" else "paddleocr"),
        "status": status,
        "error": failed_error,
        "init_ms": ocr_engine.init_elapsed_ms(engine),
        "overall": aggregate(rows),
        "by_split": by_split,
        "confusion_top": merge_confusions(rows, top=top_confusions),
        "worst": worst_rows,
        "samples": rows,
    }


def _fmt_pct(x: float) -> str:
    return f"{x * 100:.2f}%"


def render_markdown(report: dict) -> str:
    scope = report["sample_scope"]
    params = report["params"]
    lines: list[str] = []
    lines.append("# 手写 OCR 评测报告")
    lines.append("")
    lines.append(f"- 生成时间：{report['generated_at']}")
    lines.append(f"- 数据目录：`{report['data_dir']}`")
    lines.append(f"- 样本范围：{scope['kind']}，共 {scope['total']} 份（"
                 + "、".join(f"{k}×{v}" for k, v in scope["per_split"].items())
                 + f"），单份 {scope['chars_min']}–{scope['chars_max']} 字")
    lines.append(f"- 样本说明：{scope['note']}")
    lines.append(f"- 可复跑参数：`{params['command']}`")
    lines.append(f"- 指标口径：{METRIC_NOTE}")
    lines.append("")
    lines.append("## 1. 总览")
    lines.append("")
    lines.append("| 引擎 | 版本 | 状态 | 成功/总数 | 字准确率 | CER | 行准确率 | 需人工修改字符/份 | 平均耗时 ms | P95 ms | 初始化 ms |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|---|")
    for eng in report["engines"].values():
        o = eng["overall"]
        lines.append(
            f"| {eng['label']} | {eng['version']} | {eng['status']} | {o['ok']}/{o['samples']} | "
            f"{_fmt_pct(o['char_accuracy'])} | {_fmt_pct(o['cer'])} | {_fmt_pct(o['line_accuracy'])} | "
            f"{o['mean_manual_edit_chars']:.1f} | {o['mean_elapsed_ms']:.0f} | {o['p95_elapsed_ms']:.0f} | "
            f"{eng['init_ms']:.0f} |")
    lines.append("")
    for eng in report["engines"].values():
        if eng["error"]:
            lines.append(f"- {eng['label']} 失败原因：{eng['error']}")
    lines.append("")
    lines.append("## 2. 分类别指标")
    lines.append("")
    for eng in report["engines"].values():
        lines.append(f"### {eng['label']}")
        lines.append("")
        lines.append("| 类别 | 样本 | 成功 | 字准确率 | CER | 行准确率 | 需人工修改字符/份 | 平均耗时 ms |")
        lines.append("|---|---|---|---|---|---|---|---|")
        for split, o in eng["by_split"].items():
            lines.append(
                f"| {split} | {o['samples']} | {o['ok']} | {_fmt_pct(o['char_accuracy'])} | "
                f"{_fmt_pct(o['cer'])} | {_fmt_pct(o['line_accuracy'])} | "
                f"{o['mean_manual_edit_chars']:.1f} | {o['mean_elapsed_ms']:.0f} |")
        lines.append("")
    lines.append("## 3. 逐样本明细")
    lines.append("")
    for eng in report["engines"].values():
        lines.append(f"### {eng['label']}")
        lines.append("")
        lines.append("| id | 类别 | 字数 | CER | 字准确率 | 行准确率 | 需人工修改 | 耗时 ms | 状态 |")
        lines.append("|---|---|---|---|---|---|---|---|---|")
        for r in eng["samples"]:
            lines.append(
                f"| {r['id']} | {r['split']} | {r['gold_chars']} | {_fmt_pct(r['cer'])} | "
                f"{_fmt_pct(r['char_accuracy'])} | {_fmt_pct(r['line_accuracy'])} | "
                f"{r['manual_edit_chars']} | {r['elapsed_ms']:.0f} | {r['status']} |")
        lines.append("")
    lines.append("## 4. 失败样例（最差 5 份）")
    lines.append("")
    for eng in report["engines"].values():
        lines.append(f"### {eng['label']}")
        lines.append("")
        if not eng["worst"]:
            lines.append("无成功识别的样本。")
            lines.append("")
            continue
        for r in eng["worst"]:
            lines.append(
                f"- **{r['id']}（{r['split']}）**：CER {_fmt_pct(r['cer'])}，"
                f"需人工修改 {r['manual_edit_chars']} 字符，行准确率 {_fmt_pct(r['line_accuracy'])}")
            fm = r.get("first_mismatch")
            if fm:
                lines.append(f"  - 首个不同行 L{fm['line_no']}：金标「{fm['gold']}」 / 识别「{fm['pred']}」")
            lines.append(f"  - 金标摘要：{r['gold_excerpt']}")
            lines.append(f"  - 识别摘要：{r['pred_excerpt']}")
        lines.append("")
    lines.append("## 5. 混淆字对 Top20")
    lines.append("")
    for eng in report["engines"].values():
        lines.append(f"### {eng['label']}")
        lines.append("")
        if not eng["confusion_top"]:
            lines.append("无单字替换混淆记录。")
        else:
            lines.append("| 金标字 | 识别字 | 频次 |")
            lines.append("|---|---|---|")
            for a, b, n in eng["confusion_top"]:
                lines.append(f"| {a} | {b} | {n} |")
        lines.append("")
    lines.append("## 6. 说明与局限")
    lines.append("")
    lines.append(f"- {scope['note']}；指标仅代表当前样本集，不外推到真实考场手写。")
    lines.append("- 金标只被评测脚本读取；OCR 引擎与纠错流程不读取 labels/。")
    lines.append("- 端到端耗时不含引擎初始化；初始化耗时见总览表，部署时需单独评估冷启动。")
    lines.append("")
    return "\n".join(lines)


def run_eval(data_dir: str | Path, engines: list[str], top_confusions: int = 20,
             worst: int = 5, ids: list[str] | None = None,
             categories: list[str] | None = None, command: str = "",
             recognize_fn=None) -> dict:
    data_path = Path(data_dir)
    samples, scope = discover_samples(data_path, ids=ids, categories=categories)
    report = {
        "generated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "data_dir": str(data_path),
        "sample_scope": scope,
        "params": {
            "engines": engines,
            "top_confusions": top_confusions,
            "worst": worst,
            "ids": ids or [],
            "categories": categories or [],
            "metric_note": METRIC_NOTE,
            "command": command or " ".join(sys.argv),
        },
        "engines": {},
    }
    for eng in engines:
        report["engines"][eng] = run_engine(
            eng, samples, top_confusions=top_confusions, worst=worst, recognize_fn=recognize_fn)
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="手写 OCR 评测（RapidOCR / PaddleOCR）")
    ap.add_argument("--data-dir", default=str(ROOT / "data" / "ocr_eval"))
    ap.add_argument("--engines", default="rapid", help="逗号分隔：rapid,paddle")
    ap.add_argument("--out-json", default="")
    ap.add_argument("--out-md", default="")
    ap.add_argument("--top-confusions", type=int, default=20)
    ap.add_argument("--worst", type=int, default=5)
    ap.add_argument("--ids", default="", help="逗号分隔样本 id，如 e01,e02")
    ap.add_argument("--categories", default="", help="逗号分隔类别，如 工整,弱光")
    args = ap.parse_args(argv)

    engines = [e.strip() for e in args.engines.split(",") if e.strip()]
    ids = [x.strip() for x in args.ids.split(",") if x.strip()] or None
    categories = [x.strip() for x in args.categories.split(",") if x.strip()] or None
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M")
    out_json = Path(args.out_json) if args.out_json else ROOT / "logs" / f"eval_{stamp}.json"
    out_md = Path(args.out_md) if args.out_md else ROOT / "logs" / f"eval_{stamp}.md"

    command = "python tools/ocr_toolkit/run_eval.py " + " ".join(argv if argv is not None else sys.argv[1:])
    report = run_eval(
        args.data_dir, engines, top_confusions=args.top_confusions, worst=args.worst,
        ids=ids, categories=categories, command=command.strip())
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    out_md.write_text(render_markdown(report), encoding="utf-8")

    for eng in report["engines"].values():
        o = eng["overall"]
        print(f"{eng['label']}: 成功 {o['ok']}/{o['samples']}，字准确率 {_fmt_pct(o['char_accuracy'])}，"
              f"CER {_fmt_pct(o['cer'])}，行准确率 {_fmt_pct(o['line_accuracy'])}，"
              f"平均耗时 {o['mean_elapsed_ms']:.0f} ms")
        if eng["error"]:
            print(f"  失败原因：{eng['error']}")
    print(f"JSON: {out_json}")
    print(f"MD:   {out_md}")
    ok_any = any(e["status"] == ocr_engine.STATUS_OK for e in report["engines"].values())
    return 0 if ok_any else 1


if __name__ == "__main__":
    raise SystemExit(main())

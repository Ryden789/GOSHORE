"""生成固定种子的合成手写评测集（OCR-001 §6 口径的离线基线）。

说明：当前仓库没有 20 份获授权、去标识化的真实多书写者手写照片。
本脚本用 Windows 中文字体 + 答题卡格线 + 固定随机扰动生成 20 份
“合成手写体”样本（工整/快速/涂改/弱光 各 5 份），金标由生成文本直接给出，
不依赖任何 OCR 输出。报告必须标注“合成样本”，不得外推为真实手写准确率。

用法：
    python tools/ocr_toolkit/make_synth_eval.py --out-dir data/ocr_eval
    python tools/ocr_toolkit/make_synth_eval.py --out-dir data/ocr_eval --per-split 5 --seed 20261227
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_OUT = ROOT / "data" / "ocr_eval"
DEFAULT_SEED = 20261227
SPLITS = ("工整", "快速", "涂改", "弱光")

# 固定正文（约 550 字，6 段）；每份样本只改变段落顺序与书写扰动，金标逐行由排版结果确定。
PARAGRAPHS = [
    "推动高质量发展，必须把发展质量摆在更加突出的位置。要坚持创新驱动，加快形成新质生产力，"
    "推动传统产业转型升级，培育壮大新兴产业，以科技创新引领产业创新，不断提升发展的含金量和可持续性。",
    "基层治理连着千家万户，要坚持以人民为中心，健全共建共治共享的社会治理制度。完善网格化管理、"
    "精细化服务、信息化支撑，畅通群众诉求表达渠道，把矛盾化解在基层、把问题解决在萌芽状态。",
    "全面推进乡村振兴，要学习运用“千万工程”经验，因地制宜发展特色产业，壮大县域富民产业。"
    "加强农村基础设施和公共服务建设，改善人居环境，促进农民持续增收，让农村既充满活力又安定有序。",
    "保障和改善民生没有终点，只有连续不断的新起点。要聚焦就业、教育、医疗、养老、住房等重点领域，"
    "尽力而为、量力而行，兜住兜准兜牢民生底线，让现代化建设成果更多更公平惠及全体人民。",
    "生态文明建设是关系中华民族永续发展的根本大计。要牢固树立和践行绿水青山就是金山银山的理念，"
    "统筹产业结构调整、污染治理、生态保护、应对气候变化，协同推进降碳、减污、扩绿、增长，建设人与自然和谐共生的美丽家园。",
    "文化自信是一个国家、一个民族发展中最基本、最深沉、最持久的力量。要推动中华优秀传统文化创造性转化、"
    "创新性发展，继承革命文化，发展社会主义先进文化，不断铸就社会主义文化新辉煌，增强实现中华民族伟大复兴的精神力量。",
]

# 字体优先取 Windows 自带字体；不同字体模拟不同书写者，不随仓库分发字体文件
FONT_CANDIDATES = {
    "工整": ["simkai.ttf", "simfang.ttf", "simsun.ttc"],
    "快速": ["STXINGKA.TTF", "SIMLI.TTF", "STKAITI.TTF"],
    "涂改": ["simkai.ttf", "STKAITI.TTF", "simfang.ttf"],
    "弱光": ["simkai.ttf", "simsun.ttc", "simfang.ttf"],
}
FONT_DIR = Path("C:/Windows/Fonts")

CANVAS_W, CANVAS_H = 1240, 1754
MARGIN_X, MARGIN_TOP = 72, 150
LINE_H = 56
FONT_SIZE = 31
TEXT_MAX_W = CANVAS_W - MARGIN_X * 2
# 涂改类：划掉的错字（不计入金标）候选；模拟“写错→划掉→重写正确字”
WRONG_CHARS = "错误草旧改误"


def _pick_font(split: str, index: int) -> tuple[Path, str]:
    names = FONT_CANDIDATES[split]
    for offset in range(len(names)):
        name = names[(index + offset) % len(names)]
        p = FONT_DIR / name
        if p.is_file():
            return p, name
    fallback = FONT_DIR / "simsun.ttc"
    return fallback, "simsun.ttc"


def _wrap(font: ImageFont.FreeTypeFont, text: str) -> list[str]:
    lines: list[str] = []
    cur = ""
    for ch in text:
        if not cur:
            cur = ch
            continue
        if font.getlength(cur + ch) <= TEXT_MAX_W:
            cur += ch
        else:
            lines.append(cur)
            cur = ch
    if cur:
        lines.append(cur)
    return lines


def _layout_lines(font: ImageFont.FreeTypeFont, paragraphs: list[str]) -> list[str]:
    lines: list[str] = []
    for para in paragraphs:
        lines.extend(_wrap(font, para))
    return lines


def _make_correction_tokens(paragraphs: list[str], rng: random.Random) -> list[tuple[str, bool]]:
    """生成带划掉错字的字符流：每个自然段挑 2 个汉字位置，先写错字（struck=True）再写正确字。"""
    tokens: list[tuple[str, bool]] = []
    for para in paragraphs:
        chars = list(para)
        cand = [i for i, c in enumerate(chars)
                if "\u4e00" <= c <= "\u9fff" and 0 < i < len(chars) - 1]
        picks = set(rng.sample(cand, min(2, len(cand)))) if cand else set()
        for i, ch in enumerate(chars):
            if i in picks:
                tokens.append((rng.choice(WRONG_CHARS), True))
            tokens.append((ch, False))
    return tokens


def _wrap_tokens(font: ImageFont.FreeTypeFont, tokens: list[tuple[str, bool]]) -> list[list[tuple[str, bool]]]:
    lines: list[list[tuple[str, bool]]] = []
    cur: list[tuple[str, bool]] = []
    cur_w = 0.0
    for ch, struck in tokens:
        w = font.getlength(ch)
        if cur and cur_w + w > TEXT_MAX_W:
            lines.append(cur)
            cur = []
            cur_w = 0.0
        cur.append((ch, struck))
        cur_w += w
    if cur:
        lines.append(cur)
    return lines


def _draw_grid(draw: ImageDraw.ImageDraw) -> None:
    grid_color = (198, 214, 231)
    # 横向书写线与纵向字格，模拟申论答题卡；颜色较浅，避免压过正文
    for y in range(MARGIN_TOP - 18, CANVAS_H - 100, LINE_H):
        draw.line([(MARGIN_X - 20, y), (CANVAS_W - MARGIN_X + 20, y)], fill=grid_color, width=2)
    for x in range(MARGIN_X - 20, CANVAS_W - MARGIN_X + 21, 42):
        draw.line([(x, MARGIN_TOP - 18), (x, CANVAS_H - 100)], fill=grid_color, width=1)


def _add_weak_light(img: Image.Image, rng: random.Random) -> Image.Image:
    import numpy as np

    arr = np.asarray(img.convert("RGB")).astype(np.float32)
    h, w, _ = arr.shape
    # 斜向阴影 + 整体压暗，模拟室内弱光/侧光
    yy, xx = np.mgrid[0:h, 0:w]
    shadow = 0.58 + 0.18 * (xx / max(1, w - 1)) + 0.08 * (yy / max(1, h - 1))
    arr *= shadow[..., None]
    np_rng = np.random.default_rng(rng.randrange(1 << 30))
    arr += np_rng.normal(0, 9.0, arr.shape)
    arr = np.clip(arr, 0, 255).astype(np.uint8)
    out = Image.fromarray(arr, mode="RGB")
    return out.filter(ImageFilter.GaussianBlur(radius=0.55))


def _render_one(split: str, idx: int, text_order: list[str], rng: random.Random, out_img: Path, font_path: Path):
    font = ImageFont.truetype(str(font_path), FONT_SIZE)
    bg = (250, 249, 243)
    img = Image.new("RGB", (CANVAS_W, CANVAS_H), bg)
    draw = ImageDraw.Draw(img)
    _draw_grid(draw)

    ink = (26, 30, 38)
    jitter = {"工整": 0.4, "快速": 2.6, "涂改": 1.4, "弱光": 1.8}[split]
    strike_count = 0
    if split == "涂改":
        # 涂改口径：错字被划掉且不计入金标，正确字紧接其后；金标只保留最终正文
        token_lines = _wrap_tokens(font, _make_correction_tokens(text_order, rng))
        gold_lines = ["".join(ch for ch, struck in line if not struck) for line in token_lines]
        for i, line in enumerate(token_lines):
            y = MARGIN_TOP + i * LINE_H + rng.uniform(-jitter, jitter)
            x = MARGIN_X + rng.uniform(-jitter * 0.5, jitter * 0.5)
            for ch, struck in line:
                draw.text((x, y), ch, font=font, fill=ink)
                w = font.getlength(ch)
                if struck:
                    strike_count += 1
                    yy = y + FONT_SIZE * 0.55
                    draw.line([(x + 2, yy), (x + w - 2, yy)], fill=ink, width=3)
                    draw.line([(x + 3, yy - 4), (x + w - 3, yy + 4)], fill=ink, width=2)
                x += w
    else:
        lines = _layout_lines(font, text_order)
        gold_lines = list(lines)
        for i, line in enumerate(lines):
            y = MARGIN_TOP + i * LINE_H + rng.uniform(-jitter, jitter)
            x = MARGIN_X + rng.uniform(-jitter * 0.5, jitter * 0.5)
            draw.text((x, y), line, font=font, fill=ink)

    angle = {"工整": rng.uniform(-0.35, 0.35), "快速": rng.uniform(1.4, 3.2),
             "涂改": rng.uniform(0.6, 1.8), "弱光": rng.uniform(0.8, 2.2)}[split]
    if abs(angle) > 0.05:
        img = img.rotate(angle, resample=Image.Resampling.BICUBIC, expand=False, fillcolor=bg)

    if split == "快速":
        img = img.filter(ImageFilter.GaussianBlur(radius=0.45))
    elif split == "弱光":
        img = _add_weak_light(img, rng)

    out_img.parent.mkdir(parents=True, exist_ok=True)
    quality = 90 if split != "弱光" else 82
    img.save(out_img, format="JPEG", quality=quality, optimize=True)
    return gold_lines, strike_count, angle


def generate_dataset(out_dir: str | Path = DEFAULT_OUT, per_split: int = 5, seed: int = DEFAULT_SEED) -> dict:
    """生成数据集并写 manifest.json；返回 manifest。"""
    out = Path(out_dir)
    labels_dir = out / "labels"
    labels_dir.mkdir(parents=True, exist_ok=True)

    manifest: dict = {
        "generator": "tools/ocr_toolkit/make_synth_eval.py",
        "generator_version": "v2",
        "kind": "synthetic_handwriting",
        "seed": seed,
        "per_split": per_split,
        "splits": list(SPLITS),
        "note": "合成手写体样本，用于可复现基线；涂改类划掉的错字不计入金标；不等同于真实多书写者手写样本",
        "samples": [],
    }
    sample_no = 0
    for split in SPLITS:
        for k in range(per_split):
            sample_no += 1
            sample_id = f"e{sample_no:02d}"
            # 每份样本固定不同段落起点，避免 20 份文本完全相同
            shift = sample_no % len(PARAGRAPHS)
            paragraphs = PARAGRAPHS[shift:] + PARAGRAPHS[:shift]
            font_path, font_name = _pick_font(split, sample_no)
            rng = random.Random(seed * 1000 + sample_no)
            img_rel = Path("images") / split / f"{sample_id}.jpg"
            out_img = out / img_rel
            lines, strike_count, angle = _render_one(
                split, sample_no, paragraphs, rng, out_img, font_path)
            gold = "\n".join(lines)  # 涂改类已剔除被划掉的错字，只保留最终正文
            label_path = labels_dir / f"{sample_id}.txt"
            label_path.write_text(gold, encoding="utf-8")
            img_bytes = out_img.read_bytes()
            manifest["samples"].append({
                "id": sample_id,
                "split": split,
                "image": img_rel.as_posix(),
                "label": f"labels/{sample_id}.txt",
                "chars": len("".join(gold.split())),
                "lines": len(lines),
                "font": font_name,
                "rotation_deg": round(angle, 2),
                "strike_marks": strike_count,
                "image_sha256": hashlib.sha256(img_bytes).hexdigest(),
                "label_sha256": hashlib.sha256(gold.encode("utf-8")).hexdigest(),
            })

    (out / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="生成合成手写 OCR 评测集")
    ap.add_argument("--out-dir", default=str(DEFAULT_OUT))
    ap.add_argument("--per-split", type=int, default=5)
    ap.add_argument("--seed", type=int, default=DEFAULT_SEED)
    args = ap.parse_args(argv)
    manifest = generate_dataset(args.out_dir, args.per_split, args.seed)
    total = len(manifest["samples"])
    chars = [s["chars"] for s in manifest["samples"]]
    print(f"生成 {total} 份样本 → {args.out_dir}")
    print(f"类别：{', '.join(f'{s}×{args.per_split}' for s in SPLITS)}；字数 {min(chars)}–{max(chars)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

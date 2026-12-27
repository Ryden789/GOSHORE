"""P0 探针：确认 PaddleOCR 3.7.x 的实际调用入口与返回结构。

用法：
    python tools/ocr_toolkit/probe_paddle.py --image data/ocr_eval/images/工整/e01.jpg
输出：版本、初始化耗时、前 5 行文本/置信度/坐标键；失败时打印完整异常摘要。
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.ocr_toolkit import engine as ocr_engine  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="PaddleOCR 3.7 调用探针")
    ap.add_argument("--image", default=str(ROOT / "data" / "ocr_eval" / "images" / "工整" / "e01.jpg"))
    args = ap.parse_args()
    img = Path(args.image)
    print(f"python={sys.version.split()[0]}")
    for pkg in ("paddleocr", "paddlepaddle", "rapidocr", "onnxruntime", "pillow"):
        print(f"{pkg}={ocr_engine.package_version(pkg)}")
    print(f"image={img} exists={img.is_file()}")
    t0 = time.perf_counter()
    inst, status, err = ocr_engine.init_engine("paddle")
    print(f"init_status={status} init_ms={(time.perf_counter() - t0) * 1000:.0f}")
    if inst is None:
        print(f"error={err}")
        return 2
    res = ocr_engine.recognize(str(img), "paddle")
    print(f"run_status={res.status} elapsed_ms={res.elapsed_ms} lines={len(res.lines)}")
    if res.error:
        print(f"error={res.error}")
        return 1
    for i, (line, score) in enumerate(zip(res.lines[:5], res.scores[:5])):
        print(f"line[{i}] score={score:.4f} text={line[:80]}")
    print(f"first5_scores={res.scores[:5]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

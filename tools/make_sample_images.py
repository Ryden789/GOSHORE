"""从示例题库引用的图片生成 assets/sample_img.zip（公开示例构建的显式输入）。

用法：
  python tools/make_sample_images.py --vault "D:/人文/kaogongzhentizhengliu"
  python tools/make_sample_images.py --vault ... --out assets/sample_img.zip

只打包 assets/content-sample.db 中实际被题目引用的图片；任何一张缺失都会失败。
产物与 assets/content-sample.db 同源，仅用于示例演示构建。
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import sqlite3
import sys
import urllib.parse
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IMG_PAT = re.compile(r'/img\?path=([^"\'&\\ ]+)')


def img_refs(db_path: Path) -> set[str]:
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT data FROM documents WHERE data LIKE '%/img?path=%'").fetchall()
    finally:
        conn.close()
    paths: set[str] = set()
    for (data,) in rows:
        for m in IMG_PAT.findall(data):
            paths.add(urllib.parse.unquote(m))
    return paths


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="生成示例库配图归档")
    ap.add_argument("--db", default=str(ROOT / "assets" / "content-sample.db"))
    ap.add_argument("--vault", required=True, help="本地题库图片根目录")
    ap.add_argument("--out", default=str(ROOT / "assets" / "sample_img.zip"))
    args = ap.parse_args(argv)

    db = Path(args.db)
    vault = Path(args.vault)
    out = Path(args.out)
    if not db.is_file():
        print(f"[x] 示例库不存在：{db}")
        return 1
    refs = sorted(img_refs(db))
    missing = [p for p in refs if not (vault / p.replace("/", os.sep)).is_file()]
    if missing:
        print(f"[x] 缺少 {len(missing)} 张配图：")
        for p in missing[:10]:
            print("   -", p)
        return 1

    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(out.suffix + ".tmp")
    manifest = {
        "format": 1,
        "db": db.name,
        "db_sha256": _sha256(db),
        "images": len(refs),
        "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "note": "仅包含 assets/content-sample.db 实际引用的配图，供 --sample 构建使用",
    }
    with zipfile.ZipFile(tmp, "w") as zf:
        zf.writestr("manifest.json",
                    json.dumps(manifest, ensure_ascii=False, indent=2),
                    compress_type=zipfile.ZIP_DEFLATED)
        for p in refs:
            fp = vault / p.replace("/", os.sep)
            zf.write(fp, p, compress_type=zipfile.ZIP_STORED)
    os.replace(tmp, out)
    print(f"[OK] {out}：{len(refs)} 张图，{out.stat().st_size / 1024 / 1024:.1f} MB，"
          f"sha256={_sha256(out)[:16]}…")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

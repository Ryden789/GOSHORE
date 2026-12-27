"""P1 示例题库质量：严格体检、配图可读、桌面示例图回退与导入字段保真。"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import zipfile
from pathlib import Path
from urllib.parse import unquote

import pytest
from fastapi import HTTPException

from app import db, importer, main, parser

ROOT = Path(__file__).resolve().parent.parent
SAMPLE_DB = ROOT / "assets" / "content-sample.db"
SAMPLE_IMG = ROOT / "assets" / "sample_img.zip"
IMG_MAGIC = (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF8", b"RIFF")


def _sample_image_refs() -> set[str]:
    import re

    conn = sqlite3.connect(SAMPLE_DB)
    conn.row_factory = sqlite3.Row
    out: set[str] = set()
    pat = re.compile(r'/img\?path=([^"\'&\\ ]+)')
    for r in conn.execute("SELECT data FROM documents WHERE data LIKE '%/img?path=%'"):
        for raw in pat.findall(r["data"] or ""):
            out.add(unquote(raw))
    conn.close()
    return out


def test_sample_db_passes_strict_check_and_has_no_placeholders():
    r = subprocess.run(
        [sys.executable, "tools/check_content.py", "--db",
         str(SAMPLE_DB), "--strict"],
        cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8",
        errors="replace")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "严重问题 0 道" in r.stdout
    assert "选项重复" not in r.stdout
    conn = sqlite3.connect(SAMPLE_DB)
    n_placeholder = conn.execute(
        "SELECT COUNT(*) FROM documents WHERE data LIKE '%［图］%'").fetchone()[0]
    n_real = conn.execute(
        "SELECT COUNT(*) FROM documents WHERE kind='真题'").fetchone()[0]
    conn.close()
    assert n_placeholder == 0
    assert n_real == 240


def test_sample_images_all_present_and_readable():
    refs = _sample_image_refs()
    assert len(refs) == 543
    with zipfile.ZipFile(SAMPLE_IMG) as zf:
        names = set(zf.namelist())
        for rel in sorted(refs):
            assert rel in names, f"引用配图缺失：{rel}"
            data = zf.read(rel)
            assert len(data) > 64, f"配图为空：{rel}"
            assert data.startswith(IMG_MAGIC), f"配图无法识别：{rel}"


def test_desktop_img_falls_back_to_bundled_sample_zip(monkeypatch):
    refs = _sample_image_refs()
    assert refs
    rel = next(r for r in sorted(refs) if r.endswith(".png"))
    monkeypatch.setattr(main, "load_settings", lambda: {"vault_path": ""})
    monkeypatch.setattr(db, "SAMPLE_IMG_ZIP_PATH", SAMPLE_IMG)
    resp = main.api_img(rel)
    assert getattr(resp, "status_code", 200) == 200
    assert resp.body.startswith(b"\x89PNG\r\n\x1a\n")
    assert resp.media_type.startswith("image/")
    with pytest.raises(HTTPException) as e1:
        main.api_img("../secret.png")
    assert e1.value.status_code == 403
    with pytest.raises(HTTPException) as e2:
        main.api_img("notes.md")
    assert e2.value.status_code == 403


def test_importer_markdown_keeps_material_no_and_image_path():
    item = importer.normalize_item({
        "no": 7,
        "stem": "请看图 <img src=\"90-图片/ok.png\">，回答问题",
        "material": "这是给定材料。",
        "options": ["A. 甲", "B. 乙"],
        "answer": "A",
        "analysis": "解析内容足够长，用于测试。",
        "module": "资料分析",
        "exam": "2024年国考行测",
    })[0]
    md = importer.to_markdown(item, "fp-test", {})
    assert "题号: 7" in md
    assert "## 给定材料" in md
    p = parser.parse("99-自导入/资料分析/fp-test.md", md)
    assert str(p.data["no"]) == "7"
    assert p.data["material"] == "这是给定材料。"
    assert "/img?path=90-%E5%9B%BE%E7%89%87/ok.png" in p.data["stem"]
    assert "%2Fimg%3Fpath" not in p.data["stem"]

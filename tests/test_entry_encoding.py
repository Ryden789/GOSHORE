"""页面入口编码守卫（docs/03-开发/2026-12-27-页面入口编码修复.md）。

三个入口文件（桌面 HTML / 移动 HTML / Service Worker）若带 UTF-8 BOM，
浏览器会把 BOM 当成文档开头的文本节点，doctype 失效并退回 BackCompat。
BOM 可能随编辑器保存反复出现，这里做字节级守卫。

运行：python -m pytest tests/test_entry_encoding.py -q
"""
from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
UTF8_BOM = b"\xef\xbb\xbf"
ENTRIES = [
    (ROOT / "static" / "index.html", "<!DOCTYPE html>", "desktop-index"),
    (ROOT / "static" / "m" / "index.html", "<!DOCTYPE html>", "mobile-index"),
    (ROOT / "static" / "sw.js", "/*", "service-worker"),
]


@pytest.mark.parametrize("path,prefix", [(p, pre) for p, pre, _ in ENTRIES],
                         ids=[i for _, _, i in ENTRIES])
def test_entry_has_no_utf8_bom(path: Path, prefix: str):
    raw = path.read_bytes()
    assert not raw.startswith(UTF8_BOM), f"{path.relative_to(ROOT)} 开头存在 UTF-8 BOM，会导致浏览器退回 BackCompat"
    text = raw.decode("utf-8")
    assert text.startswith(prefix), f"{path.relative_to(ROOT)} 应以 {prefix!r} 开头，实际 {text[:20]!r}"


def test_desktop_and_mobile_html_doctype_first():
    for path in (ROOT / "static" / "index.html", ROOT / "static" / "m" / "index.html"):
        text = path.read_text(encoding="utf-8")
        assert text.lstrip().lower().startswith("<!doctype html>"), f"{path.name} 首行不是 doctype"

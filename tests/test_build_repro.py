"""可复现构建守卫（docs/03-开发/2026-12-27-可复现构建与覆盖升级.md）。

锁定：
  1. Android Gradle 配置不含开发机绝对路径，输入可从仓库内解析；
  2. Gradle Wrapper 与仓库内 wheels 已入库；
  3. 示例配图归档覆盖 assets/content-sample.db 的全部图片引用；
  4. 示例资产构建缺图/缺产物会失败，且不再覆盖完整预置库；
  5. CI 构建不再静默跳过，发布工作流检出目标 tag 并记录元数据。
"""
from __future__ import annotations

import re
import sqlite3
import urllib.parse
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_gradle_has_no_dev_machine_absolute_paths():
    text = (ROOT / "android" / "app" / "build.gradle").read_text(encoding="utf-8")
    for bad in ("C:/Users", "c:/Users", "d:/GOSHORE", "D:/GOSHORE", ".trae/wheels"):
        assert bad not in text, f"build.gradle 仍绑定开发机路径：{bad}"
    assert "GOSHORE_ASSETS" in text
    assert "GOSHORE_BUILD_PYTHON" in text
    assert "GOSHORE_WHEELS_DIR" in text
    assert 'abiFilters "arm64-v8a"' in text
    assert "android/wheels" in text


def test_gradle_wrapper_is_committed():
    android = ROOT / "android"
    for rel in ("gradlew", "gradlew.bat", "gradle/wrapper/gradle-wrapper.jar",
                "gradle/wrapper/gradle-wrapper.properties"):
        p = android / rel
        assert p.is_file(), f"缺少 Gradle Wrapper 文件：{rel}"
    props = (android / "gradle/wrapper/gradle-wrapper.properties").read_text(encoding="utf-8")
    assert "gradle-8.9-bin.zip" in props, "Wrapper 版本应固定为 8.9"
    assert "distributionUrl=" in props


def test_vendored_wheels_pinned():
    wheels = sorted((ROOT / "android" / "wheels").glob("*.whl"))
    names = [p.name for p in wheels]
    assert any(n.startswith("httpx-0.28.1-") for n in names), names
    assert len(names) >= 7, f"依赖 wheel 不完整：{names}"
    gradle = (ROOT / "android" / "app" / "build.gradle").read_text(encoding="utf-8")
    assert 'install "httpx==0.28.1"' in gradle
    assert "--no-index" in gradle


def _sample_refs() -> set[str]:
    db = ROOT / "assets" / "content-sample.db"
    conn = sqlite3.connect(str(db))
    try:
        rows = conn.execute(
            "SELECT data FROM documents WHERE data LIKE '%/img?path=%'").fetchall()
    finally:
        conn.close()
    pat = re.compile(r'/img\?path=([^"\'&\\ ]+)')
    out: set[str] = set()
    for (data,) in rows:
        for m in pat.findall(data):
            out.add(urllib.parse.unquote(m))
    return out


def test_sample_image_archive_covers_all_refs():
    zip_path = ROOT / "assets" / "sample_img.zip"
    assert zip_path.is_file(), "缺少示例配图显式输入 assets/sample_img.zip"
    refs = _sample_refs()
    assert len(refs) == 543, f"示例库图片引用数变化：{len(refs)}"
    with zipfile.ZipFile(zip_path) as zf:
        names = set(zf.namelist())
        missing = sorted(refs - names)
        assert not missing, f"sample_img.zip 缺少配图：{missing[:5]}"
        assert zf.testzip() is None, "sample_img.zip 已损坏"


def test_sample_asset_builder_is_explicit_and_isolated():
    script = (ROOT / "scripts" / "build_mobile_assets.py").read_text(encoding="utf-8")
    assert '"--sample" in sys.argv' in script
    assert "mobile_assets_sample" in script
    assert "assets/sample_img.zip" in script
    assert "配图引用校验失败" in script
    assert "构建产物缺失" in script
    assert "sample_prep" in script, "示例构建应写独立预置库，不得覆盖完整 goshor.db"
    # 模块导入时不得读取本地 data/settings.json
    assert "\nwith open(SETTINGS" not in script
    assert "def _load_vault()" in script


def test_build_android_script_and_metadata_contract():
    script = (ROOT / "scripts" / "build_android.py").read_text(encoding="utf-8")
    for token in ("gradlew", "GOSHORE_ASSETS", "GOSHORE_BUILD_PYTHON",
                  "GOSHORE_WHEELS_DIR", "build.json", "signer_sha256",
                  "apksigner", "aapt", "未找到预期 APK"):
        assert token in script, f"build_android.py 缺少关键约束：{token}"


def test_ci_build_is_not_silent_and_release_checks_out_tag():
    build_yml = (ROOT / ".github" / "workflows" / "build.yml").read_text(encoding="utf-8")
    assert "scripts/build_android.py --sample --variant debug" in build_yml
    assert "if-no-files-found: error" in build_yml
    assert "未找到 gradlew" not in build_yml
    release_yml = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert "ref: ${{ inputs.tag }}" in release_yml
    assert "release-meta.json" in release_yml
    assert "TARGET_COMMIT" in release_yml


def test_make_sample_images_tool_exists():
    tool = ROOT / "tools" / "make_sample_images.py"
    assert tool.is_file()
    text = tool.read_text(encoding="utf-8")
    assert "sample_img.zip" in text and "--vault" in text

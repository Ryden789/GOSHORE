"""GOSHORE Android 可复现构建入口（干净检出 → 可安装 APK + 构建元数据）。

用法：
  python scripts/build_android.py --sample --variant debug
  python scripts/build_android.py --sample --variant release \
      --keystore path/to.keystore --keystore-password ... --key-alias ...
  python scripts/build_android.py --full            # 完整本地题库（需 data/settings.json）

默认行为：
  - 模式：sample（只带 assets/content-sample.db 与 assets/sample_img.zip）
  - 变体：debug（AGP 用 debug key 自动签名，可安装；release 必须提供签名环境变量/参数）
  - 资产：调用 scripts/build_mobile_assets.py 生成 .tools/mobile_prep/mobile_assets[_sample]
  - Python 源码：把 .tools/mobile_py/app 指向仓库 app/（Windows junction / POSIX symlink）
  - 产物：复制到 dist/ 并写同名 .build.json（提交、版本、证书指纹、APK SHA-256）
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ANDROID_DIR = ROOT / "android"
DIST = ROOT / "dist"
SAMPLE_ASSETS = ROOT / ".tools" / "mobile_prep" / "mobile_assets_sample"
FULL_ASSETS = ROOT / ".tools" / "mobile_prep" / "mobile_assets"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _git(*args: str) -> str:
    try:
        return subprocess.check_output(
            ["git", "-C", str(ROOT), *args], text=True,
            stderr=subprocess.DEVNULL).strip()
    except Exception:
        return ""


def _git_info() -> dict:
    commit = _git("rev-parse", "HEAD")
    return {
        "commit": commit,
        "short": commit[:7] if commit else "",
        "tag": _git("describe", "--tags", "--exact-match", "HEAD"),
        "dirty": bool(_git("status", "--porcelain")),
        "ref": os.environ.get("GITHUB_REF", ""),
    }


def _remove_link(path: Path) -> None:
    if hasattr(os.path, "isjunction") and os.path.isjunction(path):
        os.rmdir(path)
    elif path.is_symlink():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink()


def prepare_mobile_py() -> Path:
    """确保 .tools/mobile_py/app 指向仓库 app/，供 Chaquopy 打包。"""
    link = ROOT / ".tools" / "mobile_py" / "app"
    target = ROOT / "app"
    link.parent.mkdir(parents=True, exist_ok=True)
    ok = False
    if link.exists() or link.is_symlink():
        try:
            ok = link.resolve() == target.resolve() and (link / "db.py").is_file()
        except OSError:
            ok = False
        if not ok:
            _remove_link(link)
    if not ok:
        if os.name == "nt":
            r = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(target)],
                capture_output=True, text=True)
            if r.returncode != 0:
                shutil.copytree(target, link)
        else:
            try:
                os.symlink(target, link, target_is_directory=True)
            except OSError:
                shutil.copytree(target, link)
    if not (link / "db.py").is_file():
        raise RuntimeError(f"移动端 Python 源码准备失败：{link}/db.py 不存在")
    print(f"[i] 移动端 Python 源码：{link} -> {target}")
    return link


def _parse_local_properties() -> str:
    fp = ANDROID_DIR / "local.properties"
    if not fp.is_file():
        return ""
    for line in fp.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.strip().startswith("sdk.dir="):
            raw = line.split("=", 1)[1].strip()
            return raw.replace("\\:", ":").replace("\\\\", "\\")
    return ""


def find_sdk(explicit: str = "") -> Path:
    cands = [
        explicit,
        _parse_local_properties(),
        str(ROOT / ".android-sdk"),
        os.environ.get("ANDROID_SDK_ROOT", ""),
        os.environ.get("ANDROID_HOME", ""),
    ]
    dirs = [Path(c) for c in cands if c and Path(c).is_dir()]
    for d in dirs:
        if (d / "build-tools").is_dir() and (d / "platforms").is_dir():
            return d
    if dirs:
        return dirs[0]
    raise RuntimeError("未找到 Android SDK：设置 ANDROID_HOME / ANDROID_SDK_ROOT 或 --sdk-dir")


def find_build_tool(sdk: Path, name: str) -> Path:
    bt = sdk / "build-tools"
    if not bt.is_dir():
        raise RuntimeError(f"Android SDK 缺少 build-tools：{bt}")
    versions = sorted(bt.iterdir(), key=lambda p: p.name, reverse=True)
    exts = (".bat", ".exe", "") if os.name == "nt" else ("",)
    for v in versions:
        for ext in exts:
            cand = v / (name + ext)
            if cand.is_file():
                return cand
    raise RuntimeError(f"Android SDK 未找到 {name}：{bt}")


def _run(cmd: list[str], env: dict | None = None, cwd: Path | None = None) -> None:
    print("[i] 执行：" + " ".join(cmd))
    r = subprocess.run(cmd, cwd=str(cwd or ROOT), env=env)
    if r.returncode != 0:
        raise RuntimeError(f"命令失败（退出码 {r.returncode}）：{cmd[0]}")


def clean_chaquopy_temp() -> None:
    """Chaquopy/pip 在 android/app 下遗留的临时目录与 sentinel 文件，构建后清理。"""
    app_dir = ANDROID_DIR / "app"
    if not app_dir.is_dir():
        return
    for p in app_dir.glob("pip-*"):
        try:
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            else:
                p.unlink()
        except OSError:
            pass
    for p in app_dir.iterdir():
        if p.is_file() and p.name not in ("build.gradle", "proguard-rules.pro"):
            try:
                if p.stat().st_size < 64 and p.read_bytes().strip() == b"blat":
                    p.unlink()
            except OSError:
                pass


def build_assets(sample: bool, img_dir: str, allow_missing: bool = False) -> Path:
    cmd = [sys.executable, str(ROOT / "scripts" / "build_mobile_assets.py")]
    if sample:
        cmd.append("--sample")
    if img_dir:
        cmd += ["--img-dir", img_dir]
    if allow_missing:
        cmd.append("--allow-missing")
    _run(cmd, cwd=ROOT)
    assets = SAMPLE_ASSETS if sample else FULL_ASSETS
    if not (assets / "payload.zip").is_file():
        raise RuntimeError(f"资产构建未产出 payload.zip：{assets}")
    return assets


def _apksigner_info(apksigner: Path, apk: Path) -> dict:
    r = subprocess.run(
        [str(apksigner), "verify", "--verbose", "--print-certs", str(apk)],
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    out = (r.stdout or "") + "\n" + (r.stderr or "")
    info = {"verified": r.returncode == 0, "signed": False,
            "signer_dn": "", "signer_sha256": "", "schemes": []}
    for line in out.splitlines():
        line = line.strip()
        if "certificate DN:" in line:
            info["signer_dn"] = line.split("certificate DN:", 1)[1].strip()
        elif "certificate SHA-256 digest:" in line:
            info["signer_sha256"] = line.split("certificate SHA-256 digest:", 1)[1].strip().lower()
        elif line.startswith("Verified using "):
            parts = line.split()
            if len(parts) >= 2 and parts[-1].lower() == "true":
                info["schemes"].append(parts[2] if len(parts) > 2 else line)
    info["signed"] = bool(info["signer_sha256"])
    if not info["verified"]:
        info["verify_error"] = out.strip()[-600:]
    return info


def _aapt_badging(aapt: Path, apk: Path) -> dict:
    r = subprocess.run([str(aapt), "dump", "badging", str(apk)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    info = {"package": "", "version_code": "", "version_name": "", "native_code": []}
    for line in (r.stdout or "").splitlines():
        if line.startswith("package:"):
            for token in line.split():
                if token.startswith("name="):
                    info["package"] = token.split("=", 1)[1].strip("'")
                elif token.startswith("versionCode="):
                    info["version_code"] = token.split("=", 1)[1].strip("'")
                elif token.startswith("versionName="):
                    info["version_name"] = token.split("=", 1)[1].strip("'")
        elif line.startswith("native-code:"):
            info["native_code"] = [x.strip("'") for x in line.split(":", 1)[1].split()]
    return info


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="GOSHORE Android 可复现构建")
    ap.add_argument("--sample", action="store_true", help="示例库构建（默认）")
    ap.add_argument("--full", action="store_true", help="完整本地题库构建")
    ap.add_argument("--variant", choices=("debug", "release"), default="debug")
    ap.add_argument("--version-code", type=int, default=8)
    ap.add_argument("--version-name", default="1.7")
    ap.add_argument("--img-dir", default="", help="显式配图输入（目录或 zip）")
    ap.add_argument("--allow-missing", action="store_true",
                    help="允许跳过缺失配图并记录清单（默认缺图即失败）")
    ap.add_argument("--sdk-dir", default="")
    ap.add_argument("--keystore", default="")
    ap.add_argument("--keystore-password", default="")
    ap.add_argument("--key-alias", default="")
    ap.add_argument("--key-password", default="")
    ap.add_argument("--allow-unsigned", action="store_true")
    ap.add_argument("--out-dir", default=str(DIST))
    args = ap.parse_args(argv)

    if args.sample and args.full:
        print("[x] --sample 与 --full 只能选一个")
        return 1
    sample = not args.full

    # release 签名输入（命令行参数优先，其次环境变量）
    ks = args.keystore or os.environ.get("GOSHORE_KEYSTORE", "")
    ks_pw = args.keystore_password or os.environ.get("GOSHORE_KEYSTORE_PASSWORD", "")
    key_alias = args.key_alias or os.environ.get("GOSHORE_KEY_ALIAS", "")
    key_pw = args.key_password or os.environ.get("GOSHORE_KEY_PASSWORD", "") or ks_pw
    if args.variant == "release" and not ks and not args.allow_unsigned:
        print("[x] release 变体需要签名：设置 GOSHORE_KEYSTORE / GOSHORE_KEYSTORE_PASSWORD / "
              "GOSHORE_KEY_ALIAS（或对应命令行参数）；仅构建可安装测试包请用 --variant debug，"
              "或显式 --allow-unsigned")
        return 1
    if ks and not (ks_pw and key_alias):
        print("[x] 提供了 keystore 但缺少口令或别名（GOSHORE_KEYSTORE_PASSWORD / GOSHORE_KEY_ALIAS）")
        return 1

    git = _git_info()
    if git["dirty"]:
        print("[!] 工作树存在未提交改动，build.json 会记录 dirty=true")

    try:
        prepare_mobile_py()
        assets = build_assets(sample, args.img_dir, args.allow_missing)
        sdk = find_sdk(args.sdk_dir)
        apksigner = find_build_tool(sdk, "apksigner")
        aapt = find_build_tool(sdk, "aapt")

        env = os.environ.copy()
        env["ANDROID_HOME"] = str(sdk)
        env["ANDROID_SDK_ROOT"] = str(sdk)
        env["GOSHORE_BUILD_PYTHON"] = sys.executable
        env["GOSHORE_WHEELS_DIR"] = str(ROOT / "android" / "wheels")
        if ks:
            env["GOSHORE_KEYSTORE"] = str(Path(ks).resolve())
            env["GOSHORE_KEYSTORE_PASSWORD"] = ks_pw
            env["GOSHORE_KEY_ALIAS"] = key_alias
            env["GOSHORE_KEY_PASSWORD"] = key_pw

        gradlew = ANDROID_DIR / ("gradlew.bat" if os.name == "nt" else "gradlew")
        if not gradlew.is_file():
            raise RuntimeError(f"缺少 Gradle Wrapper：{gradlew}（确认已提交 android/gradlew*）")
        if os.name != "nt":
            gradlew.chmod(gradlew.stat().st_mode | 0o111)

        cap = "Debug" if args.variant == "debug" else "Release"
        cmd = [
            str(gradlew), "-p", str(ANDROID_DIR), f":app:assemble{cap}",
            "--no-daemon", "--console=plain",
            f"-PGOSHORE_ASSETS={assets}",
            f"-PGOSHORE_BUILD_PYTHON={sys.executable}",
            f"-PGOSHORE_WHEELS_DIR={ROOT / 'android' / 'wheels'}",
            f"-PGOSHORE_VERSION_CODE={args.version_code}",
            f"-PGOSHORE_VERSION_NAME={args.version_name}",
        ]
        _run(cmd, env=env, cwd=ANDROID_DIR)

        out_dir = ANDROID_DIR / "app" / "build" / "outputs" / "apk" / args.variant
        if args.variant == "debug":
            apk_src = out_dir / "app-debug.apk"
        elif ks:
            apk_src = out_dir / "app-release.apk"
        else:
            apk_src = out_dir / "app-release-unsigned.apk"
        if not apk_src.is_file():
            raise RuntimeError(f"构建结束但未找到预期 APK：{apk_src}")

        sign = _apksigner_info(apksigner, apk_src)
        if args.variant == "debug" and not sign["verified"]:
            raise RuntimeError(f"debug APK 签名校验失败：{sign.get('verify_error', '')}")
        if args.variant == "release" and ks and not sign["verified"]:
            raise RuntimeError(f"release APK 签名校验失败：{sign.get('verify_error', '')}")
        badging = _aapt_badging(aapt, apk_src)

        dist_dir = Path(args.out_dir)
        dist_dir.mkdir(parents=True, exist_ok=True)
        mode = "sample" if sample else "full"
        name = (f"goshor-{mode}-v{args.version_name}-vc{args.version_code}"
                f"-{git['short'] or 'nogit'}-{args.variant}.apk")
        apk_dst = dist_dir / name
        shutil.copy2(apk_src, apk_dst)

        inputs = {}
        if sample:
            sample_db = ROOT / "assets" / "content-sample.db"
            sample_img = ROOT / "assets" / "sample_img.zip"
            if sample_db.is_file():
                inputs["sample_db_sha256"] = _sha256(sample_db)
            if sample_img.is_file():
                inputs["sample_img_sha256"] = _sha256(sample_img)
        missing_images: list[str] = []
        manifest = assets / "missing_images.json"
        if manifest.is_file():
            try:
                missing_images = json.loads(
                    manifest.read_text(encoding="utf-8")).get("images", [])
            except (OSError, ValueError):
                missing_images = []
        meta = {
            "schema": 1,
            "built_at": datetime.datetime.now().isoformat(timespec="seconds"),
            "git": git,
            "mode": mode,
            "variant": args.variant,
            "package": badging["package"],
            "version_code": int(badging["version_code"] or args.version_code),
            "version_name": badging["version_name"] or args.version_name,
            "native_code": badging["native_code"],
            "assets_dir": str(assets.relative_to(ROOT)).replace("\\", "/"),
            "inputs": inputs,
            "apk": {
                "file": name,
                "size": apk_dst.stat().st_size,
                "sha256": _sha256(apk_dst),
                "signed": sign["signed"],
                "verified": sign["verified"],
                "signer_dn": sign["signer_dn"],
                "signer_sha256": sign["signer_sha256"],
                "schemes": sign["schemes"],
            },
        }
        if missing_images:
            meta["missing_images"] = missing_images
        meta_path = dist_dir / (name[:-4] + ".build.json")
        meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n",
                             encoding="utf-8")
        print(f"[OK] APK：{apk_dst}（{apk_dst.stat().st_size / 1024 / 1024:.1f} MB）")
        print(f"[OK] 元数据：{meta_path}")
        print(f"[i] 版本：{meta['version_name']} (vc{meta['version_code']})，"
              f"commit={git['commit'][:12]}{' dirty' if git['dirty'] else ''}")
        print(f"[i] 签名：{sign['signer_dn'] or '未签名'} / {sign['signer_sha256'] or '-'}")
        return 0
    except Exception as e:
        print(f"[x] 构建失败：{e}")
        return 1
    finally:
        clean_chaquopy_temp()


if __name__ == "__main__":
    raise SystemExit(main())

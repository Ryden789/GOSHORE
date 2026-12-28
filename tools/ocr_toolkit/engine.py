"""OCR 引擎统一封装：RapidOCR / PaddleOCR。

三种状态显式区分，禁止静默降级：
- OK             正常返回
- ENGINE_MISSING 未安装该引擎
- INIT_FAILED    导入/初始化/识别失败（错误原因原样带回）
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import importlib
import importlib.metadata as md
import io
import os
import time
from dataclasses import asdict, dataclass
from pathlib import Path

SUPPORTED = ("rapid", "paddle", "deepseek")
STATUS_OK = "OK"
STATUS_MISSING = "ENGINE_MISSING"
STATUS_FAILED = "INIT_FAILED"


@dataclass
class OcrResult:
    text: str
    lines: list[str]
    scores: list[float]
    engine: str
    elapsed_ms: float
    status: str = STATUS_OK
    error: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


_ENGINES: dict[str, object] = {}
_INIT_ERRORS: dict[str, str] = {}
_INIT_MS: dict[str, float] = {}


def package_version(name: str) -> str:
    try:
        return md.version(name)
    except Exception:  # noqa: BLE001
        return "unknown"


def engine_label(engine: str) -> str:
    if engine == "rapid":
        return f"rapidocr:{package_version('rapidocr')}"
    if engine == "paddle":
        return f"paddleocr:{package_version('paddleocr')}"
    if engine == "deepseek":
        return "deepseek-vision"
    return engine


def engine_version(engine: str) -> str:
    if engine == "rapid":
        return package_version("rapidocr")
    if engine == "paddle":
        return package_version("paddleocr")
    if engine == "deepseek":
        try:
            from app import config
            return str(config.vision_model(config.load_settings()))
        except Exception:  # noqa: BLE001
            return "unknown"
    return "unknown"


def _init_rapid():
    mod = importlib.import_module("rapidocr")
    return mod.RapidOCR()


def _init_paddle():
    mod = importlib.import_module("paddleocr")
    # PaddleOCR 3.7 默认开启 MKLDNN 时，oneDNN 在 PIR 属性转换处报
    # ConvertPirAttribute2RuntimeAttribute；关闭后 CPU 可稳定推理。
    return mod.PaddleOCR(
        lang="ch",
        use_doc_orientation_classify=False,
        use_doc_unwarping=False,
        use_textline_orientation=False,
        enable_mkldnn=False,
    )


def _init_deepseek():
    from app import config

    settings = dict(config.load_settings() or {})
    if not str(settings.get("deepseek_api_key") or "").strip():
        env_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
        if not env_key:
            raise RuntimeError(
                "未配置 DeepSeek API Key（请到设置填写或设置环境变量 DEEPSEEK_API_KEY）")
        settings["deepseek_api_key"] = env_key
    return {"settings": settings, "model": config.vision_model(settings)}


_INITIALIZERS = {"rapid": _init_rapid, "paddle": _init_paddle, "deepseek": _init_deepseek}
_INSTALL_HINT = {
    "rapid": "pip install rapidocr onnxruntime",
    "paddle": "pip install paddleocr paddlepaddle",
    "deepseek": "配置 DeepSeek API Key 或环境变量 DEEPSEEK_API_KEY",
}


def init_engine(engine: str) -> tuple[object | None, str, str]:
    """返回 (实例, 状态, 错误)。初始化结果在进程内缓存。"""
    if engine not in _INITIALIZERS:
        return None, STATUS_MISSING, f"不支持的引擎：{engine}（可选：{', '.join(SUPPORTED)}）"
    if engine in _ENGINES:
        return _ENGINES[engine], STATUS_OK, ""
    if engine in _INIT_ERRORS:
        return None, STATUS_FAILED, _INIT_ERRORS[engine]
    t0 = time.perf_counter()
    try:
        # RapidOCR 初始化会打印模型路径日志；收进缓冲避免污染评测输出
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            inst = _INITIALIZERS[engine]()
    except ModuleNotFoundError as e:
        msg = f"未安装 {engine} 引擎（{e}）；安装命令：{_INSTALL_HINT[engine]}"
        _INIT_ERRORS[engine] = msg
        return None, STATUS_MISSING, msg
    except Exception as e:  # noqa: BLE001
        msg = f"{type(e).__name__}: {e}"
        _INIT_ERRORS[engine] = msg
        return None, STATUS_FAILED, msg
    _INIT_MS[engine] = (time.perf_counter() - t0) * 1000
    _ENGINES[engine] = inst
    return inst, STATUS_OK, ""


def init_elapsed_ms(engine: str) -> float:
    return round(_INIT_MS.get(engine, 0.0), 1)


def _run_rapid(inst, image_path: str) -> tuple[list[str], list[float]]:
    out = inst(image_path)
    txts = getattr(out, "txts", None)
    scores = getattr(out, "scores", None)
    if txts is None:
        return [], []
    lines = [str(x).strip() for x in txts if str(x).strip()]
    score_list = [float(x) for x in scores] if scores is not None else []
    if len(score_list) < len(lines):
        score_list += [0.0] * (len(lines) - len(score_list))
    return lines, score_list[:len(lines)]


def _run_paddle(inst, image_path: str) -> tuple[list[str], list[float]]:
    results = inst.predict(image_path)
    lines: list[str] = []
    scores: list[float] = []
    for page in results or []:
        try:
            texts = page["rec_texts"]
            sc = page["rec_scores"]
        except Exception:  # noqa: BLE001
            texts = getattr(page, "rec_texts", [])
            sc = getattr(page, "rec_scores", [])
        sc_len = len(sc) if sc is not None else 0
        for i, raw in enumerate(texts or []):
            text = str(raw).strip()
            if not text:
                continue
            lines.append(text)
            scores.append(float(sc[i]) if i < sc_len else 0.0)
    return lines, scores


def _run_deepseek(inst, image_path: str) -> tuple[list[str], list[float]]:
    from app import ocr

    p = Path(image_path)
    suffix = p.suffix.lower()
    mime = "image/png" if suffix == ".png" else "image/webp" if suffix == ".webp" else "image/jpeg"
    data_url = f"data:{mime};base64," + base64.b64encode(p.read_bytes()).decode("ascii")
    res = asyncio.run(ocr.recognize(data_url, inst["settings"], "essay"))
    text = str(res.get("text", ""))
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return lines, []


_RUNNERS = {"rapid": _run_rapid, "paddle": _run_paddle, "deepseek": _run_deepseek}


def recognize(image_path: str, engine: str = "rapid") -> OcrResult:
    """识别单张图片；端到端耗时包含读图与引擎调用，不含引擎初始化。"""
    label = engine_label(engine)
    inst, status, err = init_engine(engine)
    if inst is None:
        return OcrResult("", [], [], label, 0.0, status, err)
    t0 = time.perf_counter()
    try:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            lines, scores = _RUNNERS[engine](inst, image_path)
    except Exception as e:  # noqa: BLE001
        return OcrResult(
            "", [], [], label, round((time.perf_counter() - t0) * 1000, 1),
            STATUS_FAILED, f"{type(e).__name__}: {e}",
        )
    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    return OcrResult("\n".join(lines), lines, scores, label, elapsed_ms, STATUS_OK, "")

"""题库导入：自有 JSON 题库 + 网页/文本真题 AI 抽取。

导入的题目以 Markdown 写入 vault 的 99-自导入/{模块}/ 目录，
与人工整理的题库同构，解析、检索、AI 讲题全部复用现有链路。
"""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import re
import socket
import time
import unicodedata
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urljoin, urlparse, urlunparse

import httpx

from . import db, parser
from . import qid as qidmod
from .config import load_settings

IMPORT_ROOT = "99-自导入"

MODULES = ["常识判断", "言语理解", "数量关系", "判断推理", "资料分析", "综合分析"]


# ---------------- 题目规范化 ----------------

# 乱码特征：替换符 / 控制字符 / GBK-UTF8 互转的连续产物（须整串匹配，避免误杀"斤""烫"等正常字）
_MOJIBAKE_RE = re.compile(r"[\ufffd\x00-\x08\x0b\x0c\x0e-\x1f]")
_MOJIBAKE_SEQS = ("锟斤拷", "烫烫烫", "å¥", "çš„", "ä¸")

# pdfplumber 提取某些 PDF 时，字体缺 ToUnicode 映射会回退到康熙部首（U+2E80-U+2FDF），
# 其中大部分可用 NFKC 还原，极少数需手动兜底。
_RADICAL_FALLBACK = {
    "⻰": "龙",
}


def check_mojibake(text: str) -> bool:
    """检测文本是否含乱码特征（替换符/控制字符/典型转码连串）。"""
    if not text:
        return False
    if _MOJIBAKE_RE.search(text):
        return True
    return any(seq in text for seq in _MOJIBAKE_SEQS)


def normalize_item(raw: dict, idx: int = 0) -> tuple[dict | None, str]:
    """把一条原始题目数据规范化为内部结构。返回 (item, 错误原因)。"""
    stem = str(raw.get("stem") or raw.get("题干") or "").strip()
    if len(stem) < 5:
        return None, f"第{idx}题：题干缺失或过短"

    _fields = [
        ("题干", stem),
        ("解析", str(raw.get("analysis") or raw.get("解析") or "")),
        ("材料", str(raw.get("material") or raw.get("材料") or "")),
    ]
    for o in (raw.get("options") or raw.get("选项") or []):
        if isinstance(o, dict):
            _fields.append((f"选项{o.get('label', '')}", str(o.get("text") or "")))
        else:
            _fields.append(("选项", str(o)))
    for field, val in _fields:
        if check_mojibake(val):
            return None, f"第{idx}题：{field}含乱码字符，已拒绝入库"

    opts_raw = raw.get("options") or raw.get("选项") or []
    options: list[dict] = []
    for i, o in enumerate(opts_raw):
        if isinstance(o, str):
            # "A. xxx" 或纯文本
            m = re.match(r"^([A-F])[\.、．:：]?\s*(.*)$", o.strip())
            label, text = (m.group(1), m.group(2)) if m else ("ABCDEF"[i], o)
            options.append({"label": label, "text": text.strip()})
        elif isinstance(o, dict):
            options.append({
                "label": str(o.get("label") or "ABCDEF"[i]).upper(),
                "text": str(o.get("text") or "").strip(),
            })
    if len(options) < 2:
        return None, f"第{idx}题：选项不足 2 个"

    answer = str(raw.get("answer") or raw.get("答案") or "").strip().upper()
    m = re.search(r"[A-F]", answer)
    answer = m.group(0) if m else ""
    labels = {o["label"] for o in options}
    if answer and answer not in labels:
        return None, f"第{idx}题：答案 {answer} 不在选项中"
    # 空答案保留题目，由 plan_import 标记「缺答案」并阻止导入，预览才能列出问题

    module = str(raw.get("module") or raw.get("模块") or "").strip()
    try:
        no = int(raw.get("no") or raw.get("题号") or 0)
    except (TypeError, ValueError):
        no = 0
    return {
        "no": no,
        "stem": stem,
        "material": str(raw.get("material") or raw.get("材料") or "").strip(),
        "options": options,
        "answer": answer,
        "analysis": str(raw.get("analysis") or raw.get("解析") or "").strip(),
        "module": module,
        "kaodian": str(raw.get("kaodian") or raw.get("考点") or "").strip(),
        "region": str(raw.get("region") or raw.get("地区") or "").strip(),
        "year": str(raw.get("year") or raw.get("年份") or "").strip(),
        "exam": str(raw.get("exam") or raw.get("试卷") or "").strip(),
    }, ""


# ---------------- 导入规划：重复/跨卷/缺项检查（预览与提交共用） ----------------

_IMG_SRC_RE = re.compile(r'(<img\b[^>]*\bsrc=["\'])([^"\']+)(["\'])', re.I)
_MD_IMG_RE = re.compile(r"(!\[[^\]]*\]\()([^)]+)(\))")


def _normalize_md_images(text: str) -> str:
    """把本地相对图片路径统一成 /img?path=，供解析器原样保留。"""
    if not text:
        return text

    def _fix(src: str) -> str:
        s = (src or "").strip()
        if not s or s.startswith(("http://", "https://", "data:", "/img?path=")):
            return src
        return "/img?path=" + quote(s.replace("\\", "/").lstrip("/"))

    def repl_html(m: re.Match) -> str:
        return m.group(1) + _fix(m.group(2)) + m.group(3)

    def repl_md(m: re.Match) -> str:
        return m.group(1) + _fix(m.group(2)) + m.group(3)

    return _MD_IMG_RE.sub(repl_md, _IMG_SRC_RE.sub(repl_html, text))


def _options_of(obj: dict) -> list:
    opts = obj.get("options") if isinstance(obj, dict) else None
    if isinstance(opts, str):
        try:
            opts = json.loads(opts)
        except (TypeError, ValueError):
            opts = []
    return opts if isinstance(opts, list) else []


def _paper_signature(item: dict, defaults: dict) -> str:
    """套卷签名：优先 exam；无 exam 时退化为 region|year；都空表示无卷别。"""
    exam = str(item.get("exam") or defaults.get("exam") or "").strip()
    if exam:
        return "exam:" + qidmod.normalize_text(exam)
    region = str(item.get("region") or defaults.get("region") or "").strip()
    year = str(item.get("year") or defaults.get("year") or "").strip()
    if region or year:
        return "place:" + qidmod.normalize_text(region) + "|" + qidmod.normalize_text(year)
    return ""


def _local_image_path(src: str) -> str:
    """把图片 src 还原成 vault 内相对路径；外链/data URL 返回空串（不校验）。"""
    s = unquote(str(src or "").strip())
    if not s or s.startswith(("http://", "https://", "data:")):
        return ""
    if s.startswith("/img?path="):
        qs = parse_qs(urlparse(s).query)
        s = unquote((qs.get("path") or [""])[0])
    s = s.replace("\\", "/").lstrip("/")
    if not s or ".." in s.split("/"):
        return ""
    return s


def image_exists(rel: str) -> bool:
    """默认图片检查：vault 内存在该文件；APK 服务端会替换成 _IMG_DIR 检查。"""
    try:
        raw = (load_settings().get("vault_path") or "").strip()
        if not raw:
            return False
        vault = Path(raw).resolve()
        fp = (vault / rel).resolve()
        fp.relative_to(vault)
        return fp.is_file()
    except (OSError, ValueError):
        return False


def _iter_image_refs(item: dict) -> list[str]:
    fields = [str(item.get("stem") or ""), str(item.get("material") or ""),
              str(item.get("analysis") or "")]
    for o in item.get("options") or []:
        if isinstance(o, dict):
            fields.append(str(o.get("text") or ""))
    out: list[str] = []
    for text in fields:
        out.extend(m.group(1) for m in re.finditer(
            r'<img\b[^>]*\bsrc=["\']([^"\']+)["\']', text, re.I))
        out.extend(m.group(1) for m in re.finditer(
            r"!\[[^\]]*\]\(([^)]+)\)", text))
    return out


def _content_key(stem: str, options: list):
    """同题内容键与指纹：图片路径先归一化，避免相对路径与 /img?path= 判成两题。"""
    nstem = _normalize_md_images(str(stem or ""))
    nopts = []
    for o in options or []:
        if isinstance(o, dict):
            d = dict(o)
            d["text"] = _normalize_md_images(str(o.get("text") or ""))
            nopts.append(d)
        else:
            nopts.append(o)
    return qidmod.dedupe_key(nstem, nopts), nstem, nopts


def _existing_index() -> dict[str, list[dict]]:
    """读取当前题库（共享 + 私有）的同题索引：内容键 → 已有记录列表。"""
    index: dict[str, list[dict]] = {}
    try:
        conn = db.connect()
    except Exception:
        return index
    try:
        rows = conn.execute(
            "SELECT id,qid,path,module,exam,region,year,data"
            " FROM documents WHERE kind='真题'").fetchall()
    except Exception:
        rows = []
    finally:
        conn.close()
    for r in rows:
        try:
            d = json.loads(r["data"] or "{}")
        except (TypeError, ValueError):
            continue
        key, _, _ = _content_key(d.get("stem") or "", _options_of(d))
        if not key:
            continue
        sig = _paper_signature(
            {"exam": r["exam"], "region": r["region"], "year": r["year"]}, {})
        index.setdefault(key, []).append({
            "id": r["id"],
            "qid": r["qid"] or "",
            "path": r["path"] or "",
            "exam": r["exam"] or "",
            "region": r["region"] or "",
            "year": r["year"] or "",
            "module": r["module"] or "",
            "paper_sig": sig,
        })
    return index


def plan_import(items: list[dict], defaults: dict | None = None, *,
                existing: dict[str, list[dict]] | None = None,
                image_checker=None) -> dict:
    """为一批待导入题生成预览/提交共用的动作计划。

    - 同内容 + 同卷（库内或同批）→ duplicate / skip
    - 同内容 + 不同卷 → cross_paper / import（用套卷后缀生成独立 qid/path）
    - 缺答案、资料分析缺材料、本地图片引用不存在 → block
    """
    defaults = defaults or {}
    idx = existing if existing is not None else _existing_index()
    check_img = image_checker or image_exists
    rows: list[dict] = []
    issues: list[dict] = []
    planned: list[dict] = []
    summary = {"total": len(items), "import": 0, "skip_duplicate": 0,
               "block": 0, "cross_paper": 0,
               "missing_answer": 0, "missing_material": 0, "missing_image": 0}
    batch_seen: dict[tuple[str, str], dict] = {}
    batch_by_key: dict[str, list[str]] = {}
    existing_qids = {e["qid"] for entries in idx.values() for e in entries if e["qid"]}
    existing_paths = {e["path"] for entries in idx.values() for e in entries if e["path"]}

    for i, item in enumerate(items, 1):
        stem = str(item.get("stem") or "")
        opts = _options_of(item)
        key, norm_stem, norm_opts = _content_key(stem, opts)
        sig = _paper_signature(item, defaults)
        module = (item.get("module") if item.get("module") in MODULES
                  else (defaults.get("module") or "未分类"))
        exam = str(item.get("exam") or defaults.get("exam") or "").strip()
        row = {
            "index": i, "no": item.get("no") or 0, "stem": stem,
            "module": module, "exam": exam,
            "region": str(item.get("region") or defaults.get("region") or "").strip(),
            "year": str(item.get("year") or defaults.get("year") or "").strip(),
            "answer": item.get("answer") or "",
            "action": "import", "duplicate": False, "cross_paper": False,
            "issues": [], "existing_id": None, "existing_qid": "",
            "existing_exam": "", "qid": "", "path": "", "reason": "",
        }
        row_issues: list[dict] = []

        def add_issue(typ: str, action: str, message: str, **extra) -> None:
            ev = {"index": i, "no": row["no"], "stem": stem, "type": typ,
                  "action": action, "message": message}
            ev.update(extra)
            row_issues.append(ev)
            issues.append(ev)
            if typ in ("missing_answer", "missing_material", "missing_image"):
                summary[typ] += 1

        if not row["answer"]:
            add_issue("missing_answer", "block", "缺答案：本题未填写正确选项，已阻止导入")
        if module == "资料分析" and not str(item.get("material") or "").strip():
            add_issue("missing_material", "block",
                      "缺材料：资料分析题没有给定材料，已阻止导入")
        missing_imgs: list[str] = []
        for src in _iter_image_refs(item):
            rel = _local_image_path(src)
            if rel and not check_img(rel):
                missing_imgs.append(rel)
        for rel in dict.fromkeys(missing_imgs):
            add_issue("missing_image", "block",
                      f"缺配图：{rel} 未找到，已阻止导入", path=rel)

        if any(ev["action"] == "block" for ev in row_issues):
            row["action"] = "block"
            summary["block"] += 1
            row["reason"] = "；".join(ev["message"] for ev in row_issues)
        else:
            same = [e for e in idx.get(key, []) if e["paper_sig"] == sig] if key else []
            cross = [e for e in idx.get(key, []) if e["paper_sig"] != sig] if key else []
            batch_dupe = batch_seen.get((key, sig)) if key else None
            batch_cross = [s for s in batch_by_key.get(key, []) if s != sig] if key else []
            if batch_dupe:
                row["duplicate"] = True
                row["action"] = "skip"
                row["existing_id"] = batch_dupe.get("id")
                row["existing_qid"] = batch_dupe.get("qid") or ""
                row["existing_exam"] = batch_dupe.get("exam") or ""
                msg = (f"重复导入：与同批第 {batch_dupe['index']} 题内容相同且同卷，"
                       "将跳过")
                ev = {"index": i, "no": row["no"], "stem": stem, "type": "duplicate",
                      "action": "skip", "message": msg,
                      "existing_id": row["existing_id"],
                      "existing_qid": row["existing_qid"]}
                row_issues.append(ev)
                issues.append(ev)
                summary["skip_duplicate"] += 1
                row["reason"] = msg
            elif same:
                ex = same[0]
                row["duplicate"] = True
                row["action"] = "skip"
                row["existing_id"] = ex["id"]
                row["existing_qid"] = ex["qid"]
                row["existing_exam"] = ex["exam"]
                msg = (f"重复导入：题库已有同题（{ex['exam'] or '未标注试卷'}，"
                       f"qid {ex['qid'] or '-'}），将跳过并保留原题与学习记录")
                ev = {"index": i, "no": row["no"], "stem": stem, "type": "duplicate",
                      "action": "skip", "message": msg,
                      "existing_id": ex["id"], "existing_qid": ex["qid"],
                      "existing_exam": ex["exam"]}
                row_issues.append(ev)
                issues.append(ev)
                summary["skip_duplicate"] += 1
                row["reason"] = msg
            else:
                is_cross = bool(cross or batch_cross)
                row["cross_paper"] = is_cross
                if is_cross:
                    summary["cross_paper"] += 1
                    ex_exam = (cross[0]["exam"] if cross
                               else (batch_cross[0] if batch_cross else "")) or "其他试卷"
                    msg = (f"跨卷复用：同题已存在于「{ex_exam}」，本次按"
                           f"「{exam or '当前试卷'}」保留套卷归属与题序另行入库")
                    ev = {"index": i, "no": row["no"], "stem": stem,
                          "type": "cross_paper", "action": "import", "message": msg}
                    row_issues.append(ev)
                    issues.append(ev)
                    row["reason"] = msg
                base_fp = (qidmod.content_fingerprint(norm_stem, norm_opts)
                           or f"imp-{int(time.time())}-{i}")
                qid = base_fp
                if is_cross:
                    tag = hashlib.sha1((sig or "default").encode("utf-8")).hexdigest()[:8]
                    qid = f"{base_fp}-{tag}"
                rel = f"{IMPORT_ROOT}/{module}/{qid}.md"
                if qid in existing_qids or rel in existing_paths:
                    tag = hashlib.sha1((key + "|" + sig).encode("utf-8")).hexdigest()[:8]
                    qid = f"{base_fp}-{tag}"
                    rel = f"{IMPORT_ROOT}/{module}/{qid}.md"
                row["qid"] = qid
                row["path"] = rel
                summary["import"] += 1
                planned.append({"index": i, "item": item, "qid": qid, "rel": rel,
                                "module": module, "cross_paper": is_cross})
                existing_qids.add(qid)
                existing_paths.add(rel)
                if key:
                    batch_seen[(key, sig)] = {"index": i, "id": None, "qid": qid,
                                              "exam": exam}
                    batch_by_key.setdefault(key, []).append(sig)
        row["issues"] = row_issues
        rows.append(row)

    return {"rows": rows, "issues": issues, "planned": planned, "summary": summary}


def preview_import(items: list[dict], defaults: dict | None = None, *,
                   existing: dict[str, list[dict]] | None = None,
                   image_checker=None) -> dict:
    """导入预览：返回解析题、逐条动作、问题清单与汇总（不入库）。"""
    plan = plan_import(items, defaults, existing=existing,
                       image_checker=image_checker)
    return {"items": items, "rows": plan["rows"], "issues": plan["issues"],
            "summary": plan["summary"], "count": len(items)}


def _split_top_level_objects(text: str) -> list[str]:
    """从（可能截断的）数组文本中切出完整的顶层对象串，用于容错抢救。"""
    objs, depth, start = [], 0, -1
    in_str, esc = False, False
    for i, ch in enumerate(text):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            if depth > 0:
                depth -= 1
                if depth == 0 and start >= 0:
                    objs.append(text[start:i + 1])
                    start = -1
    return objs


def parse_json_bank(text: str) -> tuple[list[dict], list[str]]:
    """解析用户自有题库 JSON（数组）。返回 (items, errors)。

    AI 输出可能因 max_tokens 截断导致整体解析失败，此时逐顶层对象抢救完整题目。
    """
    text = text.strip()
    m = re.search(r"\[[\s\S]*\]", text)
    if not m:
        return [], ["未找到 JSON 数组"]
    raw_text = m.group(0)
    note = ""
    try:
        arr = json.loads(raw_text, strict=False)
    except json.JSONDecodeError as e:
        arr, broken = [], 0
        for seg in _split_top_level_objects(raw_text):
            try:
                arr.append(json.loads(seg, strict=False))
            except json.JSONDecodeError:
                broken += 1
        if not arr:
            return [], [f"JSON 解析失败：{e}"]
        note = f"AI 输出不完整（{e.msg}），已抢救 {len(arr)} 条完整题目" + (f"，丢弃 {broken} 条损坏数据" if broken else "")
    if not isinstance(arr, list):
        return [], ["JSON 顶层必须是数组"]
    items, errors = [], []
    if note:
        errors.append(note)
    for i, raw in enumerate(arr, 1):
        if not isinstance(raw, dict):
            errors.append(f"第{i}条不是对象")
            continue
        item, err = normalize_item(raw, i)
        if item:
            items.append(item)
        else:
            errors.append(err)
    return items, errors


# ---------------- Markdown 生成与入库 ----------------

def to_markdown(item: dict, qid: str, defaults: dict) -> str:
    region = item.get("region") or defaults.get("region", "")
    year = item.get("year") or defaults.get("year", "")
    exam = item.get("exam") or defaults.get("exam", "")
    kaodian = item.get("kaodian") or defaults.get("kaodian", "")
    title = re.sub(r"\s+", "", item["stem"])[:24]
    stem = _normalize_md_images(item["stem"])
    material = _normalize_md_images(item.get("material") or "")
    opts = "\n".join(
        f"- {o['label']}. {_normalize_md_images(o['text'])}"
        f"{' ✅' if o['label'] == item['answer'] else ''}"
        for o in item["options"]
    )
    analysis = _normalize_md_images(item["analysis"] or "") or "（暂无解析）"
    material_block = f"## 给定材料\n{material}\n\n" if material else ""
    return f"""---
类型: 真题
qid: {qid}
地区: {region}
年份: "{year}"
试卷: {exam}
题号: {item.get('no') or 0}
考点: {kaodian}
tags: [自导入]
---

# {title}

{material_block}## 题干
{stem}

## 选项
{opts}

## 官方解析
答案：{item['answer']}

{analysis}
"""


def _vault_or_error(s: dict) -> tuple[Path | None, dict | None]:
    """取已配置的 vault 目录；未配置或不存在时返回 (None, 错误响应)。

    必须显式拦空串：``Path("")`` 等于当前目录且 ``.exists()`` 恒为 True，
    会让导入把题目写进进程工作目录（打包后是 exe 所在目录），返回 ok:true
    却因不在 vault 内而永远不会被 reindex 收录 —— 用户眼里就是「导入成功但找不到题」。
    """
    raw = (s.get("vault_path") or "").strip()
    if not raw:
        return None, {"ok": False, "error": "尚未设置题库源目录（vault_path），请先在设置里指定"}
    vault = Path(raw)
    if not vault.is_dir():
        return None, {"ok": False, "error": f"vault 路径不存在：{vault}"}
    return vault, None


def commit_items(items: list[dict], defaults: dict) -> dict:
    """写 md 文件到 vault 并直接 upsert 进库（重复跳过、跨卷保留归属）。"""
    s = load_settings()
    vault, err = _vault_or_error(s)
    if err:
        return err

    plan = plan_import(items, defaults)
    conn = db.connect()
    db.init_db(conn)
    # split 模式下 documents / docs_fts 是只读 TEMP VIEW（题库在 content.db），
    # 任何写都会报 "cannot modify ... because it is a view"；题库写入统一走
    # content_writer()。legacy 单库模式仍然直接写 conn。
    wconn = db.content_writer() if db.split_enabled() else conn
    saved, failed = 0, []
    for prow in plan["planned"]:
        item = prow["item"]
        qid, rel = prow["qid"], prow["rel"]
        text = to_markdown(item, qid, defaults)
        try:
            fp = vault / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(text, encoding="utf-8")
            p = parser.parse(rel, text)
            db._upsert(wconn, p, fp.stat().st_mtime)
            saved += 1
        except Exception as e:
            failed.append(f"第{prow['index']}题入库失败：{e}")
    wconn.commit()
    if wconn is not conn:
        wconn.close()
    conn.commit()
    conn.close()
    summary = plan["summary"]
    skipped_items = [
        {k: ev.get(k) for k in (
            "index", "no", "stem", "type", "action", "message",
            "existing_id", "existing_qid", "existing_exam")}
        for ev in plan["issues"] if ev["action"] in ("skip", "block")
    ]
    return {
        "ok": True, "saved": saved, "failed": failed,
        "duplicates": summary["skip_duplicate"],
        "blocked": summary["block"],
        "cross_paper": summary["cross_paper"],
        "skipped_items": skipped_items,
        "summary": summary,
        "total": db.facets().get("counts", {}).get("真题", 0),
    }


# ---------------- 文件格式解析（PDF / Word / Excel） ----------------

def extract_text_from_file(name: str, data: bytes) -> str:
    """从上传文件中提取纯文本。支持 .pdf/.docx/.xlsx/.csv/.md/.txt。"""
    import io
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext == "pdf":
        import pdfplumber
        parts = []
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            for page in pdf.pages:
                t = page.extract_text() or ""
                if t.strip():
                    parts.append(t)
        text = "\n\n".join(parts)
        # 修复字体缺 ToUnicode 映射导致的康熙部首乱码（⽉→月、⼒→力），其余字符不动
        text = "".join(
            _RADICAL_FALLBACK.get(ch) or (unicodedata.normalize("NFKC", ch) if "⺀" <= ch <= "⿟" else ch)
            for ch in text
        )
        return text
    if ext == "docx":
        import docx
        doc = docx.Document(io.BytesIO(data))
        return "\n".join(p.text for p in doc.paragraphs if p.text.strip())
    if ext in ("xlsx", "xls"):
        import pandas as pd
        df = pd.read_excel(io.BytesIO(data))
        return df.to_csv(index=False, sep="\t")
    if ext == "csv":
        # 用标准库 csv 而不是 pandas：这里只需要「逐行切成制表符分隔」，
        # pandas 的价值（类型推断、缺失值、列选择）一个都用不上，却要付
        # 一次 ~0.9s 的冷启动（import pandas 会连带 numpy 等），而且它跑在
        # 事件循环线程上，冷启动那 0.9s 里整个服务都在排队。
        # 实测 300 行 CSV：pandas 冷 923ms / 热 15ms，标准库 0.4ms，输出一致。
        import csv as _csv
        for enc in ("utf-8-sig", "gbk", "gb18030"):
            try:
                text = data.decode(enc)
            except Exception:
                continue
            try:
                rows = list(_csv.reader(io.StringIO(text)))
            except Exception:
                continue
            if not rows:
                continue
            width = max(len(r) for r in rows)
            out = []
            for r in rows:
                r = [c.replace("\t", " ").replace("\r", " ").replace("\n", " ")
                     for c in r]
                r += [""] * (width - len(r))
                out.append("\t".join(r))
            return "\n".join(out)
        return data.decode("utf-8", errors="ignore")
    # md / txt / 其他纯文本
    for enc in ("utf-8", "gbk", "gb18030"):
        try:
            return data.decode(enc)
        except Exception:
            continue
    return data.decode("utf-8", errors="ignore")


# ---------------- 网页/文本 → AI 抽取 ----------------

# SSRF 防护：抓取地址来自用户输入，服务又监听 0.0.0.0，若不校验目标，
# 局域网内任何人都能让服务去请求本机/内网（云元数据 169.254.169.254、
# 路由器后台、内网服务等）。这里只放行「公网 http/https」，并在**每一跳**
# 重定向后重新校验。
_ALLOWED_SCHEMES = ("http", "https")
_MAX_REDIRECTS = 5
_MAX_FETCH_BYTES = 5 * 1024 * 1024      # 单页正文上限，防超大响应拖垮服务


class UnsafeUrlError(ValueError):
    """目标地址被安全策略拒绝（协议 / 主机 / 解析出的 IP 命中黑名单）。"""


def _is_blocked_ip(ip: str) -> bool:
    """IP 是否属于不可访问的回环 / 私有 / 链路本地 / 保留 / 多播 / 未指定段。"""
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return True                     # 解析不出的一律按危险处理
    if isinstance(a, ipaddress.IPv6Address) and a.ipv4_mapped:
        a = a.ipv4_mapped               # ::ffff:127.0.0.1 也要按 IPv4 判
    return (a.is_private or a.is_loopback or a.is_link_local
            or a.is_reserved or a.is_multicast or a.is_unspecified)


def _resolve_ips(host: str) -> list[str]:
    """解析主机名对应的全部 IP（含字面 IP）。解析失败抛 UnsafeUrlError。"""
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError) as e:
        raise UnsafeUrlError(f"无法解析目标主机：{host}") from e
    ips = []
    for info in infos:
        ip = info[4][0]
        if ip not in ips:
            ips.append(ip)
    return ips


def _pin_safe_url(url: str) -> tuple[str, str, str]:
    """校验 URL，并把主机名换成刚解析出的 IP 返回。

    返回 ``(连接用 URL, Host 头, TLS SNI 主机名)``。关键点：**只解析一次**，
    连接时直接连这个 IP，httpx 不会再自己解析一遍 —— 否则「校验时是公网 IP、
    连接时 DNS rebinding 到 127.0.0.1」的 TOCTOU 窗口依然存在。

    TLS 仍按原主机名校验证书（httpcore 的 ``sni_hostname`` 扩展），所以不会
    因为换成 IP 连接而接受一张给内网主机签发的证书。
    """
    u = (url or "").strip()
    if not u:
        raise UnsafeUrlError("链接为空")
    p = urlparse(u)
    if p.scheme.lower() not in _ALLOWED_SCHEMES:
        raise UnsafeUrlError("仅支持 http/https 链接")
    if p.username is not None or p.password is not None:
        raise UnsafeUrlError("链接不能包含用户名/密码")
    host = p.hostname
    if not host:
        raise UnsafeUrlError("链接缺少主机名")
    ips = _resolve_ips(host)
    if not ips:
        raise UnsafeUrlError("目标主机没有可用地址")
    for ip in ips:
        if _is_blocked_ip(ip):
            raise UnsafeUrlError(f"目标地址指向内网或保留地址（{ip}），已拒绝抓取")

    ip = ips[0]
    try:
        port = p.port
    except ValueError as e:
        raise UnsafeUrlError("链接端口不合法") from e
    host_part = f"[{ip}]" if ":" in ip else ip
    netloc = host_part + (f":{port}" if port else "")
    pinned = urlunparse((p.scheme.lower(), netloc, p.path or "/", p.params, p.query, ""))

    # Host 头保留原主机名（含端口），TLS SNI 也用原主机名。
    # 非 ASCII 域名先转 punycode，避免 httpx 编码请求头时抛 UnicodeEncodeError。
    try:
        host_ascii = host.encode("idna").decode("ascii")
    except UnicodeError as e:
        raise UnsafeUrlError("主机名不是合法域名") from e
    host_header = f"[{host_ascii}]" if ":" in host_ascii else host_ascii
    if port:
        host_header += f":{port}"
    return pinned, host_header, host_ascii


def assert_safe_url(url: str) -> str:
    """校验 URL 可安全抓取，返回原 URL；不安全则抛 UnsafeUrlError。

    规则：仅 http/https；主机解析出的**每一个** IP 都不得命中黑名单段。
    这样既挡住直接写内网 IP，也挡住「域名解析到内网」「DNS rebinding 到内网」
    「十进制/八进制 IP」这类绕过写法。
    """
    _pin_safe_url(url)
    return (url or "").strip()


async def _pin_safe_url_async(url: str) -> tuple[str, str, str]:
    """在 worker 线程里做解析/校验——getaddrinfo 是阻塞调用，别卡住事件循环。"""
    return await asyncio.get_running_loop().run_in_executor(None, _pin_safe_url, url)


async def fetch_url_text(url: str) -> str:
    """抓取网页并剥离 HTML 标签得到纯文本。

    安全约束：只允许 http/https 公网地址；关闭自动重定向，改为手动逐跳跟随，
    **每一跳都重新解析并固定 IP**；限制跳转次数与响应体大小。
    """
    current = (url or "").strip()
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(30.0),
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
        follow_redirects=False,
        # 不走环境代理：代理会按域名重新解析，等于把刚固定好的 IP 又交回去。
        trust_env=False,
    ) as client:
        for _ in range(_MAX_REDIRECTS + 1):
            pinned, host_header, tls_host = await _pin_safe_url_async(current)
            headers = {"Host": host_header}
            async with client.stream(
                "GET", pinned, headers=headers,
                extensions={"sni_hostname": tls_host},
            ) as r:
                loc = r.headers.get("location")
                if r.is_redirect and loc:
                    # 重定向目标同样可能是内网 —— 必须重新校验再跟
                    current = urljoin(current, loc)
                    continue
                r.raise_for_status()
                chunks, total = [], 0
                async for chunk in r.aiter_bytes():
                    if total + len(chunk) > _MAX_FETCH_BYTES:
                        chunks.append(chunk[:_MAX_FETCH_BYTES - total])   # 截断，不整段丢弃
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                body = b"".join(chunks)
                html = body.decode(r.encoding or "utf-8", "ignore")
                break
        else:
            raise UnsafeUrlError(f"重定向次数过多（上限 {_MAX_REDIRECTS} 次）")
    html = re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>", "", html, flags=re.I)
    html = re.sub(r"<br\s*/?>", "\n", html, flags=re.I)
    html = re.sub(r"</(p|div|li|tr|h\d)>", "\n", html, flags=re.I)
    text = re.sub(r"<[^>]+>", "", html)
    text = re.sub(r"&nbsp;?", " ", text)
    text = re.sub(r"&[a-z]+;", " ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


_EXTRACT_PROMPT = """你是公务员行测/事业单位职测题库录入员，熟悉国考、省考与事业单位C类题型。从用户给的网页/文本内容中抽取所有选择题（真题），输出 JSON 数组，不要任何额外文字或 markdown 代码块，JSON 紧凑输出（不缩进、不换行）。

每题格式：
{"no":1,"stem":"完整题干（含材料中的设问句）","options":["A. ...","B. ...","C. ...","D. ..."],"answer":"A","analysis":"一两句简析（60字内）","module":"模块","kaodian":"考点","year":"年份","exam":"试卷名"}

no 为原卷题号（数字，如 1、2…100；原文没给题号填 0），用于完整性核对，必须如实填写、不得编造跳过。
module 只能是：常识判断 / 言语理解 / 数量关系 / 判断推理 / 资料分析 / 综合分析（按题目内容判断）。
answer 与 analysis 规则：
- 用户消息附【官方答案表】时，answer 严格按表中题号对应填写，analysis 由你依据该正确答案写简析
- 原文题目附近自带答案（如"【答案】B"）时以原文答案为准
- 都没有时才由你自己作答给出最可能的字母并写简析
只抽取完整的选择题（题干+至少2个选项+答案），不完整的跳过。没有可抽取的题就输出 []。"""


def _chunk_text(text: str, size: int = 8000, overlap: int = 2500) -> list[str]:
    """滑窗切块（带重叠，防止材料与题目被切到不同段），窗口边界对齐到整行。"""
    if len(text) <= size:
        return [text]
    chunks, start, n = [], 0, len(text)
    while start < n:
        end = min(start + size, n)
        if end < n:
            nl = text.rfind("\n", start + overlap, end)
            if nl > start:
                end = nl
        chunks.append(text[start:end])
        if end >= n:
            break
        nxt = text.find("\n", max(end - overlap, 0), end)
        start = nxt + 1 if nxt != -1 else end - overlap
    return chunks


_ANSWER_PAIR_RE = re.compile(r"(\d{1,3})[ \t]*[.、．:：\]】][ \t]*(?:【答案】[ \t]*)?([A-DＡ-Ｄ])(?![a-zA-Z])")


def _find_answer_region(text: str) -> str:
    """定位答案区：优先找“参考答案/答案速查”等标题，否则找全局最密集的“题号+字母”窗口。"""
    m = list(re.finditer(r"参考答案|答案速查|答案与解析|答案解析|试题答案|答案一览", text))
    if m:
        start = m[-1].start()
        return text[start:start + 8000]
    best, best_cnt = "", 0
    step, win = 2000, 3000
    for i in range(0, max(len(text) - win, 1), step):
        seg = text[i:i + win]
        cnt = len(_ANSWER_PAIR_RE.findall(seg))
        if cnt > best_cnt:
            best, best_cnt = seg, cnt
    return best if best_cnt >= 8 else ""


def _extract_answer_table(text: str) -> dict[int, str]:
    """从全文中识别官方答案表，返回 {题号: 答案字母}。识别不到返回空 dict。"""
    region = _find_answer_region(text)
    if not region:
        return {}
    table: dict[int, str] = {}
    for mm in _ANSWER_PAIR_RE.finditer(region):
        qno, letter = int(mm.group(1)), mm.group(2)
        if "Ａ" <= letter <= "Ｄ":  # 全角字母转半角
            letter = chr(ord(letter) - 0xFEE0)
        if 1 <= qno <= 200 and qno not in table:  # 同题号首次出现为准（答案行总在解析前）
            table[qno] = letter
    return table if len(table) >= 5 else {}


def _compress_ranges(nums: list[int]) -> str:
    """把连续题号压缩为区间显示，如 [21,22,23,67] → '21-23、67'。"""
    if not nums:
        return ""
    parts, start, prev = [], nums[0], nums[0]
    for n in nums[1:]:
        if n == prev + 1:
            prev = n
            continue
        parts.append(f"{start}-{prev}" if start != prev else str(start))
        start = prev = n
    parts.append(f"{start}-{prev}" if start != prev else str(start))
    return "、".join(parts)


_QNO_RE = re.compile(r"(?m)^\s*(\d{1,3})\s*[.、．]\S")


def _completeness_note(text: str, items: list[dict]) -> str:
    """对比原文题号序列与抽取结果，生成完整性提示（网友回忆版常缺半份题）。"""
    src_nos = sorted({int(m.group(1)) for m in _QNO_RE.finditer(text) if int(m.group(1)) <= 200})
    got_nos = {it.get("no", 0) for it in items} - {0}
    if not src_nos or len(got_nos) < len(items) * 0.8:
        return ""  # 题号缺失太多说明 AI 没按格式填 no，核对无意义
    missing = sorted(set(src_nos) - got_nos)
    note = f"完整性核对：原卷检测到 {len(src_nos)} 题，成功抽取 {len(got_nos)} 题"
    if missing:
        note += f"，缺失题号：{_compress_ranges(missing)}（源文件不完整或抽取遗漏，建议换完整版重新导入）"
    return note


async def ai_extract_questions(text: str, extra_items: list[dict] | None = None) -> tuple[list[dict], str]:
    """用 DeepSeek 从网页文本中抽取真题。extra_items 为图形题等外部构造条目，合并后再做完整性核对。"""
    s = load_settings()
    if not s["deepseek_api_key"]:
        return [], "未配置 DeepSeek API Key，请先在设置页配置"
    chunks = _chunk_text(text)
    # 答案表常在文末，分段后前面段落看不到 → 识别出来附加到每段，强制按官方答案抽取
    answers = _extract_answer_table(text)
    answer_hint = ""
    if answers:
        pairs = " ".join(f"{k}.{v}" for k, v in sorted(answers.items()))
        answer_hint = (
            "\n\n【官方答案表】（answer 必须严格按此表题号对应填写；表中缺失的题号才允许自行作答）\n" + pairs
        )
    url = s["deepseek_base_url"].rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {s['deepseek_api_key']}"}
    items: list[dict] = []
    notes: list[str] = []
    seen: set[str] = set()  # 重叠区题目会被重复抽取，按题干去重
    async with httpx.AsyncClient(timeout=httpx.Timeout(180.0)) as client:
        for i, chunk in enumerate(chunks, 1):
            payload = {
                "model": s["deepseek_model"],
                "messages": [
                    {"role": "system", "content": _EXTRACT_PROMPT},
                    {"role": "user", "content": chunk + answer_hint},
                ],
                "temperature": 0,
                "max_tokens": 8000,
            }
            try:
                r = await client.post(url, json=payload, headers=headers)
                if r.status_code != 200:
                    notes.append(f"第{i}段：AI 接口错误 {r.status_code}")
                    continue
                content = r.json()["choices"][0]["message"]["content"]
            except Exception as e:
                notes.append(f"第{i}段：请求失败 {e}")
                continue
            got, errors = parse_json_bank(content)
            for it in got:
                # 有原卷题号按题号去重（滑窗重叠段会重复抽题），否则按题干前缀
                key = f"no:{it['no']}" if it.get("no") else re.sub(r"\s+", "", it["stem"])[:40]
                if key and key not in seen:
                    seen.add(key)
                    items.append(it)
            notes.extend(f"第{i}段：{e}" for e in errors[:2])
    if not items and not notes:
        return [], "AI 未从内容中识别出完整题目"
    if extra_items:
        by_no = {it.get("no"): it for it in items}
        added = 0
        for f in extra_items:
            ex = by_no.get(f.get("no"))
            if ex is None:
                items.append(f)
                added += 1
            elif all(len(o["text"]) <= 2 for o in ex["options"]):
                items[items.index(ex)] = f  # AI 抽到的是无图占位版 → 换带图版
                added += 1
        if added:
            items.sort(key=lambda x: (x.get("no") or 9999))
            notes.append(f"图形题补抽 {added} 道（图形已存入题库图片目录）")
    if answers:
        notes.append(f"已检测到官方答案表（{len(answers)} 题），答案以原卷为准")
    comp = _completeness_note(text, items)
    if comp:
        notes.append(comp)
    # 选项数异常提示（行测/职测选择题常见4选项，AI 可能漏抽尾部选项）
    odd = [i + 1 for i, it in enumerate(items) if len(it["options"]) < 4]
    if odd:
        notes.append(f"{len(odd)} 题选项不足4个（第 {', '.join(map(str, odd[:10]))} 题），请在预览中核对")
    return items, "；".join(notes[:5])

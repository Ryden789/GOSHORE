"""OCR 指标口径（OCR-001 §5.3 写死，避免报告口径漂移）。

指标定义：
- CER：字符级 Levenshtein 距离 ÷ 金标字数（标点计入，去空白后比对）
- 字准确率：1 − CER
- 行准确率：difflib.SequenceMatcher 行级对齐后，完全相同行数 ÷ 金标行数
- 需人工修改字符数：把识别文本改成金标所需的最小编辑次数（替换/插入/删除各计 1）
- 混淆字对：对齐后 replace 且两侧长度均为 1 的 (金标字, 识别字)，按频次降序
"""
from __future__ import annotations

import re
from collections import Counter
from difflib import SequenceMatcher

_WS_RE = re.compile(r"\s+")


def clean_text(text: str) -> str:
    """评测比对前去掉空白与换行；中文正文标点保留并计入 CER。"""
    return _WS_RE.sub("", text or "")


def clean_lines(text: str) -> list[str]:
    """逐行去首尾空白并丢弃空行，用于行准确率对齐。"""
    out: list[str] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if line:
            out.append(_WS_RE.sub("", line))
    return out


def _edit_ops(ref: str, hyp: str) -> tuple[int, int, int, int]:
    """返回 (最小编辑距离, 替换数, 插入数, 删除数)。"""
    n, m = len(ref), len(hyp)
    if n == 0:
        return m, 0, m, 0
    if m == 0:
        return n, 0, 0, n
    dp = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n + 1):
        dp[i][0] = i
    for j in range(m + 1):
        dp[0][j] = j
    for i in range(1, n + 1):
        ri = ref[i - 1]
        row = dp[i]
        prev = dp[i - 1]
        for j in range(1, m + 1):
            cost = 0 if ri == hyp[j - 1] else 1
            row[j] = min(prev[j] + 1, row[j - 1] + 1, prev[j - 1] + cost)

    # 回溯统计编辑类型；平局时按 替换 → 删除 → 插入 取，保证结果稳定
    i, j = n, m
    subs = ins = dels = 0
    while i > 0 or j > 0:
        if i > 0 and j > 0 and ref[i - 1] == hyp[j - 1] and dp[i][j] == dp[i - 1][j - 1]:
            i -= 1
            j -= 1
        elif i > 0 and j > 0 and dp[i][j] == dp[i - 1][j - 1] + 1:
            subs += 1
            i -= 1
            j -= 1
        elif i > 0 and dp[i][j] == dp[i - 1][j] + 1:
            dels += 1
            i -= 1
        else:
            ins += 1
            j -= 1
    return dp[n][m], subs, ins, dels


def levenshtein(ref: str, hyp: str) -> int:
    """字符级 Levenshtein 距离（去空白后）。"""
    return _edit_ops(clean_text(ref), clean_text(hyp))[0]


def confusion_pairs(ref: str, hyp: str) -> list[tuple[str, str, int]]:
    """对齐后 replace 且两侧长度均为 1 的 (金标字, 识别字) 频次。"""
    a, b = clean_text(ref), clean_text(hyp)
    counter: Counter[tuple[str, str]] = Counter()
    matcher = SequenceMatcher(None, a, b, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "replace" and (i2 - i1) == 1 and (j2 - j1) == 1:
            counter[(a[i1], b[j1])] += 1
    return [(x, y, n) for (x, y), n in sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))]


def line_accuracy(gold_text: str, pred_text: str) -> tuple[float, int, int]:
    """返回 (行准确率, 完全匹配行数, 金标行数)。"""
    gold_lines = clean_lines(gold_text)
    pred_lines = clean_lines(pred_text)
    if not gold_lines:
        return (1.0 if not pred_lines else 0.0), 0, 0
    matcher = SequenceMatcher(None, gold_lines, pred_lines, autojunk=False)
    matched = sum(block.size for block in matcher.get_matching_blocks())
    return matched / len(gold_lines), matched, len(gold_lines)


def evaluate_pair(gold_text: str, pred_text: str) -> dict:
    """计算单份样本的全部指标。"""
    gold_clean = clean_text(gold_text)
    pred_clean = clean_text(pred_text)
    distance, subs, ins, dels = _edit_ops(gold_clean, pred_clean)
    gold_chars = len(gold_clean)
    cer = distance / gold_chars if gold_chars else (0.0 if distance == 0 else 1.0)
    la, matched_lines, gold_lines = line_accuracy(gold_text, pred_text)
    return {
        "gold_chars": gold_chars,
        "pred_chars": len(pred_clean),
        "edit_distance": distance,
        "manual_edit_chars": distance,
        "substitutions": subs,
        "insertions": ins,
        "deletions": dels,
        "cer": round(cer, 6),
        "char_accuracy": round(1.0 - cer, 6),
        "line_accuracy": round(la, 6),
        "matched_lines": matched_lines,
        "gold_lines": gold_lines,
        "confusion_pairs": [[a, b, n] for a, b, n in confusion_pairs(gold_text, pred_text)],
    }


def _p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round(0.95 * (len(ordered) - 1)))))
    return ordered[idx]


def aggregate(samples: list[dict]) -> dict:
    """按样本明细聚合；CER/行准确率用字符/行加权，同时给逐样本均值。"""
    ok = [s for s in samples if s.get("status", "OK") == "OK"]
    gold_chars = sum(int(s.get("gold_chars") or 0) for s in ok)
    edits = sum(int(s.get("edit_distance") or 0) for s in ok)
    gold_lines = sum(int(s.get("gold_lines") or 0) for s in ok)
    matched_lines = sum(int(s.get("matched_lines") or 0) for s in ok)
    elapsed = [float(s.get("elapsed_ms") or 0) for s in ok]
    corpus_cer = edits / gold_chars if gold_chars else 0.0
    corpus_line = matched_lines / gold_lines if gold_lines else 0.0
    n = len(ok)
    return {
        "samples": len(samples),
        "ok": n,
        "failed": len(samples) - n,
        "gold_chars": gold_chars,
        "edit_distance": edits,
        "manual_edit_chars": edits,
        "cer": round(corpus_cer, 6),
        "char_accuracy": round(1.0 - corpus_cer, 6),
        "line_accuracy": round(corpus_line, 6),
        "matched_lines": matched_lines,
        "gold_lines": gold_lines,
        "mean_cer": round(sum(float(s["cer"]) for s in ok) / n, 6) if n else 0.0,
        "mean_char_accuracy": round(sum(float(s["char_accuracy"]) for s in ok) / n, 6) if n else 0.0,
        "mean_line_accuracy": round(sum(float(s["line_accuracy"]) for s in ok) / n, 6) if n else 0.0,
        "mean_manual_edit_chars": round(edits / n, 3) if n else 0.0,
        "mean_elapsed_ms": round(sum(elapsed) / n, 1) if n else 0.0,
        "median_elapsed_ms": round(sorted(elapsed)[len(elapsed) // 2], 1) if elapsed else 0.0,
        "p95_elapsed_ms": round(_p95(elapsed), 1),
        "total_elapsed_ms": round(sum(elapsed), 1),
    }


def merge_confusions(samples: list[dict], top: int = 20) -> list[list]:
    """合并所有样本的混淆字对并按频次降序取 TopN。"""
    counter: Counter[tuple[str, str]] = Counter()
    for s in samples:
        for pair in s.get("confusion_pairs") or []:
            if len(pair) == 3:
                counter[(str(pair[0]), str(pair[1]))] += int(pair[2])
    ranked = sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))
    return [[a, b, n] for (a, b), n in ranked[:top]]

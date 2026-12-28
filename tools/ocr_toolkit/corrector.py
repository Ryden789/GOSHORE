"""申论 OCR 词表纠错（OCR-001 §5.2）：只建议不替换，四层规则，输出可审计 changes。

硬约束：
- 不读取金标目录，纠错只依赖词表、形近字表与识别文本；
- 默认返回原文不变，changes 只是建议，必须经人工确认后才可应用；
- 同一位置只取最高优先级候选，选中的建议互不重叠，不连锁改写。
"""
from __future__ import annotations

from pathlib import Path

GLOSSARY_PATH = Path(__file__).with_name("glossary_shenlun.txt")
CONFUSABLE_PATH = Path(__file__).with_name("confusable_zh.txt")
MIN_WORD_LEN = 3
MAX_WORD_LEN = 6
L2_CONFIDENCE = 0.86
L3_CONFIDENCE = 0.72
DEFAULT_SCORE_THRESHOLD = 0.8

CHANGE_FIELDS = (
    "line", "start", "end", "raw", "suggest", "rule", "basis", "confidence",
)


def load_glossary(path: Path | str | None = None) -> list[str]:
    """读取词表：一行一词，跳过空行与 # 注释，去重并保留顺序。"""
    p = Path(path) if path else GLOSSARY_PATH
    words: list[str] = []
    seen: set[str] = set()
    for raw in p.read_text(encoding="utf-8").splitlines():
        word = raw.strip()
        if not word or word.startswith("#") or len(word) < MIN_WORD_LEN:
            continue
        if word not in seen:
            seen.add(word)
            words.append(word)
    return words


def load_confusables(path: Path | str | None = None) -> dict[str, set[str]]:
    """读取形近字表：一行一组（空白分隔），返回 字→可互查字集合。"""
    p = Path(path) if path else CONFUSABLE_PATH
    mapping: dict[str, set[str]] = {}
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        chars = [c for c in line.split() if len(c) == 1]
        if len(chars) < 2:
            continue
        for ch in chars:
            mapping.setdefault(ch, set()).update(c for c in chars if c != ch)
    return mapping


def _distance_is_one(a: str, b: str) -> bool:
    """判断两个非空字符串的编辑距离是否恰好为 1（替换/插入/删除）。"""
    if a == b:
        return False
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if la == lb:
        return sum(1 for x, y in zip(a, b) if x != y) == 1
    if la > lb:
        a, b = b, a
        la, lb = lb, la
    i = j = 0
    skipped = False
    while i < la and j < lb:
        if a[i] == b[j]:
            i += 1
            j += 1
        elif skipped:
            return False
        else:
            skipped = True
            j += 1
    return True


def _exact_intervals(line: str, glossary_set: set[str], lengths: list[int]) -> list[tuple[int, int]]:
    """L1：标出文本中已精确命中的词表词区间，作为保护区间。"""
    hits: list[tuple[int, int]] = []
    n = len(line)
    for start in range(n):
        for length in lengths:
            end = start + length
            if end <= n and line[start:end] in glossary_set:
                hits.append((start, end))
    return hits


def _overlaps(start: int, end: int, intervals: list[tuple[int, int]]) -> bool:
    return any(start < e and end > s for s, e in intervals)


def suggest_corrections(
    text: str,
    glossary: list[str] | None = None,
    confusables: dict[str, set[str]] | None = None,
    line_scores: list[float] | None = None,
    score_threshold: float = DEFAULT_SCORE_THRESHOLD,
) -> tuple[list[dict], list[dict]]:
    """对识别文本给出纠错建议，返回 (changes, suspicious)，不修改原文。

    - L1：精确命中词表词只登记保护，不产生 change；
    - L2：首字相同、窗口长 3–6、与词表词编辑距离 = 1；
    - L3：替换一个形近字后命中词表词（用于首字不同或 L2 未覆盖的情况）；
    - L4：低置信度行且无可用建议时标记 suspicious。
    """
    words = glossary if glossary is not None else load_glossary()
    conf = confusables if confusables is not None else load_confusables()
    glossary_set = set(words)
    lengths = sorted({len(w) for w in words if MIN_WORD_LEN <= len(w) <= MAX_WORD_LEN})
    by_first: dict[str, list[str]] = {}
    for word in words:
        if MIN_WORD_LEN <= len(word) <= MAX_WORD_LEN:
            by_first.setdefault(word[0], []).append(word)

    changes: list[dict] = []
    suspicious: list[dict] = []
    for line_idx, line in enumerate((text or "").splitlines(), start=1):
        if not line:
            continue
        exact = _exact_intervals(line, glossary_set, lengths)
        candidates: dict[int, dict] = {}

        def offer(start: int, end: int, raw: str, suggest: str, rule: str,
                  basis: str, confidence: float) -> None:
            if _overlaps(start, end, exact):
                return
            cur = candidates.get(start)
            rank = (0 if rule == "L2" else 1, -confidence, -(end - start), end)
            if cur is None or rank < cur["_rank"]:
                candidates[start] = {
                    "_rank": rank, "line": line_idx, "start": start, "end": end,
                    "raw": raw, "suggest": suggest, "rule": rule,
                    "basis": basis, "confidence": confidence,
                }

        # L2：首字相同 + 编辑距离 1
        for i, ch in enumerate(line):
            for word in by_first.get(ch, ()):
                wl = len(word)
                for length in (wl - 1, wl, wl + 1):
                    if length < MIN_WORD_LEN or length > MAX_WORD_LEN:
                        continue
                    end = i + length
                    if end > len(line):
                        continue
                    window = line[i:end]
                    if window in glossary_set:
                        continue
                    # 末尾替换且下一字已是目标末字：多为插入字落在词末前，整窗替换会重复末字，跳过
                    if (length == wl and window[-1] != word[-1]
                            and end < len(line) and line[end] == word[-1]):
                        continue
                    # 少一字窗口且目标末字在其后隔一个插入字：补字会把插入字留在词中，跳过
                    if (length == wl - 1 and end + 1 < len(line)
                            and line[end] != word[-1] and line[end + 1] == word[-1]):
                        continue
                    if _distance_is_one(window, word):
                        offer(i, end, window, word, "L2",
                              f"词表邻词：{word}", L2_CONFIDENCE)

        # L3：替换一个形近字后命中词表词
        for i, ch in enumerate(line):
            alts = conf.get(ch)
            if not alts:
                continue
            for length in lengths:
                lo = max(0, i - length + 1)
                hi = min(i, len(line) - length)
                for start in range(lo, hi + 1):
                    end = start + length
                    window = line[start:end]
                    if window in glossary_set:
                        continue
                    rel = i - start
                    for alt in sorted(alts):
                        # 替换后与相邻字重复，多为插入字造成的假修复，跳过
                        if (i > 0 and line[i - 1] == alt) or (i + 1 < len(line) and line[i + 1] == alt):
                            continue
                        cand = window[:rel] + alt + window[rel + 1:]
                        if cand in glossary_set:
                            offer(start, end, window, cand, "L3",
                                  f"形近字：{ch}→{alt}；词表命中：{cand}",
                                  L3_CONFIDENCE)

        # 按起点贪心选取互不重叠的建议（同一位置已在 offer 中取最高优先级）
        selected: list[dict] = []
        last_end = -1
        for start in sorted(candidates):
            item = candidates[start]
            if start < last_end:
                continue
            item = {k: v for k, v in item.items() if k != "_rank"}
            selected.append(item)
            last_end = item["end"]
        changes.extend(selected)

        # L4：低置信度且该行没有可用建议时标记可疑
        if line_scores is not None and line_idx - 1 < len(line_scores) and not selected:
            score = float(line_scores[line_idx - 1])
            if score < score_threshold:
                suspicious.append({
                    "line": line_idx,
                    "score": round(score, 4),
                    "text": line.strip()[:80],
                })
    return changes, suspicious


def apply_changes(text: str, changes: list[dict]) -> str:
    """显式应用建议（仅供人工确认后的评测使用；默认流程不调用）。"""
    if not changes:
        return text
    lines = text.splitlines(keepends=True)
    by_line: dict[int, list[dict]] = {}
    for ch in changes:
        by_line.setdefault(int(ch["line"]), []).append(ch)
    for line_no, items in by_line.items():
        if line_no < 1 or line_no > len(lines):
            continue
        full = lines[line_no - 1]
        body = full.rstrip("\r\n")
        ending = full[len(body):]
        for ch in sorted(items, key=lambda x: int(x["start"]), reverse=True):
            start, end = int(ch["start"]), int(ch["end"])
            if start < 0 or end > len(body) or body[start:end] != ch["raw"]:
                continue
            body = body[:start] + ch["suggest"] + body[end:]
        lines[line_no - 1] = body + ending
    return "".join(lines)

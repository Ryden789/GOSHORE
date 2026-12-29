"""学习路径规划（功能 2.1）：纯算法，不依赖 AI，零成本可离线跑。

输入能力雷达（各模块正确率）与考试日期，输出未来 N 天「每天练什么、练多少」。

设计原则：
1. **弱项加权**：模块分额 = 真题常规占比 × 弱项系数；正确率越低分额越高。
   未练的模块按「中等偏上」优先级处理（1.25），避免因没数据被完全忽略。
2. **保持考试结构**：以真题模块占比为基准，弱项加权后归一化，避免计划失衡。
3. **颗粒度**：题量取 5 的整数倍，方便直接调用组卷接口。
4. **考点轮换**：若提供薄弱考点池，每天给主练模块轮换指定一个考点。
5. **考前倒排**：有考试日期则按剩余天数压缩计划，考前最后一天安排全真模考。
"""
from __future__ import annotations

from datetime import date, timedelta

# 真题各模块常规占比（国考 / 事业单位联考行测近似）
MODULE_WEIGHT = {
    "言语理解": 0.26,
    "判断推理": 0.26,
    "数量关系": 0.14,
    "资料分析": 0.20,
    "常识判断": 0.14,
}

DAILY_N_DEFAULT = 30
DAYS_DEFAULT = 14
SLOT = 5                 # 题量颗粒度：每天每个模块题量都是 5 的倍数
MIN_DAILY_N = 10


def _weak_multiplier(rate, n: int) -> float:
    """弱项系数：正确率越低系数越大；未练按 1.25（略高于平均）。"""
    if not n or rate is None:
        return 1.25
    # 正确率 1.0 → 0.6；0.6 → 1.0；0.0 → 1.6
    return max(0.6, min(1.6, 1.6 - float(rate)))


def _shares(radar: list[dict]) -> dict[str, float]:
    """各模块分额（已归一化，和为 1）。"""
    raw: dict[str, float] = {}
    for m, w in MODULE_WEIGHT.items():
        r = next((x for x in radar if x.get("module") == m), None)
        mult = _weak_multiplier((r or {}).get("rate"), (r or {}).get("n", 0))
        raw[m] = w * mult
    tot = sum(raw.values()) or 1.0
    return {m: v / tot for m, v in raw.items()}


def _allocate(shares: dict[str, float], slots: int, offset: int = 0) -> dict[str, int]:
    """最大余额法把 slots 个槽位分给各模块；offset 用于跨天轮换打破平局。"""
    if slots <= 0 or not shares:
        return {}
    raw = {m: shares[m] * slots for m in shares}
    base = {m: int(raw[m]) for m in raw}
    used = sum(base.values())
    order = sorted(raw, key=lambda m: (-(raw[m] - base[m]), -(shares[m]), m))
    i = 0
    while used < slots and order:
        m = order[(i + offset) % len(order)]
        base[m] += 1
        used += 1
        i += 1
    return {m: v for m, v in base.items() if v > 0}


def build_plan(radar: list[dict], exam_date: str | None = None,
               days: int = DAYS_DEFAULT, daily_n: int = DAILY_N_DEFAULT,
               start: date | None = None,
               kaodian_pool: dict[str, list[str]] | None = None) -> list[dict]:
    """生成学习计划。

    radar: [{module, rate, n}]（含综应维度；综应不参与客观题分配）
    exam_date: 'YYYY-MM-DD'，可选；提供则按考试倒排并压缩天数
    kaodian_pool: {module: [薄弱考点...]}，每天给主练模块轮换指定考点
    返回: [{day:'YYYY-MM-DD', module, n, kaodian, done:0}]，按天升序
    """
    start = start or date.today()
    exam = None
    if exam_date:
        try:
            exam = date.fromisoformat(exam_date)
        except (ValueError, TypeError):
            exam = None

    days = max(1, int(days))
    if exam and exam > start:
        days = max(7, min(days, (exam - start).days))

    daily_n = max(MIN_DAILY_N, int(daily_n))
    shares = _shares(radar)
    slots_total = max(1, round(daily_n / SLOT))

    pool = kaodian_pool or {}
    kd_idx: dict[str, int] = {}
    items: list[dict] = []

    for d in range(days):
        today = start + timedelta(days=d)
        day = today.isoformat()
        # 考前最后一天：全真模考（整卷按考试题量）
        if exam and (today + timedelta(days=1)) == exam:
            items.append({"day": day, "module": "模考", "n": daily_n,
                          "kaodian": "", "done": 0})
            continue
        alloc = _allocate(shares, slots_total, offset=d)
        # 主练模块 = 当天题量最多的模块，用于挂考点
        main_m = max(alloc, key=lambda m: alloc[m]) if alloc else ""
        for m in sorted(alloc, key=lambda x: list(MODULE_WEIGHT).index(x)):
            kd = ""
            ks = pool.get(m) or []
            if ks:
                kd = ks[kd_idx.get(m, 0) % len(ks)]
                kd_idx[m] = kd_idx.get(m, 0) + 1
            items.append({"day": day, "module": m, "n": alloc[m] * SLOT,
                          "kaodian": kd if m == main_m else "", "done": 0})
    return items


# ================================================================
# EXAM-P1-002：双考分钟预算排期（纯算法，不读写数据库）
# ================================================================

# 各模块单题默认用时（分钟）：没有个人样本时回落，也是题量换算的基准。
DEFAULT_MIN_PER_Q = {
    "政治理论": 0.5,
    "常识判断": 0.5,
    "言语理解": 0.9,
    "数量关系": 1.5,
    "判断推理": 1.0,
    "资料分析": 1.5,
}
BUDGET_MODULE_ORDER = ["政治理论", "常识判断", "言语理解", "数量关系",
                       "判断推理", "资料分析"]
BUDGET_SLOT = 5          # 常规题量颗粒度（个位数零散任务允许单独分配）


def template_shares(parts: list[tuple[str, int]], radar: list[dict]) -> dict[str, float]:
    """目标内模块分额：年度模板占比 × 弱项系数，再归一化。

    政治理论作为独立模块参与（与常识判断不合并、不重复计题位）。
    """
    radar_map = {str(r.get("module") or ""): r for r in (radar or [])}
    raw: dict[str, float] = {}
    for module, want in parts or []:
        m = str(module or "").strip()
        if not m:
            continue
        if m in raw:
            continue          # 同名模块只取一次，题位不重复
        r = radar_map.get(m) or {}
        mult = _weak_multiplier(r.get("rate"), int(r.get("n") or 0))
        raw[m] = max(1, int(want or 0)) * mult
    tot = sum(raw.values()) or 1.0
    return {m: v / tot for m, v in raw.items()}


def split_budget(daily_minutes: int, common_minutes: int,
                 targets: list[str], ratio: tuple[int, int] = (2, 1)
                 ) -> tuple[dict[str, int], int]:
    """扣除共通任务后，按主攻∶第二目标（默认 2∶1）分配剩余预算。"""
    total = max(0, int(daily_minutes or 0))
    common = max(0, int(common_minutes or 0))
    remaining = max(0, total - common)
    active = [str(t) for t in (targets or []) if str(t or "").strip()]
    if not active:
        return {}, remaining
    if len(active) == 1:
        return {active[0]: remaining}, remaining
    p = max(0, int(ratio[0])) if ratio else 2
    s = max(0, int(ratio[1])) if ratio and len(ratio) > 1 else 1
    if p + s <= 0:
        p, s = 2, 1
    prim = int(round(remaining * p / (p + s)))
    sec = remaining - prim
    return {active[0]: prim, active[1]: sec}, remaining


def module_minutes(shares: dict[str, float], budget: int,
                   min_per_q: dict[str, float] | None = None,
                   slot: int = BUDGET_SLOT) -> list[dict]:
    """把目标预算按分额折算成模块题块。

    - 常规题量按 `slot`（5 题）取整，余数用最大余额法补齐；
    - 预算不足以凑满一个整块时允许个位数零散题（如 3 题）；
    - 模块顺序固定，政治理论单列，不与其他模块共用题位。
    """
    b = max(0, int(budget or 0))
    if b <= 0 or not shares:
        return []
    per_q = min_per_q or DEFAULT_MIN_PER_Q
    order = [m for m in BUDGET_MODULE_ORDER if m in shares] + \
            [m for m in shares if m not in BUDGET_MODULE_ORDER]
    raw = {m: shares[m] * b for m in shares}
    alloc: dict[str, int] = {}
    for m in order:
        pq = float(per_q.get(m) or 1.0)
        unit = max(1.0, slot * pq)
        if raw[m] >= unit:
            alloc[m] = int(raw[m] // unit) * slot
        elif raw[m] >= pq:
            alloc[m] = max(1, int(raw[m] // pq))       # 个位数零散题
        else:
            alloc[m] = 0
    used = sum(alloc.values())
    # 余下分钟按「剩余最大」补 1 题，直到不再增加或达到预算
    guard = 0
    while guard < 50:
        guard += 1
        changed = False
        for m in sorted(order, key=lambda x: (-(raw[x] - alloc[x] * float(per_q.get(x) or 1.0)), x)):
            pq = float(per_q.get(m) or 1.0)
            cur_min = alloc[m] * pq
            step = 1 if alloc[m] < slot else slot
            if cur_min + step * pq <= raw[m] + 0.01 or (cur_min + step * pq <= b and alloc[m] == 0):
                alloc[m] += step
                used += step
                changed = True
                break
        if not changed:
            break
    out = []
    for m in order:
        q = alloc.get(m, 0)
        if q <= 0:
            continue
        pq = float(per_q.get(m) or 1.0)
        mins = max(1, int(round(q * pq)))
        if mins > b:
            q = max(1, int(b // pq)) if pq > 0 else 1
            mins = min(b, max(1, int(round(q * pq))))
        if q <= 0 or mins <= 0:
            continue
        out.append({"module": m, "n": q, "minutes": mins,
                    "per_q": pq, "share": round(shares[m], 4)})
    return out


def schedule_target(candidates: list[dict], budget: int) -> dict:
    """在目标预算内按优先级排入候选任务。

    - 完整材料组（相同非空 `material_group`）原子化：要么整组排入，要么整组顺延；
    - 单题/单任务预算不足时顺延并说明缺口；
    - 返回 scheduled / deferred / remaining / gap。
    """
    b = max(0, int(budget or 0))
    left = b
    items = sorted(
        [dict(c) for c in (candidates or []) if int(c.get("minutes") or 0) > 0],
        key=lambda c: (int(c.get("priority") or 0), str(c.get("module") or ""),
                       str(c.get("task_id") or c.get("title") or "")))
    groups: dict[str, list[dict]] = {}
    singles: list[dict] = []
    for c in items:
        g = str(c.get("material_group") or "").strip()
        if g:
            groups.setdefault(g, []).append(c)
        else:
            singles.append(c)
    units: list[tuple[int, str, list[dict]]] = []
    for g, members in groups.items():
        mins = sum(int(m["minutes"]) for m in members)
        pri = min(int(m.get("priority") or 0) for m in members)
        units.append((pri, "group:" + g, members))
    for c in singles:
        units.append((int(c.get("priority") or 0), "single:" + str(c.get("task_id") or c.get("module")), [c]))
    units.sort(key=lambda u: (u[0], u[1]))

    scheduled: list[dict] = []
    deferred: list[dict] = []
    for _, _, members in units:
        mins = sum(int(m["minutes"]) for m in members)
        is_group = len(members) > 1 or bool(members[0].get("material_group"))
        if mins <= left:
            scheduled.extend(members)
            left -= mins
        else:
            reason = (f"材料组需 {mins} 分钟，剩余 {left} 分钟，整体顺延"
                      if is_group else
                      f"{members[0].get('module') or '任务'}需 {mins} 分钟，剩余 {left} 分钟，顺延")
            for m in members:
                d = dict(m)
                d["defer_reason"] = reason
                d["needed_minutes"] = mins
                d["left_minutes"] = left
                deferred.append(d)
    gap = None
    if left > 0:
        gap = {"minutes": left, "reason": "题源不足或预算未用尽"}
    return {"scheduled": scheduled, "deferred": deferred,
            "remaining": left, "gap": gap}


def build_budget_plan(start: date, days: int, daily_minutes: int,
                      targets: list[str], common_tasks: list[dict],
                      candidates_by_target: dict[str, list[dict]],
                      ratio: tuple[int, int] = (2, 1),
                      exam_dates: dict[str, str] | None = None,
                      mock_minutes: int = 120,
                      mock_enabled: bool = False) -> dict:
    """双考多日分钟预算排期（纯函数）。

    返回 {tasks, days, deferred, gaps, conflicts}：
    - `common_tasks` 每项可带 `day`（默认首日），优先排入并从总预算扣除；
    - 每日剩余预算按比例分给各目标，各目标独立排入候选题；
    - 模考需连续时间（>= mock_minutes 才排）；考前一天优先复盘；两考同天模考冲突时
      只排主攻一场，并给出冲突选项。
    """
    horizon = max(1, int(days))
    exam_dates = exam_dates or {}
    active_targets = [t for t in (targets or []) if str(t or "").strip()]
    common_by_day: dict[str, list[dict]] = {}
    for c in common_tasks or []:
        d = str(c.get("day") or "")
        if not d:
            d = (start + timedelta(days=0)).isoformat()
        common_by_day.setdefault(d, []).append(dict(c))

    tasks: list[dict] = []
    day_summaries: list[dict] = []
    all_deferred: list[dict] = []
    all_gaps: list[dict] = []
    conflicts: list[dict] = []
    pending_common: list[dict] = []

    for d in range(horizon):
        today = start + timedelta(days=d)
        day = today.isoformat()
        budget = max(0, int(daily_minutes or 0))
        day_tasks: list[dict] = []
        day_gaps: list[dict] = []
        day_deferred: list[dict] = []

        # 1) 到期复习/共通任务优先（含前一天顺延的）
        commons = pending_common + common_by_day.get(day, [])
        pending_common = []
        common_minutes = 0
        for c in commons:
            mins = int(c.get("minutes") or 0)
            if mins <= 0:
                continue
            if common_minutes + mins <= budget:
                common_minutes += mins
                t = dict(c)
                t["day"] = day
                t["common"] = True
                t.setdefault("targets", list(active_targets))
                t.setdefault("target_key", "common")
                t.setdefault("kind", "review")
                day_tasks.append(t)
            else:
                reason = "预算不足，仍有待复习"
                if common_minutes + mins > budget:
                    pending_common.append(c)
                    all_deferred.append({**c, "day": day, "defer_reason": reason})
                    day_deferred.append({"module": c.get("module"), "minutes": mins,
                                         "reason": reason})

        remaining_budget = max(0, budget - common_minutes)
        # 2) 模考/考前复盘（按目标考试日期）
        mock_days: list[tuple[str, str]] = []
        for tg in active_targets:
            ed = str(exam_dates.get(tg) or "")
            if not ed:
                continue
            try:
                exam = date.fromisoformat(ed)
            except ValueError:
                continue
            if today + timedelta(days=1) == exam:
                # 考前一天优先复盘；只有用户启用且预算足够连续时段才开整卷
                mock_days.append((tg, "eve"))
            elif today == exam:
                mock_days.append((tg, "exam"))
        if mock_days:
            if len(mock_days) > 1:
                conflicts.append({
                    "day": day,
                    "targets": [x[0] for x in mock_days],
                    "options": ["keep_primary", "keep_secondary", "reschedule_secondary"],
                    "message": "两场考试临近，模考时段冲突：可保留主攻一场，或为第二目标另选时段",
                })
            keep_tg = mock_days[0][0]
            for tg, kind in mock_days:
                if kind == "eve":
                    t = {"day": day, "module": "复盘", "n": 0, "minutes": 0,
                         "targets": [tg], "target_key": tg, "common": False,
                         "kind": "review_priority", "purpose": "考前复盘",
                         "kaodian": "", "priority": 0}
                    day_tasks.append(t)
                if tg != keep_tg:
                    continue
                if not mock_enabled:
                    day_gaps.append({"target": tg, "minutes": mock_minutes,
                                     "reason": "考前未启用整卷模考，按复盘与常规训练安排"})
                    continue
                if remaining_budget >= mock_minutes:
                    remaining_budget -= mock_minutes
                    day_tasks.append({
                        "day": day, "module": "模考", "n": 0,
                        "minutes": mock_minutes, "targets": [tg],
                        "target_key": tg, "common": False, "kind": "mock",
                        "purpose": "全真模考", "kaodian": "", "priority": 0,
                        "consecutive": True,
                    })
                else:
                    day_gaps.append({"target": tg, "minutes": mock_minutes,
                                     "reason": f"模考需连续 {mock_minutes} 分钟，当日剩余 {remaining_budget} 分钟"})

        # 3) 剩余预算按主攻∶第二目标分配
        alloc, _ = split_budget(remaining_budget, 0, active_targets, ratio)
        coverage = {tg: common_minutes for tg in active_targets}
        for tg in active_targets:
            tbudget = int(alloc.get(tg, 0))
            if tbudget <= 0:
                continue
            cands = []
            for c in candidates_by_target.get(tg, []) or []:
                cc = dict(c)
                cc.setdefault("target_key", tg)
                cc.setdefault("targets", [tg])
                cc["day"] = day
                cands.append(cc)
            res = schedule_target(cands, tbudget)
            for t in res["scheduled"]:
                day_tasks.append(t)
                coverage[tg] += int(t.get("minutes") or 0)
            for dft in res["deferred"]:
                all_deferred.append({**dft, "day": day, "target": tg})
                day_deferred.append({"target": tg, "module": dft.get("module"),
                                     "minutes": dft.get("minutes"),
                                     "reason": dft.get("defer_reason")})
            if res["gap"]:
                g = {**res["gap"], "target": tg}
                day_gaps.append(g)
                all_gaps.append({**g, "day": day})

        total_cov = (sum(coverage.values()) - common_minutes * max(0, len(active_targets) - 1)
                     if active_targets else 0)
        day_summaries.append({
            "day": day,
            "budget": budget,
            "common_minutes": common_minutes,
            "allocations": alloc,
            "coverage": {**coverage, "total": total_cov},
            "tasks": day_tasks,
            "deferred": day_deferred,
            "gaps": day_gaps,
        })
        tasks.extend(day_tasks)

    return {"tasks": tasks, "days": day_summaries,
            "deferred": all_deferred, "gaps": all_gaps,
            "conflicts": conflicts}

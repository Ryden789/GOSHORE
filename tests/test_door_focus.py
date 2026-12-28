"""每日一题可选热身 + 操作速记条关闭焦点回归。

设计调整（docs/02-设计/双端页面优化设计.md）：
- 每日一题改为可选热身，不再拦截练习/复习/资料页；
- 首页保留「抽今日一题」与「今天跳过」；
- 操作速记条移到首次进入答题场景时出现，关闭按钮改原生 button 并恢复焦点。

- 静态契约：``tools/check_door_focus.mjs`` —— 这里直接跑它；
- 浏览器实测由 ``scripts/e2e_mobile.py`` 的「WARMUP-OPT」「HINT-FOCUS」断言守着。
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from tests.jsutil import fn_src

ROOT = Path(__file__).resolve().parent.parent
M_JS = ROOT / "static" / "m" / "m.js"
E2E = ROOT / "scripts" / "e2e_mobile.py"
CHECKER = ROOT / "tools" / "check_door_focus.mjs"


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8").replace("\r\n", "\n")


def test_door_focus_checker_runs_green(node_exe):
    p = subprocess.run([node_exe, str(CHECKER)], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=120)
    assert p.returncode == 0, (p.stdout or "") + (p.stderr or "")
    assert "全通过" in (p.stdout or "")


def test_daily_warmup_is_optional():
    """未完成每日一题不再拦截学习页面，也不再保留拦截弹窗与受限路由集合。"""
    src = _read(M_JS)
    assert "DAILY_LOCKED" not in src
    assert "dailyDoorPrompt" not in src
    route = fn_src(src, "route")
    assert "DAILY_DONE === false" not in route
    assert 'location.hash = "#/home"' not in route


def test_daily_warmup_has_start_and_skip():
    """首页保留抽题入口与跳过入口，抽题仍走现有接口与结算流程。"""
    src = _read(M_JS)
    summary = fn_src(src, "renderLearningSummary")
    assert 'id="dailyGo"' in summary
    assert 'id="dailySkip"' in summary
    assert 'api("/api/paper", { n: 1 })' in summary
    assert 'runPaper(r.ids, { title: "每日一题", daily: true })' in summary
    assert 'Pref.set("dskip", todayStr())' in src


def test_hint_bar_moves_to_answer_scene():
    """速记条不再开机即挂载，进入答题场景时才出现，关闭后恢复焦点。"""
    src = _read(M_JS)
    assert "  mountHintBar();\n  // N2 学习提醒" not in src
    hint = fn_src(src, "mountHintBar")
    assert 'type="button" class="hint-close" id="hintClose" aria-label="关闭操作速记"' in hint
    assert 'Pref.set("hintseen", todayStr())' in hint
    assert "opener.isConnected" in hint
    assert 'const v = document.getElementById("view");' in hint
    assert "v.tabIndex = -1;" in hint
    clear = fn_src(src, "clearHintBar")
    assert 'document.querySelector(".hint-bar")' in clear
    assert 'classList.remove("hint-on")' in clear
    route = fn_src(src, "route")
    assert "clearHintBar();" in route


def test_e2e_keeps_warmup_and_hint_assertions():
    src = _read(E2E)
    assert "WARMUP-OPT" in src
    assert "HINT-FOCUS" in src
    assert "dailySkip" in src

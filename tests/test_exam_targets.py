"""EXAM-P0 第一批：双目标目录、卷目筛选、政治理论拆分与版本化模板。"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app import config, db, exam_targets
from app.main import app

# ---------------- 纯逻辑：目标目录与模板 ----------------

def test_targets_default_legacy_shiye_c():
    t = exam_targets.normalize_targets(None)
    assert t["primary"] == "shiye_c"
    assert t["secondary"] == ""
    assert t["papers"] == {"shiye_c": "c"}
    assert t["years"]["shiye_c"] == "2026"


def test_targets_normalize_dual_and_invalid():
    raw = {
        "primary": "guokao", "secondary": "neimenggu",
        "papers": {"guokao": "bad", "neimenggu": "league", "extra": "x"},
        "years": {"guokao": "2027", "neimenggu": "bad", "extra": "2020"},
    }
    t = exam_targets.normalize_targets(raw)
    assert t["primary"] == "guokao" and t["secondary"] == "neimenggu"
    assert t["papers"] == {"guokao": "city", "neimenggu": "league"}
    assert t["years"] == {"guokao": "2027", "neimenggu": "2026"}
    # 第二目标与主攻相同 → 丢弃
    same = exam_targets.normalize_targets({"primary": "guokao", "secondary": "guokao"})
    assert same["secondary"] == ""
    # 非法主攻 → 回落事业单位 C 类
    bad = exam_targets.normalize_targets({"primary": "nope"})
    assert bad["primary"] == "shiye_c"


def test_classify_national_inner_mongolia_still_guokao():
    national = exam_targets.classify_exam(
        "2026年国家公务员录用考试《行测》题（内蒙古考区·副省级网友回忆版）", 135)
    assert national["target"] == "guokao"
    assert national["paper"] == "provincial"
    assert national["year"] == "2026"
    local = exam_targets.classify_exam(
        "2026年内蒙古公务员录用考试《行测》题（网友回忆版）", 120)
    assert local["target"] == "neimenggu"
    assert local["paper"] == "" and local["paper_name"] == "行测共用"
    local_sl = exam_targets.classify_exam(
        "2026年内蒙古公务员录用考试《申论》题（旗县以下）", 120)
    assert local_sl["target"] == "neimenggu" and local_sl["paper"] == "county"
    ai = exam_targets.classify_exam("AI模拟·常识判断", 16)
    assert ai["target"] == "other" and ai["status"] == "原创模拟"


def test_template_ratios_match_design():
    expected = {
        ("guokao", "provincial", "2026"): {"政治理论": 20, "常识判断": 15, "言语理解": 30,
                                          "数量关系": 15, "判断推理": 35, "资料分析": 20},
        ("guokao", "city", "2026"): {"政治理论": 20, "常识判断": 15, "言语理解": 30,
                                     "数量关系": 10, "判断推理": 35, "资料分析": 20},
        ("guokao", "enforcement", "2026"): {"政治理论": 20, "常识判断": 15, "言语理解": 30,
                                            "数量关系": 10, "判断推理": 35, "资料分析": 20},
        ("neimenggu", "county", "2026"): {"政治理论": 14, "常识判断": 14, "言语理解": 35,
                                          "数量关系": 10, "判断推理": 32, "资料分析": 15},
        ("neimenggu", "league", "2025"): {"政治理论": 15, "常识判断": 15, "言语理解": 35,
                                          "数量关系": 10, "判断推理": 35, "资料分析": 15},
    }
    for (target, paper, year), parts in expected.items():
        cfg = exam_targets.template_for(target, paper, year)
        assert cfg["ok"] is True and cfg["verified"] is True
        assert dict(cfg["parts"]) == parts
    # 国考目标年度 2027 题量待公布：回落 2026 配比并明确提示
    fallback = exam_targets.template_for("guokao", "city", "2027")
    assert fallback["ok"] is True
    assert fallback["verified"] is False
    assert fallback["year"] == "2026"
    assert "2027" in fallback["note"] and "待公布" in fallback["note"]
    assert "unverified" in fallback and fallback["unverified"]
    # 拓展联考无匹配规则 → 规则待核对
    other = exam_targets.template_for("other", "general", "")
    assert other["ok"] is False and "规则待核对" in other["error"]


def test_matches_filters_and_aliases():
    metas = [
        exam_targets.classify_exam("2026年国家公务员录用考试《行测》题（地市级网友回忆版）", 130),
        exam_targets.classify_exam("2026年内蒙古公务员录用考试《行测》题（网友回忆版）", 120),
        exam_targets.classify_exam("2026年浙江省公务员录用考试《行测》题（A类）", 120),
    ]
    assert [m["exam"] for m in metas if exam_targets.matches_filters(m, q="区考")] == [metas[1]["exam"]]
    assert [m["exam"] for m in metas if exam_targets.matches_filters(m, q="省考")] == [
        metas[1]["exam"], metas[2]["exam"]]
    assert [m["exam"] for m in metas if exam_targets.matches_filters(m, q="国考 内蒙古")] == [
        metas[0]["exam"]]
    assert [m["exam"] for m in metas if exam_targets.matches_filters(
        m, target="guokao", year="2026", paper="city")] == [metas[0]["exam"]]
    # 内蒙古行测按年度共享：按旗县以下筛选也能看到行测卷
    assert [m["exam"] for m in metas if exam_targets.matches_filters(
        m, target="neimenggu", paper="county")] == [metas[1]["exam"]]


# ---------------- 临时库夹具 ----------------

def _insert(conn, rows):
    for i, d in enumerate(rows, 1):
        conn.execute(
            """INSERT INTO documents
               (id,path,kind,title,module,daclass,region,year,kaodian,data,search_text,exam)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (d.get("id", i), f"p{d.get('id', i)}", d.get("kind", "真题"),
             d.get("title", f"题{d.get('id', i)}"), d.get("module", ""),
             d.get("daclass", ""), d.get("region", ""), d.get("year", ""),
             d.get("kaodian", ""), json.dumps(d.get("data", {}), ensure_ascii=False),
             d.get("search_text", d.get("title", "")), d.get("exam", "")),
        )


def _exam_docs(start_id: int, exam: str, *, n: int = 16,
               political: int = 0, common: int = 0, year: str = "2026"):
    """造一套卷：前 political 条政治理论、再 common 条常识，其余判断推理。"""
    rows = []
    i = start_id
    for j in range(1, political + 1):
        rows.append({"id": i, "exam": exam, "year": year, "title": f"{exam}-政治{j}",
                     "module": "常识判断", "kaodian": "政治理论 / 新思想",
                     "data": {"src": "01-政治理论", "no": j}})
        i += 1
    for j in range(1, common + 1):
        rows.append({"id": i, "exam": exam, "year": year, "title": f"{exam}-常识{j}",
                     "module": "常识判断", "kaodian": "常识判断 / 法律",
                     "data": {"src": "02-常识判断", "no": j}})
        i += 1
    while len(rows) < n:
        j = len(rows) + 1
        rows.append({"id": i, "exam": exam, "year": year, "title": f"{exam}-判断{j}",
                     "module": "判断推理", "kaodian": "判断推理 / 图形推理",
                     "data": {"no": j}})
        i += 1
    return rows


@pytest.fixture()
def seeded(temp_db):
    conn = temp_db.connect()
    docs = []
    docs += _exam_docs(1, "2026年国家公务员录用考试《行测》题（地市级网友回忆版）",
                       n=24, political=5, common=3)
    docs += _exam_docs(25, "2026年国家公务员录用考试《行测》题（副省级网友回忆版）", n=16)
    docs += _exam_docs(41, "2026年内蒙古公务员录用考试《行测》题（网友回忆版）", n=16)
    docs += _exam_docs(57, "2025年内蒙古公务员录用考试《行测》题（网友回忆版）",
                       n=16, year="2025")
    docs += _exam_docs(73, "2026年浙江省公务员录用考试《行测》题（A类）", n=16)
    docs += _exam_docs(89, "AI模拟·常识判断", n=16)
    _insert(conn, docs)
    conn.commit()
    conn.close()
    return temp_db


@pytest.fixture()
def client(tmp_path, monkeypatch, seeded):
    monkeypatch.setattr(config, "SETTINGS_PATH", tmp_path / "settings.json")
    import app.main as main_mod
    monkeypatch.setattr(main_mod, "SETTINGS_PATH", tmp_path / "settings.json")
    with TestClient(app) as c:
        yield c


# ---------------- DB：政治理论拆分 ----------------

def test_political_theory_split_counts_and_pools(seeded):
    f = seeded.facets()
    assert "政治理论" in f["modules"] and "常识判断" in f["modules"]
    assert f["module_counts"]["政治理论"] == 5
    # 常识判断只统计 02-常识判断 / 无 src 的常识题，不含政治理论
    assert f["module_counts"]["常识判断"] == 3
    summary = {m["module"]: m["c"] for m in seeded.library_summary()["modules"]}
    assert summary["政治理论"] == 5 and summary["常识判断"] == 3

    # 自适应 / 随机 / 顺序池按有效模块过滤，不串模块
    pol_pool = seeded.adaptive_pool("政治理论")
    assert len(pol_pool) == 5
    assert all(pid <= 24 for pid, _ in pol_pool)
    common_pool = seeded.adaptive_pool("常识判断")
    assert len(common_pool) == 3
    assert all(6 <= pid <= 8 for pid, _ in common_pool)
    assert seeded.count_paper_pool("政治理论") == 5
    assert seeded.count_paper_pool("常识判断") == 3
    pol_ids = seeded.random_paper("政治理论", n=5)
    assert len(pol_ids) == 5 and set(pol_ids) <= set(range(1, 6))
    seq_ids = seeded.sequential_paper("政治理论", n=10)
    assert seq_ids == sorted(seq_ids) and len(seq_ids) == 5

    # 统计：作答政治理论题后归入政治理论，不混入常识判断
    conn = seeded.connect()
    for did in (1, 2, 3):
        conn.execute(
            "INSERT INTO answers(doc_id, selected, correct, ms, created_at) VALUES(?, 'A', 1, 1000, ?)",
            (did, 1.0))
    conn.commit()
    conn.close()
    st = seeded.stats_overview()
    mods = {m["module"]: m for m in st["module_stats"]}
    assert "政治理论" in mods and "常识判断" not in mods


def test_exam_paper_order_political_before_common(seeded):
    exam = "2026年国家公务员录用考试《行测》题（地市级网友回忆版）"
    ids = seeded.exam_paper_ids(exam)
    assert ids[:5] == [1, 2, 3, 4, 5]      # 政治理论 5 题在前
    assert ids[5:8] == [6, 7, 8]           # 常识判断 3 题随后


# ---------------- DB：卷目与模板 ----------------

def test_list_exams_filters_before_limit_and_metadata(seeded):
    res = seeded.list_exams_filtered(limit=1, target="guokao", year="2026")
    assert res["total"] == 2 and len(res["items"]) == 1   # 先筛选后截断
    res_city = seeded.list_exams_filtered(target="guokao", year="2026", paper="city")
    assert res_city["total"] == 1
    item = res_city["items"][0]
    assert "地市级" in item["exam"]
    assert item["target"] == "guokao" and item["paper"] == "city"
    assert item["year"] == "2026" and item["status"] in ("回忆版", "待核完整性", "残卷")
    assert item["expected"] == 130 and item["origin"] == "paper"

    # 搜索别名：区考 → 内蒙古；省考 → 内蒙古/浙江；国考 + 内蒙古 → 国考
    qz = seeded.list_exams_filtered(q="区考")
    assert qz["total"] == 2 and all(i["target"] == "neimenggu" for i in qz["items"])
    sk = seeded.list_exams_filtered(q="省考")
    assert sk["total"] == 3
    gk = seeded.list_exams_filtered(q="国考 内蒙古")
    assert gk["total"] == 2 and all(i["target"] == "guokao" for i in gk["items"])
    # 内蒙古行测按年度共享：旗县以下筛选包含行测卷
    nm = seeded.list_exams_filtered(target="neimenggu", paper="county")
    assert nm["total"] == 2


def test_template_paper_target_political_split_and_lack(seeded):
    res = seeded.template_paper(target="guokao", paper="city", year="2026")
    assert res["ok"] is True
    parts = {p["module"]: p for p in res["parts"]}
    assert parts["政治理论"]["avail"] == 5
    assert parts["常识判断"]["avail"] == 3      # 不含政治理论
    assert parts["政治理论"]["want"] == 20
    assert any("政治理论（需20/有5）" == x for x in res["lack"])
    assert res["origin"] == "mock"
    assert res["target"] == "guokao" and res["paper"] == "city"
    assert res["verified"] is True
    assert len(res["ids"]) == len(set(res["ids"])) == sum(p["planned"] for p in res["parts"])
    assert res["minutes"] < 120                  # 等比缩减

    # 目标年度 2027 未核定题量：回落 2026 配比并提示待公布
    fallback = seeded.template_paper(target="guokao", paper="city", year="2027")
    assert fallback["ok"] is True and fallback["verified"] is False
    assert "待公布" in fallback["note"] and fallback["year"] == "2026"

    # 无目标卷源（如 2026 国考行政执法未导入）→ 明确缺口而不是乱补
    empty = seeded.template_paper(target="guokao", paper="enforcement", year="2026")
    assert empty["ok"] is False
    assert any("政治理论（题库暂无）" == x for x in empty["lack"])
    assert empty["parts"] and empty["ids"] == []

    # 兼容旧 key：guokao 已升级为 2026 副省级六模块（含政治理论）
    legacy = seeded.template_paper(key="guokao")
    assert legacy["ok"] is True
    assert "政治理论" in {p["module"] for p in legacy["parts"]}


def test_template_paper_sample_like_no_political(src=None):
    """示例库式数据（无 data.src）时政治理论可用量为 0，缺口如实标注。"""
    # 独立临时库（不污染 seeded）
    import tempfile
    from pathlib import Path

    from app import db as dbmod
    with tempfile.TemporaryDirectory() as td:
        old_db, old_c, old_u, old_m = (dbmod.DB_PATH, dbmod.CONTENT_DB_PATH,
                                       dbmod.USER_DB_PATH, dbmod.IS_MOBILE)
        try:
            dbmod.DB_PATH = Path(td) / "goshor.db"
            dbmod.CONTENT_DB_PATH = Path(td) / "content.db"
            dbmod.USER_DB_PATH = Path(td) / "user.db"
            dbmod.IS_MOBILE = False
            conn = dbmod.connect()
            dbmod.init_db(conn)
            _insert(conn, [
                {"id": 1, "exam": "2026年国家公务员录用考试《行测》题（地市级网友回忆版）",
                 "title": "常识1", "module": "常识判断", "data": {"no": 1}},
                {"id": 2, "exam": "2026年国家公务员录用考试《行测》题（地市级网友回忆版）",
                 "title": "常识2", "module": "常识判断", "data": {"no": 2}},
            ])
            conn.commit()
            conn.close()
            res = dbmod.template_paper(target="guokao", paper="city", year="2026")
            parts = {p["module"]: p for p in res["parts"]}
            assert parts["政治理论"]["avail"] == 0
            assert parts["常识判断"]["avail"] == 2
            assert any(x == "政治理论（题库暂无）" for x in res["lack"])
        finally:
            dbmod.DB_PATH, dbmod.CONTENT_DB_PATH = old_db, old_c
            dbmod.USER_DB_PATH, dbmod.IS_MOBILE = old_u, old_m


# ---------------- API：设置 / 目录 / 模板 / 移动端同构 ----------------

def test_settings_exam_targets_roundtrip_and_legacy(client):
    s = client.get("/api/settings").json()
    assert s["exam_targets"]["primary"] == "shiye_c"
    assert s["exam_targets"]["papers"]["shiye_c"] == "c"

    r = client.post("/api/settings", json={"exam_targets": {
        "primary": "guokao", "secondary": "neimenggu",
        "papers": {"guokao": "city", "neimenggu": "county"},
        "years": {"guokao": "2027", "neimenggu": "2026"},
    }})
    assert r.status_code == 200
    cur = client.get("/api/settings").json()["exam_targets"]
    assert cur["primary"] == "guokao" and cur["secondary"] == "neimenggu"
    assert cur["papers"] == {"guokao": "city", "neimenggu": "county"}
    assert cur["years"] == {"guokao": "2027", "neimenggu": "2026"}
    # 局部更新其他设置不丢目标
    client.post("/api/settings", json={"deepseek_model": "deepseek-chat"})
    assert client.get("/api/settings").json()["exam_targets"]["primary"] == "guokao"
    # 非法目标不落盘、不破坏已有值
    client.post("/api/settings", json={"exam_targets": "bad"})
    assert client.get("/api/settings").json()["exam_targets"]["primary"] == "guokao"


def test_api_exams_catalog_template_and_paper(client):
    cat = client.get("/api/exam-targets").json()
    assert cat["catalog"]["targets"] and cat["current"]["primary"] == "shiye_c"

    r = client.get("/api/exams", params={"target": "guokao", "year": "2026", "paper": "city"}).json()
    assert r["total"] == 1 and len(r["items"]) == 1
    item = r["items"][0]
    assert item["paper"] == "city" and item["year"] == "2026"
    assert item["status"] and item["expected"] == 130

    # 搜索别名由服务端处理
    r2 = client.get("/api/exams", params={"q": "区考"}).json()
    assert r2["total"] == 2 and all(i["target"] == "neimenggu" for i in r2["items"])
    # limit 截断发生在筛选之后
    r3 = client.get("/api/exams", params={"target": "guokao", "year": "2026", "limit": 1}).json()
    assert r3["total"] == 2 and len(r3["items"]) == 1

    # 原卷：返回来源与年度/卷别
    exam = item["exam"]
    ep = client.post("/api/exam-paper", json={"exam": exam}).json()
    assert ep["origin"] == "paper" and ep["year"] == "2026" and ep["paper"] == "city"
    assert ep["minutes"] == 120 and len(ep["ids"]) == 24
    assert ep["ids"][:5] == [1, 2, 3, 4, 5]

    # 模板：按目标/卷别/年度，返回模拟组卷来源与缺口
    tpl = client.post("/api/exam-template", json={
        "target": "guokao", "paper": "city", "year": "2026"}).json()
    assert tpl["ok"] is True and tpl["origin"] == "mock"
    assert any(p["module"] == "政治理论" and p["avail"] == 5 for p in tpl["parts"])
    assert tpl["lack"]
    # 兼容旧 key
    legacy = client.post("/api/exam-template", json={"key": "shiye_c"}).json()
    assert legacy["ok"] is True and legacy["name"] == "事业单位C类职测"

    # 组卷接口支持目标范围，政治理论不串常识
    adaptive = client.post("/api/paper/adaptive", json={
        "module": "政治理论", "n": 5, "target": "guokao", "paper": "city"}).json()
    assert sorted(adaptive["ids"]) == [1, 2, 3, 4, 5]


def test_mobile_server_parity_source():
    """安卓独立版必须同构接入目标目录、模板、筛选参数与设置白名单。"""
    from pathlib import Path
    src = Path(__file__).resolve().parent.parent.joinpath(
        "android", "app", "src", "main", "python", "goshor_server.py").read_text(
        encoding="utf-8")
    assert 'elif path == "/api/exam-targets":' in src
    assert 'elif path == "/api/exam-template":' in src
    assert "db.list_exams_filtered(" in src
    assert "config.exam_targets_patch(b)" in src
    assert '"exam_targets": exam_targets.default_targets()' in src
    # 移动 POST /api/settings 分支必须复用 exam_targets_patch（两端同口径）
    first = src.index('elif path == "/api/settings"')
    post = src.index('elif path == "/api/settings"', first + 1)
    block = src[post:post + 2500]
    assert "exam_targets_patch(b)" in block


# ---------------- 静态题库查询缓存（切页提速） ----------------

def test_static_query_cache_hit_and_invalidation(seeded):
    """facets/考点树命中缓存且返回副本；题库写入后按文件签名自动失效。"""
    f1 = seeded.facets()
    assert "政治理论" in f1["modules"] and "常识判断" in f1["modules"]
    f2 = seeded.facets()
    assert f2 == f1
    f2["modules"].append("脏数据")          # 调用方改返回值不影响缓存
    assert "脏数据" not in seeded.facets()["modules"]

    t1 = seeded.kaodian_tree("判断推理")
    t2 = seeded.kaodian_tree("判断推理")
    assert t1 == t2
    kl = seeded.kaodian_list()
    assert any(x["module"] == "政治理论" for x in kl)

    conn = seeded.connect()
    conn.execute(
        "INSERT INTO documents(path,kind,qid,title,module,data) VALUES(?,?,?,?,?,?)",
        ("zz/new-mod.md", "真题", "zz-1", "新模块题", "新模块", '{"src":""}'))
    conn.commit()
    conn.close()
    f3 = seeded.facets()
    assert "新模块" in f3["modules"]

    seeded.clear_static_query_cache()
    assert "政治理论" in seeded.facets()["modules"]


def test_static_query_cache_skips_recompute(seeded, monkeypatch):
    """缓存命中时不再重算（切页不再触发整表扫描）。"""
    seeded.facets()
    seeded.kaodian_tree("判断推理")

    def boom():
        raise AssertionError("缓存命中时不应重算")

    monkeypatch.setattr(seeded, "_compute_facets", boom)
    assert "政治理论" in seeded.facets()["modules"]
    monkeypatch.setattr(seeded, "_static_cached", seeded._static_cached)
    assert seeded.kaodian_tree("判断推理") == seeded.kaodian_tree("判断推理")

# ---------------- 第二轮性能修复（组卷/开卷/统计） ----------------

def test_random_paper_oversized_material_does_not_crash(seeded):
    """资料分析整篇抽取超过 n 时不得用负数 LIMIT 把整库题都取回来。"""
    conn = seeded.connect()
    for j in range(6):
        conn.execute(
            "INSERT INTO documents(path,kind,qid,title,module,kaodian,material_fp,data) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (f"mat/{j}.md", "真题", f"mat-{j}", f"资料{j}", "资料分析",
             "资料分析 / 基期量", "fp-big", json.dumps({"no": j + 1})))
    conn.commit()
    conn.close()
    ids = seeded.random_paper("", "", 5)
    assert len(ids) == 5 and len(set(ids)) == 5


def test_module_where_matches_effective_module(seeded):
    """索引友好的 _module_where 与原 _eff_module_sql=? 等价。"""
    conn = seeded.connect()
    try:
        for mod in ("政治理论", "常识判断", "判断推理"):
            frag, args = seeded._module_where(mod)
            got = conn.execute(
                f"SELECT id FROM documents WHERE kind='真题' AND {frag} ORDER BY id",
                tuple(args)).fetchall()
            want = conn.execute(
                f"SELECT id FROM documents WHERE kind='真题' AND "
                f"{seeded._eff_module_sql()}=? ORDER BY id", (mod,)).fetchall()
            assert [r["id"] for r in got] == [r["id"] for r in want]
    finally:
        conn.close()


def test_adaptive_pool_reflects_mastery_change_with_static_cache(seeded):
    """题库基础池缓存不得把个人掌握度一起缓存：改掌握度后立刻反映。"""
    pool1 = dict(seeded.adaptive_pool("判断推理"))
    assert pool1 and all(v == seeded.MASTERY_DEFAULT for v in pool1.values())
    conn = seeded.connect()
    row = conn.execute(
        "SELECT id, qid FROM documents WHERE module='判断推理' ORDER BY id LIMIT 1"
    ).fetchone()
    conn.execute(
        "INSERT OR REPLACE INTO mastery(doc_id, qid, score, updated_at) VALUES(?,?,?,?)",
        (row["id"], row["qid"], 0.0, 1.0))
    conn.commit()
    conn.close()
    pool2 = dict(seeded.adaptive_pool("判断推理"))
    assert pool2[row["id"]] == 0.0


def test_exam_paper_cache_meta_and_ids(seeded):
    """卷目元数据/题序缓存结果一致，题库写入后自动失效。"""
    exam = "2026年国家公务员录用考试《行测》题（地市级网友回忆版）"
    ids = seeded.exam_paper_ids(exam)
    assert ids[:5] == [1, 2, 3, 4, 5]
    meta = seeded.exam_paper_meta(exam)
    assert meta["c"] == 24 and meta["target"] == "guokao"
    filtered = seeded.list_exams_filtered(target="guokao", year="2026", paper="city")
    assert filtered["total"] == 1
    conn = seeded.connect()
    conn.execute(
        "INSERT INTO documents(path,kind,qid,title,module,kaodian,exam,data) "
        "VALUES(?,?,?,?,?,?,?,?)",
        ("p-extra", "真题", "extra-1", "追加题", "判断推理", "判断推理 / 图形推理",
         exam, json.dumps({"no": 999})))
    conn.commit()
    conn.close()
    assert seeded.exam_paper_meta(exam)["c"] == 25
    assert len(seeded.exam_paper_ids(exam)) == 25

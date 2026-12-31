"""SQLite 存储层 + 增量索引 + 检索。"""
from __future__ import annotations

import contextvars
import copy
import json
import os
import random
import re as _re
import shutil
import sqlite3
import threading
import time
import uuid
from datetime import date as _date
from pathlib import Path

from . import exam_targets, parser
from . import qid as qidmod
from .config import BUNDLE_DIR, CONTENT_DB_PATH, DB_PATH, USER_DB_PATH, load_settings
from .logging_setup import get_logger

log = get_logger(__name__)

# EXAM-P0 政治理论拆分：源库把政治理论放在 module='常识判断' 下，用 data.src 区分。
# 查询时派生「有效模块」，不改题库原始 module/data，旧导出与整卷题序仍可回滚。
POLITICAL_THEORY = exam_targets.POLITICAL_THEORY
POLITICAL_SRC = exam_targets.POLITICAL_SRC


def _eff_module_sql(alias: str = "") -> str:
    """SQL 有效模块表达式：政治理论从常识判断中单列，其余原样返回。"""
    p = f"{alias}." if alias else ""
    return (
        f"CASE WHEN {p}module='常识判断' AND json_valid({p}data) "
        f"AND json_extract({p}data,'$.src')='{POLITICAL_SRC}' "
        f"THEN '{POLITICAL_THEORY}' ELSE {p}module END"
    )


def _module_where(module: str, alias: str = "") -> tuple[str, list]:
    """按有效模块生成 WHERE 片段；空模块不过滤。

    与 `_eff_module_sql()=?` 等价，但写成索引友好形式：普通模块直接
    `module=?` 走 idx_docs_mod / idx_docs_kind_mod_kd，只有政治理论/常识判断
    才回退读 data 判 src（且限定在 module='常识判断' 子集内，不再全表扫）。
    """
    if not module:
        return "", []
    p = f"{alias}." if alias else ""
    if module == POLITICAL_THEORY:
        # 兼容原生 module='政治理论' 的旧数据 + 从常识判断拆出的政治理论；
        # 先用 module IN (...) 走索引缩到常识判断子集，避免全表 6 万行 OR 扫描。
        return (
            f"{p}module IN ('常识判断','{POLITICAL_THEORY}') AND "
            f"({p}module='{POLITICAL_THEORY}' OR (json_valid({p}data) "
            f"AND json_extract({p}data,'$.src')=?))"
        ), [POLITICAL_SRC]
    if module == "常识判断":
        return (
            f"{p}module=? AND NOT (json_valid({p}data) "
            f"AND COALESCE(json_extract({p}data,'$.src'),'')=?)"
        ), ["常识判断", POLITICAL_SRC]
    return f"{p}module=?", [module]

# 随 exe / 仓库分发的示例题库（只读资源，跟着打包产物走，不写用户目录）。
# 全新安装时用它垫底，避免开箱是「题库 0 道」的空壳；用户导入自己的题库后
# 是往同一个 content.db 里追加，不影响已有数据。
SAMPLE_DB_PATH = BUNDLE_DIR / "assets" / "content-sample.db"
# 示例题库配图（只读 zip，按需读取，不解压到用户目录）。
SAMPLE_IMG_ZIP_PATH = BUNDLE_DIR / "assets" / "sample_img.zip"

# ============ Schema 拆分 ============
# 共享内容表（所有账号只读共享：题库、全文索引、时政库）
SHARED_SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    id        INTEGER PRIMARY KEY,
    path      TEXT UNIQUE NOT NULL,
    kind      TEXT DEFAULT '',
    qid       TEXT DEFAULT '',
    title     TEXT DEFAULT '',
    module    TEXT DEFAULT '',
    daclass   TEXT DEFAULT '',
    region    TEXT DEFAULT '',
    year      TEXT DEFAULT '',
    exam      TEXT DEFAULT '',
    kaodian   TEXT DEFAULT '',
    tags      TEXT DEFAULT '',
    difficulty TEXT DEFAULT '',
    mtime     REAL DEFAULT 0,
    data      TEXT DEFAULT '{}',
    search_text TEXT DEFAULT '',
    material_fp TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_docs_kind ON documents(kind);
CREATE INDEX IF NOT EXISTS idx_docs_mod ON documents(module, daclass);
CREATE INDEX IF NOT EXISTS idx_docs_qid ON documents(qid);
CREATE INDEX IF NOT EXISTS idx_docs_fp ON documents(material_fp);
-- v2：高频筛选/搜索字段索引（module 已由 idx_docs_mod 前缀覆盖）
CREATE INDEX IF NOT EXISTS idx_docs_difficulty ON documents(difficulty);
CREATE INDEX IF NOT EXISTS idx_docs_year ON documents(year);
CREATE INDEX IF NOT EXISTS idx_docs_search_text ON documents(search_text);
-- v10：考点聚合（kind,module,kaodian）与地区筛选的覆盖索引。
-- 这两条原先只在 _migrate 的 v10 步骤里建（那时只有单库）；拆分后 content.db
-- 也必须有，否则「考点分布 / 掌握度图谱」会回表扫 documents 全表（实测 9ms→47ms）。
CREATE INDEX IF NOT EXISTS idx_docs_kind_mod_kd ON documents(kind,module,kaodian);
CREATE INDEX IF NOT EXISTS idx_docs_region ON documents(region);

CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts USING fts5(
    title, content, tokenize='trigram'
);

CREATE TABLE IF NOT EXISTS shizheng (
    period TEXT PRIMARY KEY,
    title TEXT DEFAULT '',
    content TEXT DEFAULT '',
    quiz TEXT DEFAULT '',
    created_at REAL
);
"""

# 个人数据表（每个账号独立一份）
#
# 关于 `qid`：`documents.id` 是自增主键，换题库源目录 / 重建 content.db /
# 跨设备导入都会重排。凡是以 `doc_id` 为键的个人表都同时存一列 `qid`
# （稳定题号，见 app/qid.py），当前读写仍以 `doc_id` 为主、`qid` 为影子列
# 双写；等 v14 验收通过后再把主键切到 `qid`。改这些表的写入语句时**必须**
# 一起写 qid，否则新行会在对账里显示成「失联」。
PERSONAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS answers (
    id INTEGER PRIMARY KEY,
    doc_id INTEGER,
    qid TEXT DEFAULT '',
    selected TEXT,
    correct INTEGER,
    ms INTEGER,
    created_at REAL,
    guessed INTEGER DEFAULT 0
);

-- 番茄钟专注时长（按本地日累计，秒）
CREATE TABLE IF NOT EXISTS focus_log (
    day TEXT PRIMARY KEY,
    seconds INTEGER DEFAULT 0
);

-- 速算各配置个人最快纪录（一轮总用时，毫秒）
CREATE TABLE IF NOT EXISTS speed_best (
    key TEXT PRIMARY KEY,
    best_ms INTEGER,
    created_at REAL
);

CREATE TABLE IF NOT EXISTS marks (
    doc_id INTEGER PRIMARY KEY,
    qid TEXT DEFAULT '',
    mark TEXT,
    updated_at REAL
);

CREATE TABLE IF NOT EXISTS speed_rounds (
    id INTEGER PRIMARY KEY,
    config TEXT,
    total INTEGER,
    correct INTEGER,
    avg_ms INTEGER,
    created_at REAL
);

CREATE TABLE IF NOT EXISTS speed_items(
    round_id INTEGER, qtype TEXT, correct INTEGER, ms REAL
);

CREATE TABLE IF NOT EXISTS wordfill_questions (
    id INTEGER PRIMARY KEY,
    passage TEXT,
    blanks INTEGER DEFAULT 1,
    options TEXT,
    answer TEXT,
    analysis TEXT,
    words TEXT,
    category TEXT DEFAULT '',
    difficulty TEXT DEFAULT 'mid',
    verified INTEGER DEFAULT 0,
    created_at REAL
);

CREATE TABLE IF NOT EXISTS wordfill_answers (
    id INTEGER PRIMARY KEY,
    qid INTEGER,
    selected TEXT,
    correct INTEGER,
    ms INTEGER,
    created_at REAL
);

CREATE TABLE IF NOT EXISTS wrong_reasons (
    doc_id INTEGER PRIMARY KEY,
    qid TEXT DEFAULT '',
    reason TEXT DEFAULT '',
    updated_at REAL
);

CREATE TABLE IF NOT EXISTS review_plan (
    doc_id INTEGER PRIMARY KEY,
    qid TEXT DEFAULT '',
    stage INTEGER DEFAULT 1,
    due_at REAL
);

CREATE TABLE IF NOT EXISTS cards (
    id TEXT PRIMARY KEY,
    card_type TEXT,
    module TEXT,
    subtype TEXT,
    category TEXT,
    stem TEXT,
    answer TEXT,
    analysis TEXT,
    user_answer TEXT,
    source TEXT,
    tags TEXT DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS card_reviews (
    id INTEGER PRIMARY KEY,
    card_id TEXT,
    level INTEGER,
    created_at REAL
);

CREATE TABLE IF NOT EXISTS card_plan (
    card_id TEXT PRIMARY KEY,
    stage INTEGER DEFAULT 1,
    due_at REAL
);

CREATE TABLE IF NOT EXISTS essay_grades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    category TEXT DEFAULT '',
    question TEXT DEFAULT '',
    answer TEXT DEFAULT '',
    total_score INTEGER DEFAULT 0,
    result TEXT DEFAULT '',
    score REAL DEFAULT 0,
    level TEXT DEFAULT '',
    task_id TEXT DEFAULT '',
    topic_id TEXT DEFAULT '',
    material_id TEXT DEFAULT '',
    material_version INTEGER DEFAULT 0,
    checklist_version INTEGER DEFAULT 0,
    submission_id TEXT DEFAULT '',
    source TEXT DEFAULT '',
    snapshot_json TEXT DEFAULT '',
    parent_submission_id TEXT DEFAULT '',
    revised_item_id TEXT DEFAULT '',
    hint_used INTEGER DEFAULT 0,
    review_scope TEXT DEFAULT '',
    created_at REAL
);

-- 申论/综应「薄弱采分点」复习队列（错因归因 + 艾宾浩斯排期）。
-- 为什么不复用 review_plan / wrong_reasons：那两张表的 doc_id 是指向 documents
-- （行测题库）的整数主键，而申论得分点没有对应的 documents 行，硬塞会把
-- due_reviews() 的 JOIN documents 打空、也会污染行测错题本。这里按
-- (category, point_name) 去重，语义上等价于「同一考点反复错」。
CREATE TABLE IF NOT EXISTS essay_weak_points (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    category TEXT NOT NULL,
    point_name TEXT NOT NULL,
    miss_count INTEGER DEFAULT 0,
    last_status TEXT DEFAULT '',
    last_grade_id INTEGER DEFAULT 0,
    source TEXT DEFAULT '',
    stage INTEGER DEFAULT 1,
    due_at REAL DEFAULT 0,
    updated_at REAL,
    last_rewrite TEXT DEFAULT '',
    last_result TEXT DEFAULT '',
    last_review_at REAL DEFAULT 0,
    review_count INTEGER DEFAULT 0,
    task_id TEXT DEFAULT '',
    topic_id TEXT DEFAULT '',
    material_id TEXT DEFAULT '',
    point_id TEXT DEFAULT '',
    capability TEXT DEFAULT '',
    UNIQUE(category, point_name)
);

-- 已入队的批改记录事件：同一 grade_id 重试不重复累计失分次数。
CREATE TABLE IF NOT EXISTS essay_weak_events (
    grade_id INTEGER NOT NULL,
    category TEXT NOT NULL,
    point_name TEXT NOT NULL,
    created_at REAL,
    task_id TEXT DEFAULT '',
    topic_id TEXT DEFAULT '',
    material_id TEXT DEFAULT '',
    point_id TEXT DEFAULT '',
    capability TEXT DEFAULT '',
    status TEXT DEFAULT '',
    score REAL DEFAULT 0,
    full REAL DEFAULT 0,
    evidence_json TEXT DEFAULT '',
    submission_id TEXT DEFAULT '',
    PRIMARY KEY(grade_id, point_name)
);

-- 地方专题草稿（个人库隔离；按任务保留内容/光标/材料定位/面板）
CREATE TABLE IF NOT EXISTS topic_drafts (
    task_id TEXT PRIMARY KEY,
    topic_id TEXT DEFAULT '',
    content TEXT DEFAULT '',
    cursor_pos INTEGER DEFAULT 0,
    selected_paragraph TEXT DEFAULT '',
    panel TEXT DEFAULT 'answer',
    scroll_json TEXT DEFAULT '{}',
    updated_at REAL DEFAULT 0
);

-- 地方专题作答版本（原始首答与补写版本各自独立保存）
CREATE TABLE IF NOT EXISTS topic_submissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    submission_id TEXT NOT NULL UNIQUE,
    task_id TEXT NOT NULL,
    topic_id TEXT DEFAULT '',
    material_id TEXT DEFAULT '',
    material_version INTEGER DEFAULT 0,
    checklist_version INTEGER DEFAULT 0,
    answer TEXT DEFAULT '',
    hint_used INTEGER DEFAULT 0,
    mode TEXT DEFAULT 'local',
    parent_submission_id TEXT DEFAULT '',
    revised_item_id TEXT DEFAULT '',
    version INTEGER DEFAULT 1,
    grade_id INTEGER DEFAULT 0,
    created_at REAL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS formula_rounds (
    id INTEGER PRIMARY KEY,
    config TEXT,
    total INTEGER,
    correct INTEGER,
    avg_ms INTEGER,
    created_at REAL
);

CREATE TABLE IF NOT EXISTS formula_items (
    round_id INTEGER,
    qtype TEXT,
    correct INTEGER,
    ms REAL
);

CREATE TABLE IF NOT EXISTS doubts(
    qid TEXT PRIMARY KEY,
    region TEXT, year TEXT, kaodian_path TEXT, descr TEXT,
    status TEXT DEFAULT 'pending',
    ai_note TEXT DEFAULT '',
    ts REAL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS explain_cache(
    doc_id INTEGER, qid TEXT DEFAULT '', mode TEXT, stuck_key TEXT,
    content TEXT, ts REAL,
    PRIMARY KEY(doc_id, mode, stuck_key)
);

-- 账号私有的导入真题（与 documents 同构）
CREATE TABLE IF NOT EXISTS my_documents (
    id        INTEGER PRIMARY KEY,
    path      TEXT UNIQUE NOT NULL,
    kind      TEXT DEFAULT '',
    qid       TEXT DEFAULT '',
    title     TEXT DEFAULT '',
    module    TEXT DEFAULT '',
    daclass   TEXT DEFAULT '',
    region    TEXT DEFAULT '',
    year      TEXT DEFAULT '',
    exam      TEXT DEFAULT '',
    kaodian   TEXT DEFAULT '',
    tags      TEXT DEFAULT '',
    difficulty TEXT DEFAULT '',
    mtime     REAL DEFAULT 0,
    data      TEXT DEFAULT '{}',
    search_text TEXT DEFAULT '',
    material_fp TEXT DEFAULT ''
);

-- 共享题库的个人难度覆写（题库只读，作答后难度变化存这里）
CREATE TABLE IF NOT EXISTS doc_overrides (
    doc_id INTEGER PRIMARY KEY,
    qid TEXT DEFAULT '',
    difficulty TEXT
);

-- 时政自测题的个人缓存（AI 按期次生成，不入共享库）
CREATE TABLE IF NOT EXISTS shizheng_quiz (
    period TEXT PRIMARY KEY,
    quiz TEXT
);

-- AI 答疑会话（个人数据：每条会话一份 messages JSON）
CREATE TABLE IF NOT EXISTS ai_ask_sessions (
    id INTEGER PRIMARY KEY,
    title TEXT DEFAULT '',
    created_at REAL,
    updated_at REAL,
    messages TEXT DEFAULT '[]'
);

-- Schema 版本号（版本化迁移用）
CREATE TABLE IF NOT EXISTS _meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""

# 桌面端：单库全量 schema（保持原行为）
SCHEMA = SHARED_SCHEMA + PERSONAL_SCHEMA

# 写 qid 影子列时统一用它取「当前题目的稳定题号」。
#
# 为什么内联成子查询而不是先查一次再写：写入路径（作答 / 复习排期 / 掌握度 /
# 收藏 / 笔记）都在请求热路径上，多一次 `connect()` + `SELECT` 就是多两次
# 系统调用；而 `documents.id` 是主键，子查询是一次 B 树点查，代价可忽略。
# 拆成两步还有个隐患：中间题库被替换时，写进去的 qid 可能是上一版题库的值。
_QID_OF_DOC = "(SELECT qid FROM documents WHERE id=?)"

# 当前 schema 版本号（每次新增迁移步骤时 +1）
SCHEMA_VERSION = 19


# ---------------- 桌面端「题库 / 个人库」拆分模式 ----------------
#
# 判定只看**文件系统**：`content.db` 与 `user.db` 都存在才算 split。
# 刻意不做进程内缓存：
#   - 测试会把 `db.CONTENT_DB_PATH` / `db.USER_DB_PATH` 改到 tmp_path，缓存会让
#     改路径不生效；
#   - 迁移工具（tools/migrate_split.py）是**另一个进程**，它落盘后本进程只重启
#     一次即可，没必要在这里做跨进程失效。
# 两个路径都是本模块的可变变量（由 config 导入），测试用 monkeypatch 改它们。
class StorageBroken(RuntimeError):
    """题库库与个人库只剩一个（典型场景：用户误删/误移 content.db）。

    这种情况**绝不能**回落到单库模式：legacy 分支会新建一个空的 goshor.db，
    界面显示「题库 0 道、进度全空」，用户会以为数据被清光了——实际 personal
    数据好好地躺在 user.db 里。宁可启动失败并说清楚怎么修。
    """


def split_state() -> str:
    """当前存储形态：``split`` / ``legacy`` / ``broken``。

    判定规则（只用文件系统，方便用户手工修复）：
    - content.db + user.db 都在        → split
    - 只有 content.db，没有 goshor.db  → split（个人库缺失=首次运行，由
      `_personal_conn` 建空库；用户误删 user.db 也走这里，但题库还在）
    - 只有 content.db，却有 goshor.db  → broken（两套布局同时在，不猜）
    - 只有 user.db                     → broken（个人数据在、题库没了，最危险）
    - 都没有：有 goshor.db             → legacy（老单库）
              有 .migrated             → broken（迁移过，旧库已改名而新库丢了）
              都没有                   → legacy（全新安装）
    """
    try:
        has_content = CONTENT_DB_PATH.exists()
        has_user = USER_DB_PATH.exists()
        has_legacy = DB_PATH.exists()
        has_backup = Path(str(DB_PATH) + ".migrated").exists()
        if has_content and has_user:
            return "split"
        if has_content and not has_user:
            return "broken" if has_legacy else "split"
        if has_user and not has_content:
            return "broken"
        if has_legacy:
            return "legacy"
        if has_backup:
            return "broken"
        return "legacy"
    except OSError:
        return "legacy"


def split_enabled() -> bool:
    """当前是否处于「content.db + user.db」拆分模式（题库与个人数据分文件）。

    注意：判定依据是**题库文件在不在**——user.db 缺了会在 `connect()` 里按
    首次运行自动建出来，不该因此掉回单库（那会新建一个空 goshor.db，
    看起来像「题库空了」）。真正的残缺形态由 `split_state()` 判为 broken。
    """
    return split_state() == "split"


def seed_sample() -> bool:
    """全新安装时把内置示例题库放到 ``data/content.db``，返回是否真的放了。

    只在「一个库都没有」时动手（既无 content.db、也无 goshor.db、也无
    `.migrated`）。任何已有数据的情形都不碰——尤其不能在用户迁移过之后
    又去塞一个示例包，那会把「题库空了」的误会坐实。

    放好之后 `split_state()` 会判为 ``split``（个人的 user.db 缺失=首次运行，
    由 `_personal_conn` 建空库），后续导入直接追加到同一个 content.db。
    """
    try:
        if CONTENT_DB_PATH.exists() or DB_PATH.exists():
            return False
        if Path(str(DB_PATH) + ".migrated").exists():
            return False
        if not SAMPLE_DB_PATH.exists():
            return False
        CONTENT_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        # 先写临时名再 replace：中途失败不会留下一个半截的 content.db
        # （半截库会被判成 split，用户看到的是残缺题库，比没有更糟）。
        tmp = CONTENT_DB_PATH.with_suffix(".db.seeding")
        shutil.copyfile(SAMPLE_DB_PATH, tmp)
        os.replace(tmp, CONTENT_DB_PATH)
        return True
    except OSError as e:  # noqa: BLE001  示例包只影响体验，不能拖垮启动
        log.warning("放置示例题库失败：%s", e)
        return False


def _broken_message() -> str:
    """拼一条能照着做的恢复指引（会原样出现在桌面弹窗与日志里）。"""
    def _size(p: Path) -> str:
        try:
            return f"{p.stat().st_size / 1024 / 1024:.1f} MB"
        except OSError:
            return "?"

    lines = ["题库库与个人数据不匹配，已停止启动（避免误建空库让你以为数据丢了）。"]
    lines.append(f"  {CONTENT_DB_PATH.name}："
                 + (f"存在（{_size(CONTENT_DB_PATH)}）" if CONTENT_DB_PATH.exists() else "缺失"))
    lines.append(f"  {USER_DB_PATH.name}："
                 + (f"存在（{_size(USER_DB_PATH)}）" if USER_DB_PATH.exists() else "缺失"))
    backup = Path(str(DB_PATH) + ".migrated")
    lines.append("")
    lines.append("恢复方式（任选一种）：")
    if backup.exists():
        lines.append(f"  A. 找回缺失的文件放回 {CONTENT_DB_PATH.parent}（推荐，数据最全）")
        lines.append("  B. 退回单库模式：把 "
                     f"{backup.name} 改名为 {DB_PATH.name}，"
                     f"并把 {USER_DB_PATH.name} 移到别处（如 {USER_DB_PATH.name}.bak），"
                     "程序会按老单库运行，数据完整")
    else:
        lines.append(f"  A. 从备份 zip 里取回缺失的库文件，放回 {CONTENT_DB_PATH.parent}")
        lines.append("  B. 如果是全新安装，把残留的那个库文件移走，让程序重新初始化")
    return "\n".join(lines)


def content_writer() -> sqlite3.Connection:
    """打开 content.db 的**可写**连接（导入题库 / 回填指纹用）。

    为什么单独开一条连接，而不是复用 `connect()`：
    split 模式下 `documents` 在个人库里只是指向共享库的 TEMP VIEW，任何写语句
    都会报 `cannot modify documents because it is a view`。题库的写入必须落到
    content.db 本身。调用方负责 close。

    只建 SHARED_SCHEMA：**绝不**把 22 张个人表建进题库文件 —— content.db 要能
    整体替换/分发，混进个人表结构会让它变成半个用户库。
    """
    CONTENT_DB_PATH.parent.mkdir(exist_ok=True)
    conn = _connect_raw(CONTENT_DB_PATH, check_same_thread=False, timeout=15)
    _tune(conn)
    _ensure_wal(conn, str(CONTENT_DB_PATH))
    conn.executescript(SHARED_SCHEMA)
    # 旧题库可能缺 difficulty / material_fp 列（与 legacy init_db 同一套补丁）
    _ensure_content_columns(conn)
    return conn


def _is_real_table(conn: sqlite3.Connection, name: str) -> bool:
    """当前连接的主库里 `name` 是否为**真实表**（不是 TEMP VIEW）。

    split 模式 / 手机端：`documents`、`shizheng` 都是 TEMP VIEW（真实表在只读
    附加的共享库里）→ 返回 False，调用方据此把写入改到个人库（doc_overrides /
    shizheng_quiz）。legacy 桌面端：真实表 → True。
    """
    temporary = conn.execute(
        "SELECT type FROM sqlite_temp_master WHERE name=?", (name,)
    ).fetchone()
    if temporary:
        return temporary["type"] == "table"
    row = conn.execute(
        "SELECT type FROM sqlite_master WHERE name=?", (name,)
    ).fetchone()
    return bool(row and row["type"] == "table")


# 艾宾浩斯记忆阶梯：stage 1..6 -> 间隔天数，学满第 6 档即出计划
EBBINGHAUS_DAYS = [1, 2, 4, 7, 15, 30]


# ---------------- 身份上下文（手机多账号） ----------------

# 手机模式开关：goshor_server.configure() 打开；桌面端始终为 False
IS_MOBILE = False
MOBILE_CARDS_DIR: str = ""

_current_uid = contextvars.ContextVar("current_uid", default=None)


def enable_mobile() -> None:
    global IS_MOBILE
    IS_MOBILE = True


def set_user(uid: int) -> None:
    """切换当前连接身份（每个请求按会话调用）。"""
    _current_uid.set(int(uid))


def current_user() -> int | None:
    return _current_uid.get()


def _tune(conn: sqlite3.Connection) -> None:
    """连接统一调优：行工厂 + 忙等待。

    多线程 FastAPI 下每个请求各持一个连接，写操作会互相竞争；默认 5 秒忙等待
    在批量落库/播种时可能不够，放宽到 15 秒，避免把短暂的锁竞争暴露成 500。

    **注意：这里刻意不设 `journal_mode`。** WAL 是数据库文件的持久属性，只需在
    建库时设一次（见 `init_db`）。每次连接都执行 `PRAGMA journal_mode=WAL` 会
    触发加锁/checkpoint，本机实测 430MB 库上单次连接从 2ms 涨到 137ms（连"读取"
    journal_mode 都要 53ms）；而每个 API 请求都会新建连接，等于全站请求平白多出
    上百毫秒。
    """
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=15000")


# 已确认处于 WAL 的库文件（进程内去重）；见 _tune() 的说明
_WAL_READY: set[str] = set()
_WAL_LOCK = threading.Lock()

# 库文件 → 已解析好的 file: URI（见 _db_uri）。路径在进程内不会变，缓存永远有效。
_URI_CACHE: dict[str, str] = {}

# 已确认「表结构最新 + 可写」的个人库文件（见 _personal_conn 的快速路径）。
# 只在**同一条连接上验证成功之后**才登记，且任何建库/迁移都会清掉对应项。
_PERSONAL_READY: set[str] = set()
_PERSONAL_READY_LOCK = threading.Lock()


class _AutocloseConnection(sqlite3.Connection):
    """GC 时自动 close 的连接 —— 兜住「异常路径漏掉 conn.close()」。

    为什么需要它：本模块有 120+ 个函数写成
    `conn = connect(); rows = conn.execute(...).fetchall(); conn.close()`，
    只要 execute 抛异常（表被删、库被替换、磁盘满），close 就被跳过，
    连接要等 GC 才释放，期间持着文件句柄和锁 —— Windows 上会让库文件
    无法替换（备份恢复 / 导入题库都会撞上），并触发 ResourceWarning。

    与其在 120 处逐个手写 try/finally（改动面大、容易再漏），不如让连接
    自己兜底：__del__ 里 close。显式 close 仍然完全有效且幂等。
    """

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:  # noqa: BLE001 — 析构期不能抛，否则变成 unraisable
            pass


def _connect_raw(target, **kw) -> sqlite3.Connection:
    """统一出口：所有连接都走这个工厂，才能保证不漏掉自动关闭。

    `factory` 交给 sqlite3 模块去实例化，避免自己在 Python 层包一层代理
    （代理会让 `isinstance(conn, sqlite3.Connection)` 失效，也会拖慢热路径）。
    """
    kw.setdefault("factory", _AutocloseConnection)
    return sqlite3.connect(target, **kw)


def open_connection(target, **kw) -> sqlite3.Connection:
    """给 `app/main.py` 等旁路代码用的公开版连接工厂（同样自带自动关闭）。

    这些地方连的是**临时/备份文件**而不是应用主库，走不了 `connect()`，
    但同样会漏 close（校验备份包时 execute 抛异常就会跳过 close）。
    """
    return _connect_raw(target, **kw)


def _ensure_wal(conn: sqlite3.Connection, key: str) -> None:
    """把 journal_mode 设为 WAL —— 每个库文件在进程内只做一次。

    WAL 是数据库文件的**持久属性**，一旦设置就写入文件头，后续所有连接自动沿用，
    因此完全没必要每次连接都设。重复设置会触发加锁/checkpoint，本机实测 430MB
    库上单次代价 137ms，而每个 API 请求都会新建连接 —— 不缓存会让全站请求平白
    慢上百毫秒。失败不致命（退化为回滚日志模式），因此吞掉异常。
    """
    if key in _WAL_READY:
        return
    with _WAL_LOCK:
        if key in _WAL_READY:
            return
        try:
            conn.execute("PRAGMA journal_mode=WAL").fetchone()
        except sqlite3.OperationalError:
            pass
        _WAL_READY.add(key)


def snapshot_to(dest: Path | str) -> None:
    """用 SQLite 在线备份 API 导出一份**一致**的数据库快照。

    WAL 模式下直接复制 `goshor.db` 是不安全的：未 checkpoint 的已提交事务还留在
    `-wal` 里，复制主库会丢掉这部分数据；写入进行中时还可能复制到撕裂的页。
    `Connection.backup()` 会拿一致性快照（自动包含 WAL 中的内容），即使此时
    有别的连接正在写也安全，因此备份接口应当用它而不是 `shutil.copy`。

    split 模式下快照源是 **user.db**（个人数据）：content.db 是题库，几百 MB 且
    可重新分发，备份/同步带上它既慢又没意义（见 api_backup_export）。
    """
    dest = str(dest)
    src_path = USER_DB_PATH if split_enabled() else DB_PATH
    src = _connect_raw(src_path, timeout=15)
    try:
        out = _connect_raw(dest, timeout=15)
        try:
            src.backup(out)
            out.commit()
        finally:
            out.close()
    finally:
        src.close()


# ---------------------------------------------------------------- 个人库初始化
#
# ⚠ 为什么首次建库必须**串行**（2026-10-09 定位，此前表现为手机端首屏随机
#   「加载失败：attempt to write a readonly database」）：
#
#   手机端个人库是「多身份 + 每请求一条新连接」的用法：首页首屏会并发打
#   /api/stats + /api/study-plan + /api/paper-drafts（`static/m/m.js` 里
#   Promise.all 那处），三条连接同时去**创建**同一个还不存在的库文件 ——
#   其中一条的建表语句就会拿到 `SQLITE_READONLY`
#   （`attempt to write a readonly database`）。
#
#   实测口径（6 线程并发，全部对新建个人库调 connect()）：
#     - 库**不存在 / 0 字节** + 并发建表              → 挂 1~4 条 readonly
#     - 库**已建好**（文件非空）之后并发建表           → 0 报错
#     - 把 `_ensure_wal` 置空（完全不切 WAL）再并发    → **仍然报错**
#     - 空库 + 并发建表，但逐条 `execute`（非脚本）    → 0 报错
#   ⇒ 不安全的是「并发首次创建同一个库文件」这一步本身，**与 WAL 无关**。
#   另实测：对着 0 字节文件开出来的连接，在库被别人建好之后**能读不能写**。
#
#   所以修法有两层：
#   ① 首次建库整段串行（按库文件粒度的锁），且必须发生在**开长期连接之前**；
#      空文件是否已建好只能用**文件系统**判断 —— 不能「先开连接再读版本」，
#      因为空库上开出来的连接不可信（见 `_personal_db_blank` 的说明）。
#   ② 判定「是否已初始化完成」用**读 `_meta.schema_version`**，刻意不做
#      进程内布尔缓存：手机端备份还原会替换 users/ 下的库文件，缓存会让
#      还原出来的旧库跳过迁移。
#   库一旦建好，后续连接读到版本已是最新，直接走无锁快路径。

# 个人库最新 schema 版本，必须与 `_migrate()` 最后一步写入的值一致
# （tests/test_personal_db_init.py::test_schema_version_constant_matches_migrate 守住）。
SCHEMA_VERSION = 19

_personal_init_locks: dict[str, threading.Lock] = {}
_personal_init_guard = threading.Lock()


def _personal_init_lock(key: str) -> threading.Lock:
    """取某个个人库文件的初始化锁（同一路径全程共用一个）。"""
    with _personal_init_guard:
        lock = _personal_init_locks.get(key)
        if lock is None:
            lock = _personal_init_locks[key] = threading.Lock()
        return lock


def _personal_needs_init(conn: sqlite3.Connection) -> bool:
    """个人库是否需要（首次）建表 / 迁移。

    库还没建（`_meta` 不存在 → `no such table`）或版本落后都算需要。
    刻意不做进程内缓存，见上方说明。
    """
    try:
        row = conn.execute(
            "SELECT value FROM _meta WHERE key='schema_version'"
        ).fetchone()
    except sqlite3.OperationalError:
        return True                      # 空库：`_meta` 还没建
    return not row or int(row["value"]) < SCHEMA_VERSION


def _open_personal(own_path: Path,
                   shared_path: Path | None = None) -> sqlite3.Connection:
    """打开个人库并只读附加共享题库（不建表、不迁移，便于失败后重开）。

    `shared_path` 默认 `DB_PATH`（手机端 / legacy），桌面 split 模式传
    `CONTENT_DB_PATH` —— 共享题库从单库变成了独立的题库文件。
    """
    # uri=True：连接级开启 URI 识别，ATTACH 的只读 file: URI 才生效
    conn = _connect_raw(_db_uri(own_path),
                        check_same_thread=False, uri=True, timeout=15)
    _tune(conn)
    conn.execute("ATTACH DATABASE ? AS shared", (_shared_uri(shared_path),))
    return conn


def _db_uri(path: Path) -> str:
    """`Path.resolve().as_uri()` 的进程内缓存。

    每次 connect() 都要算两个 URI，而 `resolve()` 是**系统调用**（Windows 上
    走 `GetFinalPathNameByHandle`，实测两次合计 0.16~0.19ms）。库路径在进程
    生命周期内不会变，缓存起来把这段彻底省掉。
    """
    key = str(path)
    uri = _URI_CACHE.get(key)
    if uri is None:
        uri = _URI_CACHE[key] = path.resolve().as_uri()
    return uri


def _shared_uri(shared_path: Path | None) -> str:
    """共享题库的**只读** URI（同样缓存）。"""
    key = "\x00ro\x00" + str(shared_path or DB_PATH)
    uri = _URI_CACHE.get(key)
    if uri is None:
        uri = _URI_CACHE[key] = (shared_path or DB_PATH).resolve().as_uri() + "?mode=ro"
    return uri


def _forget_personal_ready(own_path: Path | str | None = None) -> None:
    """作废「个人库结构已就绪」的进程内登记。

    库文件被**整体替换**（备份恢复 / 导入题库 / 数据重置）时必须调用：
    换进来的库可能是旧结构，甚至根本没有那些表 —— 继续走快速路径就跳过了
    补表与补列，后续 SQL 会报 `no such table/column`。
    `own_path=None` 表示「所有个人库」都作废（多身份切换时用）。
    """
    with _PERSONAL_READY_LOCK:
        if own_path is None:
            _PERSONAL_READY.clear()
        else:
            _PERSONAL_READY.discard(str(own_path))


def _personal_db_blank(own_path: Path) -> bool:
    """个人库文件是否「还不存在 / 是 0 字节」（= 从未初始化过）。

    为什么用文件系统判断，而不是「先开连接再读版本」：**对着 0 字节文件开出来的
    连接不能再用**。它的「这是个空库」状态是开连接时缓存的，等库被别的连接建好
    之后，这条连接上任何写语句都会报 `attempt to write a readonly database`
    （实测：6 线程并发首次建库时必现）。所以必须先在文件系统层面确认库已经建好，
    再去开长期连接。
    """
    try:
        return own_path.stat().st_size == 0
    except OSError:
        return True                      # 文件还不存在


def _init_personal_db(own_path: Path, key: str,
                      shared_path: Path | None = None) -> None:
    """在初始化锁内完成个人库的「切 WAL + 建表 + 迁移」（幂等，可重复调用）。

    用自己的临时连接，跑完即关 —— 不要复用调用方那条连接：它可能是对着
    空库/半初始化库开出来的「陈旧连接」。
    """
    conn = _open_personal(own_path, shared_path)
    try:
        _ensure_wal(conn, key)
        conn.executescript(PERSONAL_SCHEMA)
        _migrate(conn)  # 版本化迁移（个人库）
    finally:
        conn.close()


def _personal_writable(conn: sqlite3.Connection) -> bool:
    """探测这条连接是否**真的可写**。

    首次建库的竞态下，SQLite 偶尔会给出一个「只读」连接 —— 它上面任何写语句都会
    报 `attempt to write a readonly database`（调用方拿到的第一条 INSERT 就炸）。
    这里用 `BEGIN IMMEDIATE` 抢一次写锁来验，拿到就立刻 `ROLLBACK`，
    **不产生任何写入**；实测约 0.18ms/次，相对一次请求的开销可忽略。
    """
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as e:
        if "readonly" in str(e).lower():
            return False
        raise
    conn.execute("ROLLBACK")
    return True


def _create_shared_views(conn: sqlite3.Connection) -> None:
    """在个人库连接上把共享题库暴露成 TEMP VIEW。

    split 模式（桌面 + 手机）共用这段 SQL，只有附加库不同：手机端是
    `DB_PATH`（单库），桌面端是 `content.db`。

    注意：这两个视图建好之后，`documents` / `shizheng` 在本连接上就**不可写**了
    （SQLite: `cannot modify ... because it is a view`）。这是拆分后的设计约束：
    题库写入一律走 `content_writer()`，个人覆盖写 `doc_overrides` / `shizheng_quiz`。
    """
    # documents = 共享题库 + 账号私有导入题（my_documents）
    #
    # 视图 SQL 有**两种形态**，按 my_documents 是否为空二选一：
    # 一旦拼上 `UNION ALL`，`documents` 就成了复合查询，SQLite 无法把它展平进
    # 外层的 COUNT/GROUP BY —— 每次聚合都要把 17 列（含 72MB 的 data 列）整个
    # 物化一遍。实测 23k 题的题库：带 UNION ALL 的 `GROUP BY kind` 55~68ms，
    # 去掉后 0.9~1.7ms（约 40 倍），`/api/stats`、题库筛选、考点树都走这条路径。
    # my_documents 为空时，`UNION ALL` 一个空表本来就是空操作，两种形态语义等价。
    #
    # 代价是视图在建连时定型：同一连接里刚往 my_documents 写入的题，要等下一次
    # connect() 重建视图才可见（连接都是按请求短命；`mobile_commit_items()` 里
    # 的计数因此显式补上了本次写入）。
    if conn.execute("SELECT 1 FROM my_documents LIMIT 1").fetchone() is None:
        my_docs_sql = ""            # 没有私有导入题 → 视图可被完全展平（快路径）
    else:
        my_docs_sql = """
        UNION ALL
          SELECT m.id,m.path,m.kind,m.qid,m.title,m.module,m.daclass,m.region,
                 m.year,m.exam,m.kaodian,m.tags,m.difficulty,m.mtime,m.data,
                 m.search_text,m.material_fp
          FROM my_documents m
        """
    # difficulty 走**相关标量子查询**而不是 `LEFT JOIN doc_overrides`。
    # 两者语义完全等价（doc_overrides.doc_id 是主键，至多命中一行），但视图里
    # 只要挂着 JOIN，SQLite 就无法把它展平进外层查询：任何「小表 JOIN documents」
    # 都会退化成「先把 23k 行视图整个物化一遍」。实测（23,491 题）：
    #   `doc_notes LEFT JOIN documents` 带 JOIN 时 97.8ms、标量子查询后 0.03ms；
    #   `COUNT(*) WHERE kind='真题'` 0.68ms → 0.26ms；`DISTINCT module` 1.97ms → 1.14ms。
    # 这条路径影响 /api/notes、题库筛选、考点树等一大票读接口，因此必须保持可展平。
    conn.execute("""
        CREATE TEMP VIEW documents AS
          SELECT d.id,d.path,d.kind,d.qid,d.title,d.module,d.daclass,d.region,
                 d.year,d.exam,d.kaodian,d.tags,
                 COALESCE((SELECT o.difficulty FROM doc_overrides o
                            WHERE o.doc_id=d.id), d.difficulty) AS difficulty,
                 d.mtime,d.data,d.search_text,d.material_fp
          FROM shared.documents d
    """ + my_docs_sql)
    conn.execute("""
        CREATE TEMP VIEW shizheng AS
          SELECT s.period,s.title,s.content,s.created_at,
                 q.quiz AS quiz
          FROM shared.shizheng s
          LEFT JOIN shizheng_quiz q ON q.period=s.period
    """)


def _personal_conn(own_path: Path,
                   shared_path: Path | None = None) -> sqlite3.Connection:
    """「个人库 + 只读附加共享库」模式的连接（手机端与桌面 split 共用）。

    手机端：own_path = data/users/data_<uid>.db，shared_path = DB_PATH。
    桌面端：own_path = USER_DB_PATH（user.db），shared_path = CONTENT_DB_PATH。

    同一套建库/迁移/重试保护：首次建库必须在打开长期连接之前、锁内完成
    （否则并发首次创建时别的连接会拿到 readonly，见 `_personal_db_blank`）。
    """
    key = str(own_path)

    # ① 首次建库：必须在**打开任何长期连接之前**、且在锁内完成。
    if _personal_db_blank(own_path):
        with _personal_init_lock(key):
            if _personal_db_blank(own_path):
                _init_personal_db(own_path, key, shared_path)

    # ② 快速路径：本进程已经在这条库上跑通过「建表 + 补列 + 可写探测」，且之后再没
    #    做过建库/迁移，就跳过那一整套 DDL。它们全是 `CREATE ... IF NOT EXISTS`，
    #    对稳态库是纯开销：`executescript(PERSONAL_SCHEMA)` 0.10ms + `PRAGMA
    #    table_info` 0.09ms + `_personal_needs_init` 0.005ms，每请求重复一次。
    #    实测 connect() 1.81ms → 1.45ms（-20%），端点 P50 收益与此同量级。
    #
    #    安全性：登记的是**「验证过的库文件」而不是「验证过的连接」**——新连接
    #    若因 WAL checkpoint 竞态拿到 readonly，第一次写会报错（和没走快路径时
    #    一样由调用方/重试兜住），不会静默写出脏数据。库文件被整体替换（备份
    #    恢复 / 导入题库）时会显式清掉登记，见 `_forget_personal_ready`。
    #
    #    **版本号仍要查**（`_personal_needs_init` 只是一次 `_meta` 主键查询，
    #    0.005ms）：库文件可能被别的进程改旧（还原旧备份、旧版本客户端写同一
    #    个文件），跳过它就再也不会补表补列了。真正省掉的是 `executescript`
    #    (0.10ms) 和 `PRAGMA table_info` (0.09ms) 这两条 DDL。
    if key in _PERSONAL_READY:
        conn = _open_personal(own_path, shared_path)
        try:
            if not _personal_needs_init(conn):
                _create_shared_views(conn)
                return conn
            conn.close()                 # 版本变旧了 → 落回慢路径重建
        except sqlite3.OperationalError:
            conn.close()
            raise

    # ③ 到这里文件必然已非空，开出来的连接可以安全使用。仍加一层兜底：
    #    WAL 下「最后一条连接关闭」会 checkpoint 并**删除** `-wal`/`-shm`，
    #    此时另一条仍映射着旧 `-shm` 的连接，下一次写会拿到
    #    `attempt to write a readonly database`。这是瞬时状态，换一条新连接即可
    #    （与 `_decay_worker` 的兜底同理）。实测在 C: 盘上并发 8~16 线程时
    #    单次连接撞上它的概率约 17%，所以重试到 6 次并递增退避。
    last_err: Exception | None = None
    for attempt in range(6):
        conn = _open_personal(own_path, shared_path)
        try:
            if _personal_needs_init(conn):
                # 版本落后（老库升级），或别人刚建到一半（`_meta` 已建、版本
                # 还没写）：整段串行，并换一条**新建**的连接继续用。
                conn.close()
                with _personal_init_lock(key):
                    _init_personal_db(own_path, key, shared_path)
                conn = _open_personal(own_path, shared_path)
            # 稳态补表：全是 `CREATE ... IF NOT EXISTS`，幂等；可兜住「新表只加了
            # SCHEMA 忘了写迁移」的历史库。此时库已建好、版本最新，不再跑迁移。
            conn.executescript(PERSONAL_SCHEMA)
            # 旧版个人库补列（CREATE IF NOT EXISTS 不会加列）
            _acols = [r["name"] for r in conn.execute("PRAGMA table_info(answers)")]
            if "guessed" not in _acols:
                conn.execute(
                    "ALTER TABLE answers ADD COLUMN guessed INTEGER DEFAULT 0")
            if _personal_writable(conn):
                # 结构已是最新、这条连接也确认可写 → 后续连接可以走快速路径
                with _PERSONAL_READY_LOCK:
                    _PERSONAL_READY.add(key)
                break
            last_err = sqlite3.OperationalError("个人库连接不可写")
        except sqlite3.OperationalError as e:
            if "readonly" not in str(e).lower():
                conn.close()
                raise
            last_err = e
        conn.close()
        time.sleep(0.05 * (attempt + 1))
    else:
        raise sqlite3.OperationalError(
            f"个人库连接连续 6 次不可写（{last_err!r}）db={own_path}")
    _create_shared_views(conn)
    return conn


def connect() -> sqlite3.Connection:
    # 只剩一半的存储必须先拦下：回落到单库会新建空库，把「数据还在」伪装成
    # 「数据全空」，比直接报错更糟。
    if split_state() == "broken":
        raise StorageBroken(_broken_message())

    # 桌面端拆分模式优先判断：迁移之后 content.db / user.db 都在，必须走
    # 「个人库 + 只读题库」，哪怕环境里残留了 IS_MOBILE=1 / uid 的设置
    # （桌面端不该因为环境变量回落到单库，那会去读一个已经改名的旧库）。
    if split_enabled():
        USER_DB_PATH.parent.mkdir(exist_ok=True)
        return _personal_conn(USER_DB_PATH, CONTENT_DB_PATH)

    uid = _current_uid.get()
    if not IS_MOBILE or uid is None:
        # 桌面端 / 未设置身份：原路径，单库直连
        DB_PATH.parent.mkdir(exist_ok=True)
        conn = _connect_raw(DB_PATH, check_same_thread=False, timeout=15)
        _tune(conn)
        _ensure_wal(conn, str(DB_PATH))
        return conn

    # 手机多身份：个人库为主库，共享题库只读附加
    users_dir = DB_PATH.parent / "users"
    users_dir.mkdir(exist_ok=True)
    return _personal_conn(users_dir / f"data_{uid}.db")


def _ensure_doc_indexes(conn: sqlite3.Connection) -> None:
    """为 documents 的常用筛选/搜索字段建索引（幂等）。

    仅当当前连接里 documents 是真实表时才建：
    - 桌面端：documents 是主库真实表 → 建索引。
    - 手机端：documents 在 connect() 后段才被建为 TEMP VIEW，真实表是只读 ATTACH
      的 shared.documents（索引已在桌面端构建题库时建好）→ 跳过，避免对只读库写入。
    """
    row = conn.execute(
        "SELECT type FROM sqlite_master WHERE name='documents'"
    ).fetchone()
    if not row or row["type"] != "table":
        return
    for stmt in (
        "CREATE INDEX IF NOT EXISTS idx_docs_difficulty ON documents(difficulty)",
        "CREATE INDEX IF NOT EXISTS idx_docs_year ON documents(year)",
        "CREATE INDEX IF NOT EXISTS idx_docs_search_text ON documents(search_text)",
    ):
        conn.execute(stmt)


# ---------------- v14：qid 影子列（稳定题号） ----------------
#
# 背景：`documents.id` 是 `lastrowid` 自增，稳定性只靠 `path UNIQUE +
# ON CONFLICT(path)`。三种场景会让它整片重排 —— 换题库源目录、`content.db`
# 重建、跨设备导入。以 `doc_id` 为键的 8 张个人表一旦跟着漂移，复习排期 /
# 错题归因 / 掌握度 / 收藏 / 笔记会**静默串题**（打开某题看到别人的进度）。
#
# v14 不直接换主键，而是走「影子列双写」：
#   ① `qid_map` 落一份 `id_old → qid` 映射（重导入对账也复用它）
#   ② 8 张个人表 + `variants` 加 `qid` 列并回填
#   ③ `paper_drafts` / `shared_sets` 加 `ids_qid_json` 影子列
#   ④ `documents(qid)` 升级为唯一部分索引（空 qid 不参与约束）
# 读写路径仍以 `doc_id` 为主，等 14.7 的五条验收全过再切主键。
#
# 口径与验收见 docs/03-开发/2026-10-27-行测方向开源项目调研.md 第 14 节。

# 以整数 doc_id 为键的个人表（调研文档 14.3 的 #1~#8）。
# `variants` 不在其中：它是 variant.py 懒建的，可能根本不存在，单独判断。
_QID_SHADOW_TABLES = (
    "answers", "wrong_reasons", "review_plan", "mastery",
    "marks", "doc_overrides", "explain_cache", "doc_notes",
)


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _documents_readable(conn: sqlite3.Connection) -> bool:
    """本连接上能否 `SELECT ... FROM documents`（真实表或 TEMP VIEW 都算）。"""
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='documents'"
    ).fetchone() is not None or conn.execute(
        "SELECT 1 FROM sqlite_temp_master WHERE type='view' AND name='documents'"
    ).fetchone() is not None


def _has_column(conn: sqlite3.Connection, table: str, col: str) -> bool:
    """表是否有某列（`PRAGMA table_info` 不吃参数占位符，表名来自常量）。"""
    try:
        return any(r["name"] == col
                   for r in conn.execute(f"PRAGMA table_info({table})"))
    except sqlite3.Error:
        return False


def _documents_qid_map(conn: sqlite3.Connection) -> tuple[dict[int, str], list[tuple[str, int]]]:
    """算 `documents.id → qid`，返回 `(映射, 需要落库的 (qid, id) 列表)`。

    qid 为空或还是旧 `imp-*`（含自增 id，不稳定）的题，用 `data` 里的
    题干 + 选项算内容指纹兜底 —— 这是「同一道题二次导入仍能继承复习进度」的前提。
    只有这几行才去解析 `data`（题库 23k 行、data 列 70MB+，全量解析会让迁移
    从毫秒级变成秒级）。

    算不出指纹（无题干）的行保留原值，不写空串覆盖。
    """
    out: dict[int, str] = {}
    writes: list[tuple[str, int]] = []
    try:
        rows = conn.execute("SELECT id, qid FROM documents").fetchall()
    except sqlite3.Error:
        return out, writes                 # 题库还没建 / 视图不可读
    pending: list[int] = []
    for r in rows:
        try:
            did = int(r["id"])
        except (TypeError, ValueError):
            continue
        cur = str(r["qid"] or "").strip()
        out[did] = cur
        if qidmod.is_unstable(cur):
            pending.append(did)
    for did in pending:
        try:
            row = conn.execute("SELECT data FROM documents WHERE id=?", (did,)).fetchone()
        except sqlite3.Error:
            break
        if not row:
            continue
        try:
            data = json.loads(row["data"] or "{}")
        except (json.JSONDecodeError, TypeError):
            continue
        fp = qidmod.from_data(data)
        if fp and fp != out.get(did):
            out[did] = fp
            writes.append((fp, did))
    return out, writes


def _backfill_document_qid(conn: sqlite3.Connection,
                           writes: list[tuple[str, int]]) -> int:
    """把补出来的 qid 写回题库（尽力而为，失败只记日志）。

    三种连接形态分别处理：
      - 单库 / legacy：`documents` 是真实表 → 直接写
      - 桌面 split：`documents` 是本连接的 TEMP VIEW，写它会报
        `cannot modify documents because it is a view` → 开 `content_writer()`
      - 手机端：题库是只读 ATTACH、且没有 content.db → 跳过（个人表照样回填，
        题库那几行 qid 留空，下次桌面端跑迁移会补上）
    """
    if not writes:
        return 0
    target, own = conn, False
    if not _is_real_table(conn, "documents"):
        if not split_enabled():
            log.info("qid 回填：题库为只读附加，跳过 %d 条", len(writes))
            return 0
        try:
            target = content_writer()
        except (sqlite3.Error, OSError) as e:
            log.warning("qid 回填：打开题库库失败，跳过 %d 条（%s）", len(writes), e)
            return 0
        own = True
    try:
        target.executemany("UPDATE documents SET qid=? WHERE id=?", writes)
        target.commit()
        return len(writes)
    except sqlite3.Error as e:
        log.warning("qid 回填失败（%d 条）：%s", len(writes), e)
        return 0
    finally:
        if own:
            target.close()


def _ensure_qid_unique_index(conn: sqlite3.Connection) -> str:
    """把 `documents(qid)` 升级成**唯一部分索引**，返回 `unique` / `plain` / `skipped`。

    空 qid 不参与唯一约束（`WHERE qid <> ''`）：题库里「没编号」的题可以有多条，
    它们的身份由迁移补的内容指纹给出，不会互相冲突。

    存量若真有重复 qid（同一题在两个路径下各存一份），建唯一索引会失败。
    此时**降级为普通索引并把重复数写进 `_meta`，不中止迁移** —— 中止会让
    App 直接起不来，代价远大于收益；重复本身由 `reconcile_import()` 的
    报告暴露出来，由人去决定合并哪一条。
    """
    target, own = conn, False
    if not _is_real_table(conn, "documents"):
        if not split_enabled():
            return "skipped"
        try:
            target = content_writer()
        except (sqlite3.Error, OSError) as e:
            log.warning("qid 唯一索引：打开题库库失败（%s）", e)
            return "skipped"
        own = True
    try:
        dups = target.execute(
            "SELECT COUNT(*) c FROM (SELECT qid FROM documents "
            "WHERE qid<>'' GROUP BY qid HAVING COUNT(*)>1)"
        ).fetchone()["c"]
        target.execute("DROP INDEX IF EXISTS idx_docs_qid")
        if not dups:
            target.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_docs_qid ON documents(qid) "
                "WHERE qid <> ''")
            mode = "unique"
        else:
            target.execute(
                "CREATE INDEX IF NOT EXISTS idx_docs_qid ON documents(qid)")
            log.warning("qid 存在 %d 组重复，唯一索引降级为普通索引", dups)
            mode = "plain"
        target.commit()
        return mode
    except sqlite3.Error as e:
        log.warning("qid 唯一索引建立失败：%s", e)
        return "skipped"
    finally:
        if own:
            target.close()


def _migrate_v14(conn: sqlite3.Connection) -> None:
    """v14 主体：补齐 qid → 落映射表 → 8 张表加影子列回填 → 索引。幂等。"""
    # split / 手机端：迁移跑在 `_create_shared_views` **之前**，此时本连接上
    # 还没有 `documents`（真实表在只读附加库里）。先建临时视图，否则既读不到
    # 题目、也算不出 id→qid 映射，回填会静默变成 0 行。
    if not _documents_readable(conn):
        try:
            _create_shared_views(conn)
        except sqlite3.Error as e:
            log.warning("qid 迁移：建 documents 视图失败（%s），跳过回填", e)

    qid_by_id, writes = _documents_qid_map(conn)
    filled = _backfill_document_qid(conn, writes)

    # ① 映射表：既是本次回填的中间产物，也是重导入对账的基准。
    #    刻意不进 RESET_SCOPES —— 它是结构映射，不是用户数据，清空进度不该丢它。
    conn.execute(
        "CREATE TABLE IF NOT EXISTS qid_map("
        "id_old INTEGER PRIMARY KEY, qid TEXT NOT NULL)")
    if qid_by_id:
        conn.executemany(
            "INSERT OR REPLACE INTO qid_map(id_old,qid) VALUES(?,?)",
            [(did, q) for did, q in qid_by_id.items() if q])

    # ② 8 张个人表：加列 + 用映射回填（一条 UPDATE 搞定，不逐行往返）
    for t in _QID_SHADOW_TABLES:
        if not _table_exists(conn, t):
            continue
        if not _has_column(conn, t, "qid"):
            conn.execute(f"ALTER TABLE {t} ADD COLUMN qid TEXT")
        conn.execute(
            f"UPDATE {t} SET qid=(SELECT m.qid FROM qid_map m "
            f"WHERE m.id_old={t}.doc_id) "
            f"WHERE qid IS NULL OR qid=''")
        conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{t}_qid ON {t}(qid)")

    # ③ 两张「懒建」的表（variant.py 里 CREATE IF NOT EXISTS，可能根本不存在）：
    #    variants.src_qid —— 源题错位最难察觉（AI 衍生题挂在错的源题上）；
    #    annihilations.qid —— 变式歼灭状态，重导入后同样会挂错题。
    for t, key, col in (("variants", "src_doc_id", "src_qid"),
                        ("annihilations", "doc_id", "qid")):
        if not _table_exists(conn, t):
            continue
        if not _has_column(conn, t, col):
            conn.execute(f"ALTER TABLE {t} ADD COLUMN {col} TEXT DEFAULT ''")
        backfill = (f"UPDATE {t} SET {col}=(SELECT m.qid FROM qid_map m "
                    f"WHERE m.id_old={t}.{key}) WHERE {col} IS NULL OR {col}=''")
        conn.execute(backfill)

    # ④ 两处 JSON 整数引用的影子列（实际重映射在读写层，见 save/load_paper_draft）
    for t in ("paper_drafts", "shared_sets"):
        if _table_exists(conn, t) and not _has_column(conn, t, "ids_qid_json"):
            conn.execute(f"ALTER TABLE {t} ADD COLUMN ids_qid_json TEXT DEFAULT ''")

    # ⑤ 元信息：指纹算法版本（规则一变要按版本重算）+ 本次回填量
    conn.execute(
        "INSERT OR REPLACE INTO _meta(key,value) VALUES('qid_fp_version',?)",
        (qidmod.FINGERPRINT_VERSION,))
    conn.execute(
        "INSERT OR REPLACE INTO _meta(key,value) VALUES('qid_backfilled',?)",
        (str(filled),))
    conn.commit()

    # ⑥ 唯一索引（要在 commit 之后单独跑：可能换到 content.db 这条连接上）
    mode = _ensure_qid_unique_index(conn)
    # 重复组数记在个人库（题库库没有 _meta 表，content_writer 只建 SHARED_SCHEMA）
    try:
        dups = conn.execute(
            "SELECT COUNT(*) c FROM (SELECT qid FROM documents "
            "WHERE qid<>'' GROUP BY qid HAVING COUNT(*)>1)").fetchone()["c"]
    except sqlite3.Error:
        dups = -1
    for k, val in (("qid_index_mode", mode), ("qid_dup_groups", str(dups))):
        conn.execute(
            "INSERT OR REPLACE INTO _meta(key,value) VALUES(?,?)", (k, val))
    conn.commit()


def _migrate(conn: sqlite3.Connection) -> None:
    """版本化迁移：按 schema_version 依次执行，幂等。

    v1：标记位——已有的散装 ALTER（difficulty/material_fp/guessed/
    verified/quiz）在 init_db 和 connect 中继续保留以确保旧库兼容，
    此版本仅写入 _meta.schema_version=1。
    v2：为 documents 的 difficulty / year / search_text 补建索引，加速筛选与搜索。
    v3：mastery 掌握度表（自适应推题 1.1 / 知识图谱 1.4 的共同基础）。
    v4：wrong_reasons 增加 AI 结构化归因字段（错因 2.0）。
    v5：essay_grades 增加结构化批改字段 points_json / rewrite_json（综应批改 2.0）。
    v6：study_plan 学习计划表（能力雷达与路径规划 2.1）。
    v7：interview_questions / interview_logs 面试模块表（2.3）。
    v8：shizheng_seen URL 去重表（时政流水线 2.2）。
    v9：shared_sets / pk_records 题单分享与好友 PK 表（3.3）。
    v10：考点聚合的覆盖索引 idx_docs_kind_mod_kd / idx_docs_region。
    v11：paper_drafts 练习草稿表（N1 断点续做）。每个 scope（'normal'/'exam'）
    只保留最近一份，故 scope 上加 UNIQUE —— 否则「同一时刻只留一份」只能靠
    应用层 delete+insert，并发下会留孤儿行。表落在**个人库**（与 answers 同库，
    手机端连的是 data_<uid>.db），因此移动端同样可写。
    v12：doc_notes 题目自由笔记（每题一条，doc_id 上 UNIQUE）。
    v13：answers 的 (doc_id, id, correct) 覆盖索引，供 /api/stats 流式分组。
    v14：qid 影子列（稳定题号）。8 张以 doc_id 为键的个人表 + variants 加
    `qid` 并回填，`qid_map` 落 id→qid 映射，`documents(qid)` 升为唯一部分
    索引，`paper_drafts` / `shared_sets` 加 `ids_qid_json`。只加列不改主键。
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS _meta (key TEXT PRIMARY KEY, value TEXT)"
    )
    row = conn.execute(
        "SELECT value FROM _meta WHERE key='schema_version'"
    ).fetchone()
    v = int(row["value"]) if row else 0

    if v < 1:
        # v1: 标记位，具体列迁移已由 init_db/connect 中的散装 ALTER 覆盖
        conn.execute(
            "INSERT OR REPLACE INTO _meta(key,value) VALUES('schema_version','1')"
        )
        conn.commit()

    if v < 2:
        # v2: 常用查询字段索引（真实表才建，见 _ensure_doc_indexes）
        _ensure_doc_indexes(conn)
        conn.execute(
            "INSERT OR REPLACE INTO _meta(key,value) VALUES('schema_version','2')"
        )
        conn.commit()

    if v < 3:
        # v3: 掌握度表（题目级，0~1）
        conn.execute(
            """CREATE TABLE IF NOT EXISTS mastery(
                doc_id INTEGER PRIMARY KEY,
                score REAL DEFAULT 0.5,
                updated_at REAL DEFAULT 0,
                correct_streak INTEGER DEFAULT 0)"""
        )
        conn.execute(
            "INSERT OR REPLACE INTO _meta(key,value) VALUES('schema_version','3')"
        )
        conn.commit()

    if v < 4:
        # v4: 错因 AI 结构化归因（不覆盖用户手填 reason）
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(wrong_reasons)")]
        for col in ("ai_category", "ai_specific", "ai_kaodian", "ai_advice"):
            if col not in cols:
                conn.execute(
                    f"ALTER TABLE wrong_reasons ADD COLUMN {col} TEXT DEFAULT ''")
        conn.execute(
            "INSERT OR REPLACE INTO _meta(key,value) VALUES('schema_version','4')"
        )
        conn.commit()

    if v < 5:
        # v5: 综应批改 2.0 结构化结果
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(essay_grades)")]
        for col in ("points_json", "rewrite_json", "dims_json"):
            if col not in cols:
                conn.execute(
                    f"ALTER TABLE essay_grades ADD COLUMN {col} TEXT DEFAULT ''")
        conn.execute(
            "INSERT OR REPLACE INTO _meta(key,value) VALUES('schema_version','5')"
        )
        conn.commit()

    if v < 6:
        # v6: 14 天学习计划
        conn.execute(
            """CREATE TABLE IF NOT EXISTS study_plan(
                day TEXT, module TEXT, n INTEGER DEFAULT 0,
                done INTEGER DEFAULT 0, kaodian TEXT DEFAULT '',
                PRIMARY KEY(day, module))"""
        )
        conn.execute(
            "INSERT OR REPLACE INTO _meta(key,value) VALUES('schema_version','6')"
        )
        conn.commit()

    if v < 7:
        # v7: 面试模块
        conn.execute(
            """CREATE TABLE IF NOT EXISTS interview_questions(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category TEXT DEFAULT '',
                question TEXT DEFAULT '',
                reference TEXT DEFAULT '',
                source TEXT DEFAULT 'builtin',
                created_at REAL DEFAULT 0)"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS interview_logs(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                qid INTEGER,
                category TEXT DEFAULT '',
                answer TEXT DEFAULT '',
                content_score REAL DEFAULT 0,
                logic_score REAL DEFAULT 0,
                express_score REAL DEFAULT 0,
                comment TEXT DEFAULT '',
                think_ms INTEGER DEFAULT 0,
                answer_ms INTEGER DEFAULT 0,
                created_at REAL DEFAULT 0)"""
        )
        conn.execute(
            "INSERT OR REPLACE INTO _meta(key,value) VALUES('schema_version','7')"
        )
        conn.commit()

    if v < 8:
        # v8: 时政抓取去重（URL 唯一）
        conn.execute(
            """CREATE TABLE IF NOT EXISTS shizheng_seen(
                url TEXT PRIMARY KEY,
                period TEXT DEFAULT '',
                created_at REAL DEFAULT 0)"""
        )
        conn.execute(
            "INSERT OR REPLACE INTO _meta(key,value) VALUES('schema_version','8')"
        )
        conn.commit()

    if v < 9:
        # v9: 题单分享与好友 PK（功能 3.3）
        # 分享码本身自包含题目 id 列表；此表只用于「我分享过的」本地留存与热度统计。
        conn.execute(
            """CREATE TABLE IF NOT EXISTS shared_sets(
                code TEXT PRIMARY KEY,
                title TEXT DEFAULT '',
                ids_json TEXT DEFAULT '',
                author TEXT DEFAULT '',
                note TEXT DEFAULT '',
                plays INTEGER DEFAULT 0,
                created_at REAL DEFAULT 0)"""
        )
        # 异步 PK：同一条分享码下的成绩记录（比正确率、再用时）
        conn.execute(
            """CREATE TABLE IF NOT EXISTS pk_records(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT DEFAULT '',
                who TEXT DEFAULT '',
                total INTEGER DEFAULT 0,
                ok INTEGER DEFAULT 0,
                ms INTEGER DEFAULT 0,
                created_at REAL DEFAULT 0)"""
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_pk_code ON pk_records(code)"
        )
        conn.execute(
            "INSERT OR REPLACE INTO _meta(key,value) VALUES('schema_version','9')"
        )
        conn.commit()

    if v < 10:
        # v10: 考点聚合的覆盖索引。
        # 「考点分布 / 掌握度图谱 / 考点树」都跑同一条聚合：
        #   WHERE kind='真题' AND kaodian!='' GROUP BY module,kaodian
        # 只有 idx_docs_kind 时，SQLite 命中索引后还要按 rowid 回表取
        # module/kaodian —— documents 表 208MB，回表读上万行是主要成本。
        # 建 (kind,module,kaodian) 后变成纯覆盖索引扫描，不再碰主表
        # （限缓存对照实测 47ms → 9ms）。region 同理，供 facets 的
        # SELECT DISTINCT region 走覆盖索引。
        row = conn.execute(
            "SELECT type FROM sqlite_master WHERE name='documents'"
        ).fetchone()
        if row and row["type"] == "table":     # 手机端 documents 是只读附加表 → 跳过
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_docs_kind_mod_kd "
                "ON documents(kind,module,kaodian)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_docs_region ON documents(region)"
            )
        conn.execute(
            "INSERT OR REPLACE INTO _meta(key,value) VALUES('schema_version','10')"
        )
        conn.commit()

    if v < 11:
        # v11: 练习草稿（N1 断点续做）。
        # scope 上加 UNIQUE：每个 scope 只保留最近一份草稿，靠
        # INSERT OR REPLACE 天然实现「覆盖」语义，不需要先查再删。
        # 注意这是**个人数据表**（与 answers 同库）：手机端 connect() 的
        # 主库就是 data_<uid>.db，所以这里可写；不要挪到 shared 库。
        conn.execute(
            """CREATE TABLE IF NOT EXISTS paper_drafts(
                id INTEGER PRIMARY KEY,
                scope TEXT NOT NULL UNIQUE,   -- 'normal' / 'exam'
                title TEXT DEFAULT '',
                ids_json TEXT NOT NULL DEFAULT '[]',
                state_json TEXT NOT NULL DEFAULT '{}',
                updated_at REAL DEFAULT 0)"""
        )
        conn.execute(
            "INSERT OR REPLACE INTO _meta(key,value) VALUES('schema_version','11')"
        )
        conn.commit()

    if v < 12:
        # v12: 题目自由笔记（G3）。每题最多一条文本笔记，靠 doc_id 上的 UNIQUE
        # 实现「覆盖」语义（INSERT OR REPLACE / upsert 均可）。content 为空串
        # 时由 set_note 直接删行，因此表里只留非空笔记。
        # 与 paper_drafts 同理：这是**个人数据表**（手机端主库 data_<uid>.db）。
        conn.execute(
            """CREATE TABLE IF NOT EXISTS doc_notes(
                id INTEGER PRIMARY KEY,
                doc_id INTEGER NOT NULL UNIQUE,
                content TEXT NOT NULL DEFAULT '',
                updated_at REAL DEFAULT 0)"""
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_docnotes_doc ON doc_notes(doc_id)"
        )
        conn.execute(
            "INSERT OR REPLACE INTO _meta(key,value) VALUES('schema_version','12')"
        )
        conn.commit()

    if v < 13:
        # v13: answers 上的「按题聚合」复合索引。
        #
        # `/api/stats` 里几乎所有派生指标都是 `GROUP BY doc_id` 的聚合
        # （错题数、已歼灭、错因分布、高频错题 TOP10），没有索引时每次都要
        # 全表扫 2 万行再建临时 B-Tree 分组。`(doc_id, id, correct)` 三列
        # 一次覆盖 `MAX(id)` / `MAX(CASE WHEN correct…)` / `SUM(correct=0)`，
        # 让 SQLite 直接按索引顺序流式分组，连临时 B-Tree 都省了：
        # 错题数 3.97ms→2.61ms，错因分布 6.44ms→4.78ms（2 万行实测）。
        # 索引本身在这个 2.4MB 的个人库里只有几十 KB，建索引 ~5ms。
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_answers_doc"
            " ON answers(doc_id, id, correct)"
        )
        conn.execute(
            "INSERT OR REPLACE INTO _meta(key,value) VALUES('schema_version','13')"
        )
        conn.commit()

    if v < 14:
        # v14: qid 影子列（稳定题号）。
        # `documents.id` 自增，换源目录 / 重建 content.db / 跨设备导入都会重排；
        # 8 张以 doc_id 为键的个人表 + variants 加 qid 列并回填，documents(qid)
        # 升为唯一部分索引，paper_drafts / shared_sets 加 ids_qid_json 影子列。
        # 本步只**加列回填**，不改主键、不改读写主路径 —— 双写期两套键并存，
        # 验收通过后再切（见 _migrate_v14 与调研文档 14.6/14.7）。
        _migrate_v14(conn)
        conn.execute(
            "INSERT OR REPLACE INTO _meta(key,value) VALUES('schema_version','14')"
        )
        conn.commit()

    if v < 15:
        # v15: EXAM-P0-002 个人留卷（exam_reservations）、开卷快照与交卷会话
        # （exam_sessions / exam_session_results）。全部是个人数据表，天然按账号/分库隔离。
        conn.execute(
            """CREATE TABLE IF NOT EXISTS exam_reservations(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                res_id TEXT NOT NULL UNIQUE,
                exam TEXT NOT NULL,
                exam_key TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT '',
                version INTEGER NOT NULL DEFAULT 1,
                active INTEGER NOT NULL DEFAULT 1,
                created_at REAL DEFAULT 0,
                updated_at REAL DEFAULT 0,
                released_at REAL DEFAULT 0,
                qids_json TEXT NOT NULL DEFAULT '[]',
                fps_json TEXT NOT NULL DEFAULT '[]',
                doc_ids_json TEXT NOT NULL DEFAULT '[]',
                content_sig TEXT NOT NULL DEFAULT '',
                meta_json TEXT NOT NULL DEFAULT '{}')"""
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_res_active_exam"
            " ON exam_reservations(exam) WHERE active=1"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_res_exam ON exam_reservations(exam)"
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS exam_sessions(
                session_id TEXT PRIMARY KEY,
                exam TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT '',
                opened_at REAL DEFAULT 0,
                reservation_id TEXT NOT NULL DEFAULT '',
                reservation_exam TEXT NOT NULL DEFAULT '',
                reservation_version INTEGER NOT NULL DEFAULT 0,
                legacy INTEGER NOT NULL DEFAULT 0,
                categories_json TEXT NOT NULL DEFAULT '{}',
                items_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'open',
                settled_at REAL DEFAULT 0,
                result_json TEXT NOT NULL DEFAULT '')"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS exam_session_results(
                session_id TEXT NOT NULL,
                doc_id INTEGER NOT NULL,
                answer_id INTEGER DEFAULT 0,
                correct INTEGER,
                created_at REAL DEFAULT 0,
                PRIMARY KEY(session_id, doc_id))"""
        )
        conn.execute(
            "INSERT OR REPLACE INTO _meta(key,value) VALUES('schema_version','15')"
        )
        conn.commit()

    if v < 16:
        # v16: EXAM-P1-001 地方专题：批改快照/任务版本、作答版本、草稿、失分能力上下文
        _ensure_topic_columns(conn)
        conn.execute(
            "INSERT OR REPLACE INTO _meta(key,value) VALUES('schema_version','16')"
        )
        conn.commit()

    if v < 17:
        # v17: EXAM-P1-002 双考日程：生成版本 / 稳定任务 / 练习事件。
        # 只新增表并导入旧 study_plan（source='legacy'），旧表保留可回退。
        _ensure_plan_tables(conn)
        _migrate_legacy_study_plan(conn)
        conn.execute(
            "INSERT OR REPLACE INTO _meta(key,value) VALUES('schema_version','17')"
        )
        conn.commit()

    if v < 18:
        # v18: EXAM-P2-001 面试追问会话（interview_sessions / interview_rounds）
        # 与年度配置版本（exam_config_versions）。只新增表，旧单题记录保留。
        _ensure_interview_session_tables(conn)
        conn.execute(
            "INSERT OR REPLACE INTO _meta(key,value) VALUES('schema_version','18')"
        )
        conn.commit()

    if v < 19:
        # v19: EXAM-P2-001 补全——轮次计时列（think_ms/answer_ms）与内容纠错记录表。
        _ensure_interview_session_tables(conn)
        conn.execute(
            "INSERT OR REPLACE INTO _meta(key,value) VALUES('schema_version','19')"
        )
        conn.commit()


def _ensure_personal_columns(conn: sqlite3.Connection) -> None:
    """个人表的列补丁（旧库可能缺列，CREATE IF NOT EXISTS 不会加列）。"""
    _acols = [r["name"] for r in conn.execute("PRAGMA table_info(answers)")]
    if "guessed" not in _acols:
        conn.execute("ALTER TABLE answers ADD COLUMN guessed INTEGER DEFAULT 0")
        conn.commit()
    wcols = [r["name"] for r in conn.execute("PRAGMA table_info(wordfill_questions)")]
    if "verified" not in wcols:
        conn.execute(
            "ALTER TABLE wordfill_questions ADD COLUMN verified INTEGER DEFAULT 0")
        conn.commit()


def _ensure_content_columns(conn: sqlite3.Connection) -> None:
    """题库表的列补丁 + 材料指纹回填（幂等）。

    只对**真实表**执行：split 模式下个人库里的 `documents` 是 TEMP VIEW，
    ALTER 会失败，而且题库列本来就该由 content.db 自己维护。
    """
    if not _is_real_table(conn, "documents"):
        return
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(documents)")]
    if "difficulty" not in cols:
        conn.execute("ALTER TABLE documents ADD COLUMN difficulty TEXT DEFAULT ''")
        conn.commit()
    if "material_fp" not in cols:
        conn.execute("ALTER TABLE documents ADD COLUMN material_fp TEXT DEFAULT ''")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_docs_fp ON documents(material_fp)")
        conn.commit()
        # 一次性回填存量资料分析题的指纹
        rows = conn.execute(
            "SELECT id, data FROM documents WHERE module='资料分析' AND kind='真题'"
        ).fetchall()
        for r in rows:
            try:
                d = json.loads(r["data"] or "{}")
            except json.JSONDecodeError:
                continue
            fp = _material_fingerprint(d.get("material", ""))
            conn.execute("UPDATE documents SET material_fp=? WHERE id=?", (fp, r["id"]))
    conn.commit()
    # 幂等回填：材料档案的指纹（用 raw_material 算，与真题指纹同源可互查）
    rows = conn.execute(
        "SELECT id, data FROM documents WHERE kind='材料' AND (material_fp IS NULL OR material_fp='')"
    ).fetchall()
    for r in rows:
        try:
            d = json.loads(r["data"] or "{}")
        except json.JSONDecodeError:
            continue
        fp = _material_fingerprint(d.get("raw_material", ""))
        if fp:
            conn.execute("UPDATE documents SET material_fp=? WHERE id=?", (fp, r["id"]))
    conn.commit()


def init_db(conn: sqlite3.Connection) -> None:
    """建表 + 迁移（幂等）。

    split 模式下只处理个人库：`documents` / `shizheng` 在 personal 库连接上是
    只读共享库的 TEMP VIEW，写它们会报错；题库表的维护交给 `content_writer()`。
    """
    if split_enabled():
        conn.executescript(PERSONAL_SCHEMA)
        _migrate(conn)
        _ensure_personal_columns(conn)
        return
    conn.executescript(SCHEMA)
    _migrate(conn)
    _ensure_personal_columns(conn)
    _ensure_content_columns(conn)


def _material_fingerprint(material: str) -> str:
    """材料指纹：优先取图片路径（图表格材料），否则取纯文本前 120 字。"""
    import re as _re
    if not material:
        return ""
    imgs = _re.findall(r'<img[^>]*src="([^"]+)"', material)
    if imgs:
        return "img:" + ",".join(sorted(imgs))[:200]
    text = _re.sub(r"<[^>]+>", "", material)
    text = _re.sub(r"\s+", "", text)
    return text[:120]


# ---------------- 索引 ----------------

def _upsert(conn: sqlite3.Connection, p: parser.Parsed, mtime: float) -> int:
    tags = json.dumps(p.tags, ensure_ascii=False)
    data = json.dumps(p.data, ensure_ascii=False)
    fp = _material_fingerprint(p.data.get("material", "")) if p.module == "资料分析" else ""
    # 题库没给编号时**入库即补**内容指纹：等迁移再补的话，新导入的题在
    # 下一次启动前都没有稳定键，期间产生的复习记录会挂在自增 id 上。
    # 规则与迁移完全一致（同一个 app/qid.py），所以两处算出的值必然相同。
    qid = p.qid or qidmod.content_fingerprint(
        p.data.get("stem", ""), p.data.get("options") or [])
    conn.execute(
        """INSERT INTO documents
           (path,kind,qid,title,module,daclass,region,year,exam,kaodian,tags,mtime,data,search_text,material_fp)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(path) DO UPDATE SET
             kind=excluded.kind,qid=excluded.qid,title=excluded.title,
             module=excluded.module,daclass=excluded.daclass,region=excluded.region,
             year=excluded.year,exam=excluded.exam,kaodian=excluded.kaodian,
             tags=excluded.tags,mtime=excluded.mtime,data=excluded.data,
             search_text=excluded.search_text,material_fp=excluded.material_fp""",
        (
            p.rel_path, p.kind, qid, p.title, p.module, p.daclass,
            p.region, p.year, p.exam, p.kaodian, tags, mtime, data,
            p.search_text, fp,
        ),
    )
    # 冲突更新不会刷新 lastrowid；按路径取真实 id，避免改写上一题的全文索引。
    doc_id = conn.execute("SELECT id FROM documents WHERE path=?", (p.rel_path,)).fetchone()[0]
    conn.execute("DELETE FROM docs_fts WHERE rowid=?", (doc_id,))
    conn.execute(
        "INSERT INTO docs_fts(rowid,title,content) VALUES (?,?,?)",
        (doc_id, p.title, p.search_text),
    )
    return doc_id


def reindex(progress=None) -> dict:
    """全量/增量扫描 vault。progress(done,total,phase) 可选回调。"""
    raw = (load_settings().get("vault_path") or "").strip()
    # 未配置 vault：直接返回，**不要把空串当成当前目录**去 os.walk 整个项目。
    if not raw:
        return {"ok": False, "error": "尚未设置题库源目录（vault_path），请在设置里指定"}
    vault = Path(raw)
    if not vault.is_dir():
        return {"ok": False, "error": f"vault 路径不存在: {vault}"}

    conn = connect()
    wconn = conn
    try:
        init_db(conn)
        # split 模式的 documents 是只读视图，写入必须走独立题库连接。
        wconn = content_writer() if split_enabled() else conn
        result = _scan_vault(wconn, vault, progress)
        if wconn is not conn:
            _ensure_content_columns(wconn)
        wconn.commit()
    finally:
        if wconn is not conn:
            wconn.close()
        conn.close()
    # 对新增/变更且未标难度的题目做启发式打标
    try:
        tag_difficulty_batch(progress)
    except Exception as e:
        log.warning("启发式难度打标失败：%s", e)
    return result


def _scan_vault(wconn: sqlite3.Connection, vault: Path, progress=None) -> dict:
    """同一事务内完成路径搬迁与重建，写入失败时由调用方关闭连接回滚。"""
    existing = {r["path"]: r["mtime"] for r in wconn.execute("SELECT path,mtime FROM documents")}

    files: list[Path] = []
    for root, dirs, fnames in os.walk(vault):
        dirs[:] = [d for d in dirs if d != ".obsidian" and not d.startswith(".")]
        for fn in fnames:
            if fn.endswith(".md"):
                files.append(Path(root) / fn)
    files.sort()

    # 换源后同一 qid 会出现在新路径；先删除已消失的旧路径，再插入，
    # 否则 documents(qid) 的唯一索引会把正常的搬迁判为重复题。
    seen = {fp.relative_to(vault).as_posix() for fp in files}
    removed = 0
    for gone in set(existing) - seen:
        row = wconn.execute("SELECT id FROM documents WHERE path=?", (gone,)).fetchone()
        if row:
            wconn.execute("DELETE FROM docs_fts WHERE rowid=?", (row["id"],))
        wconn.execute("DELETE FROM documents WHERE path=?", (gone,))
        removed += 1

    changed = 0
    total = len(files)
    for i, fp in enumerate(files):
        rel = fp.relative_to(vault).as_posix()
        try:
            mt = fp.stat().st_mtime
        except OSError:
            continue
        if existing.get(rel) == mt:
            if progress:
                progress(i + 1, total, "scan")
            continue
        try:
            text = fp.read_text(encoding="utf-8")
            p = parser.parse(rel, text)
        except Exception as e:  # 单题解析失败不阻断全库
            log.warning("解析失败 %s：%s", rel, e)
            continue
        _upsert(wconn, p, mt)
        changed += 1
        if progress:
            progress(i + 1, total, "index")
    return {
        "ok": True,
        "total": total,
        "changed": changed,
        "removed": removed,
    }


# ---------------- 导入对账（qid 视角） ----------------
#
# P0 的验收（调研文档 14.7）与 P1 的缺失清单都依赖同一份事实：
# 「以 qid 为键，这次导入相对上次多了什么、少了什么、个人数据有没有孤儿」。
# 这里只做统计与留痕，不改任何数据 —— 对账是**只读**的，随时可以跑。

# 上一次导入的 qid 集合，存在 _meta 里（不进 RESET_SCOPES：它是结构基准，不是用户数据）
_QID_SNAPSHOT_KEY = "qid_snapshot"
# 快照条数上限：23k 题库远低于此；设上限只是防「题库被误指到超大目录」时把 _meta 撑爆
_SNAPSHOT_MAX = 200_000
# 报告里列出的明细条数上限（全量清单会让人不想看）
_DIFF_SAMPLE = 50


def reconcile_import(report_path=None, *, write_snapshot: bool = True,
                     check_images: bool = False) -> dict:
    """按 qid 对账，输出 `import_report.json`。

    对账内容：
      - **totals**：题目总数、有 qid 的条数、空 qid 条数、qid 重复组数
      - **diff**：相对上一次快照的「新增 / 失联 / 保留」（失联 = 题库被替换或题被删）
      - **by_module**：按模块统计真题数、缺答案、缺解析、含图条数
      - **orphans**：8 张个人表里 qid 为空或指向不存在题目的行（必须全为 0）
      - **invalid_json_refs**：草稿 / 分享码里解析不出来的题目引用

    `check_images=False` 时**不做**图片存在性校验（要遍历 2 万多张图，属 P1 导入器
    的职责），报告里如实写 `image_check: skipped`，不编造 0 缺图。

    返回报告字典；`report_path` 默认落在题库库同目录的 `import_report.json`
    （测试里 DB_PATH 指向 tmp_path，报告也就跟着隔离，不会写进真实 data/）。
    """
    conn = connect()
    try:
        total = with_qid = blank = 0
        qids: list[str] = []
        by_module: dict[str, dict] = {}
        for r in conn.execute("SELECT qid, kind, module, data FROM documents"):
            total += 1
            q = str(r["qid"] or "").strip()
            if q:
                qids.append(q)
                with_qid += 1
            else:
                blank += 1
            if r["kind"] != "真题":
                continue
            m = by_module.setdefault(
                r["module"] or "未分类",
                {"total": 0, "missing_answer": 0, "missing_analysis": 0,
                 "with_image": 0})
            m["total"] += 1
            try:
                d = json.loads(r["data"] or "{}")
            except (json.JSONDecodeError, TypeError):
                d = {}
            opts = d.get("options") or []
            if not any(isinstance(o, dict) and o.get("correct") for o in opts):
                m["missing_answer"] += 1
            if not str(d.get("official") or "").strip():
                m["missing_analysis"] += 1
            blob = "".join(str(d.get(k) or "") for k in ("stem", "official", "material"))
            if "<img" in blob:
                m["with_image"] += 1

        dup_groups = conn.execute(
            "SELECT COUNT(*) c FROM (SELECT qid FROM documents WHERE qid<>'' "
            "GROUP BY qid HAVING COUNT(*)>1)").fetchone()["c"]

        cur = set(qids)
        prev: set[str] = set()
        row = conn.execute(
            "SELECT value FROM _meta WHERE key=?", (_QID_SNAPSHOT_KEY,)).fetchone()
        if row and row["value"]:
            try:
                prev = {str(x) for x in json.loads(row["value"])}
            except (json.JSONDecodeError, TypeError):
                prev = set()
        added = sorted(cur - prev)
        removed = sorted(prev - cur)

        # 孤儿分两类，不能混为一谈：
        #   blank —— qid 为空：指向**非题目行**（考点/材料没有题干，算不出内容指纹）
        #            或历史脏数据。本机实测有 8,001 条作答落在 考点 行上，正是
        #            「题库重建后自增 id 重排」已经造成的损伤，无法回填，只能如实计数。
        #   lost  —— qid 非空但题库里查不到：这是**真失联**，切主键前必须为 0。
        # 混成一个数字会让人误以为「有 8001 条要修」，而实际修不了也不该修。
        orphans: dict[str, dict[str, int]] = {}
        for t in _QID_SHADOW_TABLES:
            if not _table_exists(conn, t):
                continue
            row = conn.execute(
                f"SELECT "
                f"  SUM(CASE WHEN x.qid IS NULL OR x.qid='' THEN 1 ELSE 0 END) blank, "
                f"  SUM(CASE WHEN x.qid IS NOT NULL AND x.qid<>'' AND d.qid IS NULL "
                f"           THEN 1 ELSE 0 END) lost "
                f"FROM {t} x LEFT JOIN documents d ON d.qid=x.qid").fetchone()
            orphans[t] = {"blank": int(row["blank"] or 0),
                          "lost": int(row["lost"] or 0)}

        # 草稿 / 分享码里解析不出来的引用（数量必须可复现）
        invalid_refs: dict[str, int] = {}
        for t in ("paper_drafts", "shared_sets"):
            if not _table_exists(conn, t):
                continue
            bad = 0
            for r in conn.execute(f"SELECT ids_qid_json FROM {t}"):
                try:
                    qs = json.loads(r["ids_qid_json"] or "[]")
                except (json.JSONDecodeError, TypeError):
                    continue
                if isinstance(qs, list) and any(
                        str(q) not in cur for q in qs if q):
                    bad += 1
            invalid_refs[t] = bad

        report = {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "fingerprint_version": qidmod.FINGERPRINT_VERSION,
            "totals": {"documents": total, "with_qid": with_qid,
                       "blank_qid": blank, "duplicate_qid_groups": dup_groups},
            "diff": {"added": len(added), "removed": len(removed),
                     "kept": len(cur & prev), "baseline": len(prev),
                     "added_qids": added[:_DIFF_SAMPLE],
                     "removed_qids": removed[:_DIFF_SAMPLE]},
            "by_module": by_module,
            "orphans": orphans,
            "invalid_json_refs": invalid_refs,
            "image_check": "done" if check_images else "skipped",
        }

        if write_snapshot and len(cur) <= _SNAPSHOT_MAX:
            conn.execute(
                "INSERT OR REPLACE INTO _meta(key,value) VALUES(?,?)",
                (_QID_SNAPSHOT_KEY, json.dumps(sorted(cur), ensure_ascii=False)))
            conn.commit()
    finally:
        conn.close()

    if report_path is None:
        report_path = Path(DB_PATH).parent / "import_report.json"
    try:
        p = Path(report_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                     encoding="utf-8")
        report["report_path"] = str(p)
    except OSError as e:
        log.warning("导入报告落盘失败：%s", e)
        report["report_path"] = ""
    return report


# ---------------- 查询 ----------------

_LIST_COLS = (
    "id,path,kind,qid,title,module,daclass,region,year,exam,kaodian,difficulty"
)


def _rows(conn: sqlite3.Connection, sql: str, args: tuple, limit: int, offset: int):
    rows = conn.execute(sql + " LIMIT ? OFFSET ?", args + (limit, offset)).fetchall()
    total = conn.execute(
        "SELECT COUNT(*) c FROM (" + sql + ")", args
    ).fetchone()["c"]
    return [dict(r) for r in rows], total


def _reserved_ids_for(conn, ids: list[int]) -> set[int]:
    """一次查询判断若干 doc_id 是否受有效留卷保护。"""
    clean = [int(i) for i in ids if str(i).isdigit()]
    if not clean:
        return set()
    protected_sql, protect_args = reservation_protected_sql(conn)
    if not protected_sql:
        return set()
    ph = ",".join("?" * len(clean))
    rows = conn.execute(
        f"SELECT id FROM documents WHERE id IN ({ph}){protected_sql}",
        tuple(clean) + protect_args).fetchall()
    return {int(r["id"]) for r in rows}


def search_docs(
    q: str = "",
    kind: str = "",
    module: str = "",
    daclass: str = "",
    region: str = "",
    year: str = "",
    page: int = 1,
    page_size: int = 20,
):
    conn = connect()
    where, args = [], []
    if q:
        q = q.strip()
        if IS_MOBILE:
            # 手机库无 docs_fts：标题/检索文本/题干数据模糊匹配
            where.append("(title LIKE ? OR search_text LIKE ? OR data LIKE ?)")
            args += [f"%{q}%", f"%{q}%", f"%{q}%"]
        elif len(q) >= 3:
            # split 模式：docs_fts 在只读附加的题库里，必须显式限定库名。注意
            # FTS5 的 MATCH 左值不能写成 `shared.docs_fts`（会报 no such column），
            # 只能 `FROM shared.docs_fts` 后用无限定名做 MATCH。
            fts = "shared.docs_fts" if split_enabled() else "docs_fts"
            where.append(
                f"id IN (SELECT rowid FROM {fts} WHERE docs_fts MATCH ?)"
            )
            safe = q.replace('"', '""')
            args.append(f'"{safe}"')
        else:
            where.append("(title LIKE ? OR search_text LIKE ?)")
            args += [f"%{q}%", f"%{q}%"]
    for col, val in [
        ("kind", kind), ("module", module), ("daclass", daclass),
        ("region", region), ("year", year),
    ]:
        if val:
            if col == "module":
                frag, a = _module_where(val)
                where.append(frag)
                args.extend(a)
            else:
                where.append(f"{col}=?")
                args.append(val)
    sql = "SELECT " + _LIST_COLS + " FROM documents"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY year DESC, id"
    rows, total = _rows(conn, sql, tuple(args), page_size, (page - 1) * page_size)
    hit = _reserved_ids_for(conn, [int(r["id"]) for r in rows])
    for r in rows:
        r["reserved"] = int(r["id"]) in hit
    conn.close()
    return rows, total


def get_docs_brief(ids: list[int]) -> dict[int, dict]:
    """按 id 批量取题（只含导出/预览需要的字段），一次查询返回 dict。

    导出接口原先对每道题各调一次 `get_doc`，而 `get_doc` 每次都新建连接并额外查
    marks/answers。实测 100 题 16.3s，改成单条 `IN (...)` 后 0.31s（53×）。
    只取 title/module/exam/data 四个字段——`documents.data` 是整库最大的一列，
    少取列也能省下不少 I/O。
    """
    ids = [int(i) for i in ids]
    if not ids:
        return {}
    conn = connect()
    out: dict[int, dict] = {}
    try:
        # SQLite 变量上限默认 999，分批查询兜底
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            ph = ",".join("?" * len(chunk))
            for r in conn.execute(
                f"SELECT id,title,module,exam,data FROM documents WHERE id IN ({ph})",
                tuple(chunk),
            ).fetchall():
                try:
                    data = json.loads(r["data"] or "{}")
                except json.JSONDecodeError:
                    data = {}
                out[r["id"]] = {
                    "id": r["id"], "title": r["title"], "module": r["module"],
                    "exam": r["exam"], "data": data,
                }
    finally:
        conn.close()
    return out


def get_doc(doc_id: int) -> dict | None:
    conn = connect()
    row = conn.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
    if not row:
        conn.close()
        return None
    d = dict(row)
    d["data"] = json.loads(d.get("data") or "{}")
    d["tags"] = json.loads(d.get("tags") or "[]")
    mark = conn.execute("SELECT mark FROM marks WHERE doc_id=?", (doc_id,)).fetchone()
    d["mark"] = mark["mark"] if mark else ""
    last = conn.execute(
        "SELECT selected,correct,ms,created_at FROM answers WHERE doc_id=? "
        "ORDER BY id DESC LIMIT 1",
        (doc_id,),
    ).fetchone()
    d["last_answer"] = dict(last) if last else None
    d["reserved"] = int(doc_id) in _reserved_ids_for(conn, [int(doc_id)])
    d["reserved_exams"] = []
    if d["reserved"]:
        try:
            for rr in conn.execute(
                    "SELECT * FROM exam_reservations WHERE active=1").fetchall():
                cur_exam, _ = _reservation_resolve_exam(conn, rr)
                d["reserved_exams"].append(cur_exam or rr["exam"])
            d["reserved_exams"] = sorted(set(d["reserved_exams"]))
        except sqlite3.Error:
            d["reserved_exams"] = []

    # 资料分析：找同材料的其他小题
    d["material_group"] = []
    if d.get("module") == "资料分析" and d.get("material_fp"):
        rows2 = conn.execute(
            "SELECT id,title FROM documents "
            "WHERE kind='真题' AND module='资料分析' AND id!=? AND material_fp=? "
            "ORDER BY id",
            (doc_id, d["material_fp"]),
        ).fetchall()
        for r2 in rows2:
            d["material_group"].append({"id": r2["id"], "title": r2["title"]})
    # 相关题：按 vault path 反查内部 doc_id，供前端直接跳转
    related = d["data"].get("related") or []
    if related:
        paths = [r.get("path") for r in related if r.get("path")]
        if paths:
            # wikilink 路径可能缺 .md 后缀，两种形式都查
            cand = list({p for p in paths} | {p + ".md" for p in paths if not p.endswith(".md")})
            qs = ",".join("?" * len(cand))
            found = conn.execute(
                f"SELECT id, path FROM documents WHERE path IN ({qs})", cand
            ).fetchall()
            by_path = {r3["path"]: r3["id"] for r3 in found}
            for r in related:
                p = r.get("path") or ""
                r["doc_id"] = by_path.get(p) or by_path.get(p + ".md")
    conn.close()
    return d


def get_doc_by_path(rel_path: str) -> dict | None:
    conn = connect()
    row = conn.execute("SELECT id FROM documents WHERE path=?", (rel_path,)).fetchone()
    conn.close()
    return get_doc(row["id"]) if row else None


def doc_id_by_qid(qid: str) -> int | None:
    """按 qid（真题编号）查内部 doc_id。"""
    if not qid:
        return None
    conn = connect()
    row = conn.execute(
        "SELECT id FROM documents WHERE qid=?", (str(qid),)
    ).fetchone()
    conn.close()
    return row["id"] if row else None


def doc_ids_by_qids(qids: list[str]) -> dict[str, int]:
    """按 qid 批量查内部 doc_id，一次查询返回 {qid: doc_id}。

    疑问题列表原先对每一条各调一次 `doc_id_by_qid`，每次都新建连接：本机实测
    新建连接本身约 56ms（新连接页缓存是冷的），一页 30 条就要多花 1.5s 以上，
    HTTP 层实测 /api/doubts 达 7.3s。改成单条 IN 查询后只建 1 个连接。
    """
    want = [str(q) for q in qids if q]
    if not want:
        return {}
    conn = connect()
    out: dict[str, int] = {}
    try:
        for i in range(0, len(want), 500):      # SQLite 变量上限 999，分批兜底
            chunk = want[i:i + 500]
            ph = ",".join("?" * len(chunk))
            for r in conn.execute(
                f"SELECT qid,id FROM documents WHERE qid IN ({ph})", tuple(chunk)
            ).fetchall():
                out[r["qid"]] = r["id"]
    finally:
        conn.close()
    return out


def get_docs_batch(doc_ids: list[int]) -> list[dict]:
    """批量获取题目（轻量版，不含 material_group/related 等关联查询）。"""
    if not doc_ids:
        return []
    conn = connect()
    qs = ",".join("?" * len(doc_ids))
    rows = conn.execute(
        f"SELECT * FROM documents WHERE id IN ({qs})", doc_ids
    ).fetchall()
    by_id = {r["id"]: dict(r) for r in rows}
    # 批量查 marks 和 last_answer
    marks = {
        r["doc_id"]: r["mark"]
        for r in conn.execute(
            f"SELECT doc_id, mark FROM marks WHERE doc_id IN ({qs})", doc_ids
        ).fetchall()
    }
    lasts = {}
    for r in conn.execute(
        f"""SELECT doc_id, selected, correct, ms, created_at FROM answers
            WHERE id IN (SELECT MAX(id) FROM answers WHERE doc_id IN ({qs}) GROUP BY doc_id)""",
        doc_ids,
    ).fetchall():
        lasts[r["doc_id"]] = {
            "selected": r["selected"], "correct": r["correct"],
            "ms": r["ms"], "created_at": r["created_at"],
        }
    result = []
    for did in doc_ids:
        d = by_id.get(did)
        if not d:
            continue
        d["data"] = json.loads(d.get("data") or "{}")
        d["tags"] = json.loads(d.get("tags") or "[]")
        d["mark"] = marks.get(did, "")
        d["last_answer"] = lasts.get(did)
        d["material_group"] = []
        result.append(d)
    conn.close()
    return result


# ---------------- 疑点复核工作台 ----------------

_DOUBT_RE = _re.compile(
    r"·\s*(\d{6,})\s+(\S+)\s+(\d{4})\s*〔([^〕]+)〕\s*—\s*(.+)"
)


def _ensure_doubt(conn: sqlite3.Connection):
    conn.execute(
        """CREATE TABLE IF NOT EXISTS doubts(
            qid TEXT PRIMARY KEY,
            region TEXT, year TEXT, kaodian_path TEXT, descr TEXT,
            status TEXT DEFAULT 'pending',
            ai_note TEXT DEFAULT '',
            ts REAL DEFAULT 0)"""
    )


def sync_doubts() -> dict:
    """从 vault 复核清单文档解析疑点条目入库（保留已有状态/AI备注）。"""
    conn = connect()
    _ensure_doubt(conn)
    rows = conn.execute(
        "SELECT data FROM documents WHERE kind='复核清单'"
    ).fetchall()
    found = {}
    for r in rows:
        d = json.loads(r["data"] or "{}")
        texts = [d.get("preamble", "")] + list((d.get("sections") or {}).values())
        for t in texts:
            for line in t.splitlines():
                m = _DOUBT_RE.search(line)
                if m:
                    qid, region, year, kp, desc = m.groups()
                    found[qid] = (region, year, kp.strip(), desc.strip())
    new = 0
    for qid, (region, year, kp, desc) in found.items():
        cur = conn.execute(
            "INSERT OR IGNORE INTO doubts(qid,region,year,kaodian_path,descr) VALUES(?,?,?,?,?)",
            (qid, region, year, kp, desc),
        )
        new += cur.rowcount
    conn.commit()
    total = conn.execute("SELECT COUNT(*) c FROM doubts").fetchone()["c"]
    pending = conn.execute(
        "SELECT COUNT(*) c FROM doubts WHERE status='pending'"
    ).fetchone()["c"]
    conn.close()
    return {"total": total, "pending": pending, "new": new}


def list_doubts(status: str = "", page: int = 1, page_size: int = 30):
    conn = connect()
    _ensure_doubt(conn)
    where, args = "", ()
    if status:
        where, args = "WHERE status=?", (status,)
    rows = conn.execute(
        f"SELECT * FROM doubts {where} ORDER BY ts DESC, qid LIMIT ? OFFSET ?",
        args + (page_size, (page - 1) * page_size),
    ).fetchall()
    total = conn.execute(f"SELECT COUNT(*) c FROM doubts {where}", args).fetchone()["c"]
    counts = {
        r["status"]: r["c"]
        for r in conn.execute("SELECT status, COUNT(*) c FROM doubts GROUP BY status")
    }
    conn.close()
    return [dict(r) for r in rows], total, counts


def set_doubt_status(qid: str, status: str):
    conn = connect()
    _ensure_doubt(conn)
    conn.execute(
        "UPDATE doubts SET status=?, ts=? WHERE qid=?",
        (status, time.time(), qid),
    )
    conn.commit()
    conn.close()


def set_doubt_ai(qid: str, note: str):
    conn = connect()
    _ensure_doubt(conn)
    conn.execute(
        "UPDATE doubts SET ai_note=?, ts=? WHERE qid=?", (note, time.time(), qid)
    )
    conn.commit()
    conn.close()


# ---------------- AI 讲解缓存 ----------------

def _ensure_explain_cache(conn: sqlite3.Connection):
    conn.execute(
        """CREATE TABLE IF NOT EXISTS explain_cache(
            doc_id INTEGER, qid TEXT DEFAULT '', mode TEXT, stuck_key TEXT,
            content TEXT, ts REAL,
            PRIMARY KEY(doc_id, mode, stuck_key))"""
    )


def get_explain_cache(doc_id: int, mode: str, stuck_key: str) -> str | None:
    conn = connect()
    _ensure_explain_cache(conn)
    row = conn.execute(
        "SELECT content FROM explain_cache WHERE doc_id=? AND mode=? AND stuck_key=?",
        (doc_id, mode, stuck_key),
    ).fetchone()
    conn.close()
    return row["content"] if row else None


def set_explain_cache(doc_id: int, mode: str, stuck_key: str, content: str):
    conn = connect()
    _ensure_explain_cache(conn)
    conn.execute(
        f"""INSERT OR REPLACE INTO explain_cache(doc_id,qid,mode,stuck_key,content,ts)
           VALUES(?,{_QID_OF_DOC},?,?,?,?)""",
        (doc_id, doc_id, mode, stuck_key, content, time.time()),
    )
    conn.commit()
    conn.close()


def get_related_brief(rel_paths: list[str]) -> list[dict]:
    if not rel_paths:
        return []
    conn = connect()
    qs = ",".join("?" * len(rel_paths))
    rows = conn.execute(
        f"SELECT {_LIST_COLS} FROM documents WHERE path IN ({qs})", rel_paths
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ---------------- 静态题库查询缓存（手机端切页提速） ----------------
# facets / 考点树只依赖题库内容，与个人作答无关。完整题库（7 万题）上每次切页
# 重算 facets 实测 2.1s（冷盘 20s+），其中 `_eff_module_sql()` 对全表逐行读
# `data` 大字段做 json_extract 是主因。这里按「题库文件签名（含 WAL）」缓存，
# 题库被替换或写入后签名变化自动失效；返回值做深拷贝，避免调用方改动缓存。
_STATIC_QUERY_CACHE: dict[tuple, tuple[tuple, object]] = {}
_STATIC_QUERY_LOCK = threading.Lock()


def _docs_db_path() -> Path:
    """承载 documents 的题库文件：桌面 split 为 content.db，其余（手机/legacy）为 DB_PATH。"""
    return Path(CONTENT_DB_PATH) if split_enabled() else Path(DB_PATH)


def _docs_db_sig() -> tuple:
    p = _docs_db_path()
    try:
        st = p.stat()
        parts: list = [str(p), st.st_mtime_ns, st.st_size]
    except OSError:
        return (str(p), 0, 0, 0, 0)
    wal = Path(str(p) + "-wal")
    try:
        ws = wal.stat()
        parts += [ws.st_mtime_ns, ws.st_size]
    except OSError:
        parts += [0, 0]
    return tuple(parts)


def _static_cached(key: tuple, compute):
    sig = _docs_db_sig()
    full_key = (_docs_db_path().as_posix(),) + key
    with _STATIC_QUERY_LOCK:
        hit = _STATIC_QUERY_CACHE.get(full_key)
        if hit is not None and hit[0] == sig:
            return copy.deepcopy(hit[1])
    out = compute()
    with _STATIC_QUERY_LOCK:
        _STATIC_QUERY_CACHE[full_key] = (sig, out)
    return copy.deepcopy(out)


def clear_static_query_cache() -> None:
    """清空静态题库查询缓存（题库导入/替换后可显式调用）。"""
    with _STATIC_QUERY_LOCK:
        _STATIC_QUERY_CACHE.clear()


def _compute_facets() -> dict:
    conn = connect()
    try:
        def vals(col):
            return [
                r[col]
                for r in conn.execute(
                    f"SELECT DISTINCT {col} FROM documents WHERE {col}!='' ORDER BY {col}"
                )
            ]

        # 先用覆盖索引按原始 module 聚合（不读 data 大字段），再只对「常识判断」
        # 读 data 拆分政治理论；避免全表 json_extract。
        mod_counts = {
            r["module"]: r["c"]
            for r in conn.execute(
                "SELECT module, COUNT(*) c FROM documents "
                "WHERE module!='' GROUP BY module")
        }
        if mod_counts.get("常识判断"):
            split = {
                (r["s"] or ""): r["c"]
                for r in conn.execute(
                    "SELECT json_extract(data,'$.src') s, COUNT(*) c FROM documents "
                    "WHERE module='常识判断' AND json_valid(data) GROUP BY s")
            }
            pt = split.get(POLITICAL_SRC, 0)
            if pt:
                rest = mod_counts["常识判断"] - pt
                if rest > 0:
                    mod_counts["常识判断"] = rest
                else:
                    mod_counts.pop("常识判断", None)
                mod_counts[POLITICAL_THEORY] = pt
        out = {
            "modules": sorted(mod_counts),
            "module_counts": mod_counts,
            "daclass": vals("daclass"),
            "regions": vals("region"),
            "years": vals("year"),
            "kinds": vals("kind"),
        }
        counts = {
            r["kind"] or "未分类": r["c"]
            for r in conn.execute("SELECT kind, COUNT(*) c FROM documents GROUP BY kind")
        }
        out["counts"] = counts
        return out
    finally:
        conn.close()


def facets() -> dict:
    return _static_cached(("facets",), _compute_facets)


def library_summary() -> dict:
    """题库家底：文档总量、各类占比、真题模块分布。

    答疑要回答「题库一共多少题」这类关于库自身的元问题；数字必须现查，
    不能在提示词里写死——题库一扩容，写死的数字就变成假话。
    """
    conn = connect()
    total = conn.execute("SELECT COUNT(*) c FROM documents").fetchone()["c"]
    counts = {
        r["kind"] or "未分类": r["c"]
        for r in conn.execute("SELECT kind, COUNT(*) c FROM documents GROUP BY kind")
    }
    modules = [
        {"module": r["m"], "c": r["c"]}
        for r in conn.execute(
            f"SELECT {_eff_module_sql()} m, COUNT(*) c FROM documents "
            "WHERE kind='真题' AND module!='' GROUP BY m ORDER BY c DESC")
    ]
    conn.close()
    return {"total": total, "by_kind": counts, "modules": modules}


def add_answer(doc_id: int, selected: str, correct: bool | None, ms: int,
               guessed: bool = False) -> dict:
    """写入一次作答。

    correct 为三态：True/False 正常判分；None 表示题库缺正确选项，作答记录
    保留但不参与判分、错题本、掌握度与复习排期。SQLite 里以 NULL 落库，
    现有 SUM(correct) / correct=0/1 查询天然把它排除在“对/错”之外。
    """
    graded = correct is not None
    conn = connect()
    prev = conn.execute(
        """SELECT MAX(CASE WHEN correct=0 THEN id END) lw,
                  MAX(CASE WHEN correct=1 THEN id END) lr
           FROM answers WHERE doc_id=?""",
        (doc_id,)).fetchone()
    conn.execute(
        f"""INSERT INTO answers(doc_id,qid,selected,correct,ms,created_at,guessed)
           VALUES(?,{_QID_OF_DOC},?,?,?,?,?)""",
        (doc_id, doc_id, selected, int(correct) if graded else None,
         ms, time.time(), int(guessed)),
    )
    # F-4 此前最后一次是错的，本次答对 → 错题歼灭；未判分不算“答对”
    annihilated = bool(graded and correct and (prev["lw"] or 0) > (prev["lr"] or 0))
    conn.commit()
    conn.close()
    if graded:
        # 蒙对也按"未掌握"处理：回第 1 档复习
        _schedule_review(doc_id, bool(correct) and not bool(guessed))
        # 自适应推题：更新该题掌握度（蒙对按答错处理，与复习档位口径一致）
        update_mastery(doc_id, bool(correct) and not bool(guessed))
    return {"annihilated": annihilated, "graded": graded}


def _resolved_doc_sql(record: str) -> str:
    """个人记录对应的当前题目 id；失联的非空 qid 不回退到数字 id。"""
    return f"""CASE WHEN COALESCE({record}.qid,'')='' THEN {record}.doc_id
        ELSE COALESCE(
            (SELECT id FROM documents WHERE id={record}.doc_id AND qid={record}.qid),
            (SELECT MIN(id) FROM documents WHERE qid={record}.qid)) END"""


def _progress_key_sql(table: str, document: str = "d") -> str:
    """当前题目的个人记录键：稳定题号优先，空题号旧记录才按数字 id 兼容。"""
    if table not in {"review_plan", "mastery"}:
        raise ValueError(table)
    return f"""COALESCE(
        (SELECT p.doc_id FROM {table} p
         WHERE p.doc_id={document}.id AND p.qid={document}.qid AND p.qid<>''),
        (SELECT p.doc_id FROM {table} p
         WHERE p.qid={document}.qid AND p.qid<>''
         ORDER BY p.doc_id LIMIT 1),
        (SELECT p.doc_id FROM {table} p
         WHERE p.doc_id={document}.id AND COALESCE(p.qid,'')=''))"""


def _progress_target(conn: sqlite3.Connection, table: str,
                     doc_id: int) -> tuple[int, str, sqlite3.Row | None]:
    """在写事务内解析记录；数字键冲突时保留旧题进度，分配空闲负数键。

    doc_id 仍是兼容存储键；非空 qid 才决定记录归属。负数键仅在旧 id
    被另一题占用时使用，读取时必须解析成当前 documents.id，不能直接返回。
    """
    key_sql = _progress_key_sql(table)
    doc = conn.execute("SELECT qid FROM documents WHERE id=?", (doc_id,)).fetchone()
    qid = str(doc["qid"] or "") if doc else ""
    row = conn.execute(
        f"SELECT * FROM {table} WHERE doc_id=(SELECT {key_sql} "
        "FROM documents d WHERE d.id=?)", (doc_id,)).fetchone()
    if row is None and not doc:
        # 兼容尚未导入题库的旧空题号记录；非空题号绝不能串给不存在的题。
        row = conn.execute(
            f"SELECT * FROM {table} WHERE doc_id=? AND COALESCE(qid,'')=''",
            (doc_id,)).fetchone()
    if row is not None:
        return int(row["doc_id"]), qid, row
    occupied = conn.execute(
        f"SELECT 1 FROM {table} WHERE doc_id=?", (doc_id,)).fetchone()
    key = doc_id
    if occupied:
        key = conn.execute(
            f"SELECT MIN(-1, COALESCE(MIN(doc_id), 0)-1) FROM {table}"
        ).fetchone()[0]
    return int(key), qid, None


def _schedule_review(doc_id: int, correct: bool) -> None:
    """艾宾浩斯间隔复习：答错回 1 天档；答对升档 1→2→4→7→15→30 天，毕业出计划。"""
    DAY = 86400.0
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        key, qid, r = _progress_target(conn, "review_plan", doc_id)
        if correct and r:
            stage = r["stage"] + 1
            if stage > len(EBBINGHAUS_DAYS):
                conn.execute("DELETE FROM review_plan WHERE doc_id=?", (key,))
            else:
                due = time.time() + EBBINGHAUS_DAYS[stage - 1] * DAY
                conn.execute(
                    "UPDATE review_plan SET stage=?, due_at=?, qid=? WHERE doc_id=?",
                    (stage, due, qid, key))
        elif not correct:
            conn.execute(
                "INSERT OR REPLACE INTO review_plan(doc_id,qid,stage,due_at) VALUES(?,?,?,?)",
                (key, qid, 1, time.time() + EBBINGHAUS_DAYS[0] * DAY))
        conn.commit()
    finally:
        conn.close()
    # 顺手重算本题难度
    _recompute_difficulty(doc_id)


def due_reviews() -> list[dict]:
    """今日到期待复习的真题。"""
    conn = connect()
    cols = ",".join("d." + c for c in _LIST_COLS.split(","))
    try:
        # 重建题库后数字 id 可能被别题复用；有 qid 时只按稳定题号找回。
        # 重复 qid 优先保留原行，否则选最小 id，避免一条计划展开成多题。
        rows = conn.execute(
            f"""SELECT {cols}, p.stage FROM review_plan p
                JOIN documents d ON d.id={_resolved_doc_sql('p')}
                WHERE p.due_at <= ? ORDER BY p.due_at, p.doc_id""",
            (time.time(),),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _due_review_count(conn: sqlite3.Connection, now: float) -> int:
    """统计与复习列表同口径，失联记录保留在库中但不计入可复习题数。"""
    return conn.execute(
        f"SELECT COUNT(*) FROM review_plan p "
        f"JOIN documents d ON d.id={_resolved_doc_sql('p')} WHERE p.due_at<=?",
        (now,)).fetchone()[0]


def set_wrong_reason(doc_id: int, reason: str) -> None:
    """写入/清空用户手填错因（不覆盖 AI 结构化归因字段）。"""
    conn = connect()
    if reason:
        conn.execute(
            f"""INSERT INTO wrong_reasons(doc_id, qid, reason, updated_at)
               VALUES(?,{_QID_OF_DOC},?,?)
               ON CONFLICT(doc_id) DO UPDATE SET
                   qid=excluded.qid, reason=excluded.reason,
                   updated_at=excluded.updated_at""",
            (doc_id, doc_id, reason, time.time()),
        )
    else:
        conn.execute(
            "UPDATE wrong_reasons SET reason='', updated_at=? WHERE doc_id=?",
            (time.time(), doc_id),
        )
    conn.commit()
    conn.close()


def set_wrong_ai(doc_id: int, category: str, specific: str = "",
                 kaodian: str = "", advice: str = "") -> None:
    """写入 AI 结构化归因（错因 2.0），不覆盖用户手填 reason。"""
    conn = connect()
    conn.execute(
        f"""INSERT INTO wrong_reasons(doc_id, qid, reason, updated_at,
                                     ai_category, ai_specific, ai_kaodian, ai_advice)
           VALUES(?,{_QID_OF_DOC}, '', ?, ?, ?, ?, ?)
           ON CONFLICT(doc_id) DO UPDATE SET
               qid=excluded.qid,
               ai_category=excluded.ai_category,
               ai_specific=excluded.ai_specific,
               ai_kaodian=excluded.ai_kaodian,
               ai_advice=excluded.ai_advice,
               updated_at=excluded.updated_at""",
        (doc_id, doc_id, time.time(), category, specific, kaodian, advice),
    )
    conn.commit()
    conn.close()


def wrong_reason_map() -> dict:
    conn = connect()
    rows = conn.execute("SELECT doc_id, reason FROM wrong_reasons").fetchall()
    conn.close()
    return {r["doc_id"]: r["reason"] for r in rows}


def wrong_reason_ai_map() -> dict:
    """doc_id -> AI 结构化归因（仅返回有 AI 分类的记录）。"""
    conn = connect()
    rows = conn.execute(
        """SELECT doc_id, ai_category, ai_specific, ai_kaodian, ai_advice
           FROM wrong_reasons WHERE COALESCE(ai_category,'') != ''"""
    ).fetchall()
    conn.close()
    return {r["doc_id"]: {
        "category": r["ai_category"], "specific": r["ai_specific"],
        "kaodian": r["ai_kaodian"], "advice": r["ai_advice"]} for r in rows}


def wrong_reason_distribution(conn: sqlite3.Connection | None = None) -> list[dict]:
    """错因分布（错因 2.0）：优先用户手填 reason，其次 AI 分类，最后「未标注」。

    `conn` 可传入调用方已开好的连接（`stats_overview()` 就是这么用的）：本函数
    单独被 API 调用时连接开销无所谓，但它嵌在 `/api/stats` 里时，重新 connect()
    要再走一遍 attach + 建视图，实测多花 30ms。
    """
    own = conn is None
    if own:
        conn = connect()
    # 口径必须与错题本列表（list_wrong_book）完全一致：只看真题、排除已移出。
    # 否则同一页面里圆环写「10000 道错题」、列表写「共 5641 道」，两个数打架。
    _ensure_wrong_dismissed(conn)
    rows = conn.execute(
        """SELECT CASE
                    WHEN COALESCE(w.reason,'') != '' THEN w.reason
                    WHEN COALESCE(w.ai_category,'') != '' THEN w.ai_category
                    ELSE '未标注' END AS r,
                  COUNT(*) c
           FROM (SELECT doc_id, MAX(id) mid FROM answers GROUP BY doc_id) s
           JOIN answers a ON a.id = s.mid AND a.correct = 0
           JOIN documents d ON d.id = s.doc_id AND d.kind = '真题'
           LEFT JOIN wrong_reasons w ON w.doc_id = s.doc_id
           WHERE s.doc_id NOT IN (SELECT doc_id FROM wrong_dismissed)
           GROUP BY r ORDER BY c DESC""").fetchall()
    if own:
        conn.close()
    return [{"reason": r["r"], "c": r["c"]} for r in rows]


def get_material_profile(material_fp: str) -> dict | None:
    """按指纹找材料档案，返回口径/陷阱/小题群关系。"""
    if not material_fp:
        return None
    conn = connect()
    row = conn.execute(
        "SELECT data FROM documents WHERE kind='材料' AND material_fp=? LIMIT 1",
        (material_fp,),
    ).fetchone()
    conn.close()
    if not row:
        return None
    d = json.loads(row["data"] or "{}")
    return {
        "koujing": d.get("koujing", ""),
        "traps": d.get("traps", ""),
        "relations": d.get("relations", ""),
        "theme": d.get("theme", ""),
    }


def get_user_history(doc_id: int) -> dict:
    """用户在该题上的历史表现：作答次数/错误数/最近错选/错因标签。"""
    conn = connect()
    s = conn.execute(
        "SELECT COUNT(*) tries, SUM(correct=0) wrongs FROM answers WHERE doc_id=?",
        (doc_id,),
    ).fetchone()
    last = conn.execute(
        "SELECT selected, correct FROM answers WHERE doc_id=? ORDER BY id DESC LIMIT 1",
        (doc_id,),
    ).fetchone()
    reason = conn.execute(
        "SELECT reason FROM wrong_reasons WHERE doc_id=?", (doc_id,)
    ).fetchone()
    conn.close()
    return {
        "tries": s["tries"] or 0,
        "wrongs": s["wrongs"] or 0,
        "last_selected": last["selected"] if last else "",
        "reason": reason["reason"] if reason else "",
    }


def set_mark(doc_id: int, mark: str) -> None:
    conn = connect()
    if mark:
        conn.execute(
            f"INSERT OR REPLACE INTO marks(doc_id,qid,mark,updated_at)"
            f" VALUES(?,{_QID_OF_DOC},?,?)",
            (doc_id, doc_id, mark, time.time()),
        )
    else:
        conn.execute("DELETE FROM marks WHERE doc_id=?", (doc_id,))
    conn.commit()
    conn.close()


def add_speed_round(config: dict, total: int, correct: int, avg_ms: int, details: list | None = None) -> None:
    conn = connect()
    cur = conn.execute(
        "INSERT INTO speed_rounds(config,total,correct,avg_ms,created_at) VALUES(?,?,?,?,?)",
        (json.dumps(config, ensure_ascii=False), total, correct, avg_ms, time.time()),
    )
    if details:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS speed_items(
                round_id INTEGER, qtype TEXT, correct INTEGER, ms REAL)"""
        )
        rid = cur.lastrowid
        conn.executemany(
            "INSERT INTO speed_items(round_id,qtype,correct,ms) VALUES(?,?,?,?)",
            [(rid, d.get("type", ""), 1 if d.get("correct") else 0, d.get("ms", 0)) for d in details],
        )
    conn.commit()
    conn.close()


def speed_best_check(key: str, total_ms: int) -> dict:
    """同配置一轮总用时与个人纪录比较；破纪录则更新。"""
    total_ms = max(0, int(total_ms))
    conn = connect()
    row = conn.execute("SELECT best_ms FROM speed_best WHERE key=?", (key,)).fetchone()
    prev = row["best_ms"] if row else None
    broken = prev is None or total_ms < prev
    if broken:
        conn.execute(
            "INSERT OR REPLACE INTO speed_best(key,best_ms,created_at) VALUES(?,?,?)",
            (key, total_ms, time.time()))
        conn.commit()
    conn.close()
    return {"new_record": bool(broken and prev is not None),
            "first": prev is None,
            "best_ms": total_ms if broken else prev}


# ---------------- 番茄钟专注时长 ----------------

def add_focus(seconds: int) -> int:
    """累计今日专注秒数，返回今日累计值。"""
    seconds = int(seconds)
    if seconds <= 0:
        return focus_today()
    day = time.strftime("%Y-%m-%d")
    conn = connect()
    conn.execute(
        """INSERT INTO focus_log(day,seconds) VALUES(?,?)
           ON CONFLICT(day) DO UPDATE SET seconds=seconds+excluded.seconds""",
        (day, seconds))
    conn.commit()
    row = conn.execute("SELECT seconds FROM focus_log WHERE day=?", (day,)).fetchone()
    conn.close()
    return row["seconds"]


def focus_today() -> int:
    day = time.strftime("%Y-%m-%d")
    conn = connect()
    row = conn.execute("SELECT seconds FROM focus_log WHERE day=?", (day,)).fetchone()
    conn.close()
    return row["seconds"] if row else 0


def speed_type_stats() -> list[dict]:
    """分题型聚合：轮数、总题、正确数、正确率、平均用时。"""
    conn = connect()
    try:
        rows = conn.execute(
            """SELECT qtype,
                      COUNT(*) n,
                      SUM(correct) ok,
                      AVG(ms) avg_ms
               FROM speed_items GROUP BY qtype"""
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []
    conn.close()
    out = []
    for r in rows:
        out.append({
            "type": r["qtype"],
            "n": r["n"],
            "ok": r["ok"],
            "rate": round(r["ok"] / r["n"] * 100) if r["n"] else 0,
            "avg_s": round(r["avg_ms"] / 1000, 1),
        })
    return out


def speed_history(limit: int = 50) -> list[dict]:
    conn = connect()
    rows = conn.execute(
        "SELECT * FROM speed_rounds ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["config"] = json.loads(d["config"])
        out.append(d)
    conn.close()
    return out


# ---------------- 资料分析列式专项 ----------------

def add_formula_round(config: dict, total: int, correct: int, avg_ms: int,
                      details: list | None = None) -> None:
    conn = connect()
    cur = conn.execute(
        "INSERT INTO formula_rounds(config,total,correct,avg_ms,created_at) VALUES(?,?,?,?,?)",
        (json.dumps(config, ensure_ascii=False), total, correct, avg_ms, time.time()),
    )
    if details:
        rid = cur.lastrowid
        conn.executemany(
            "INSERT INTO formula_items(round_id,qtype,correct,ms) VALUES(?,?,?,?)",
            [(rid, d.get("type", ""), 1 if d.get("correct") else 0, d.get("ms", 0))
             for d in details],
        )
    conn.commit()
    conn.close()


def formula_type_stats() -> list[dict]:
    """分题型聚合：总题、正确数、正确率、平均用时。"""
    conn = connect()
    rows = conn.execute(
        """SELECT qtype, COUNT(*) n, SUM(correct) ok, AVG(ms) avg_ms
           FROM formula_items GROUP BY qtype"""
    ).fetchall()
    conn.close()
    out = []
    for r in rows:
        out.append({
            "type": r["qtype"],
            "n": r["n"],
            "ok": r["ok"],
            "rate": round(r["ok"] / r["n"] * 100) if r["n"] else 0,
            "avg_s": round((r["avg_ms"] or 0) / 1000, 1),
        })
    return out


def formula_history(limit: int = 50) -> list[dict]:
    conn = connect()
    rows = conn.execute(
        "SELECT * FROM formula_rounds ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["config"] = json.loads(d["config"] or "{}")
        out.append(d)
    conn.close()
    return out


# ---------------- 学习数据（错题本 / 收藏 / 统计 / 组卷） ----------------

def list_marks() -> list[dict]:
    """所有收藏标记的题目。"""
    conn = connect()
    cols = ",".join("d." + c for c in _LIST_COLS.split(","))
    rows = conn.execute(
        f"""SELECT {cols}, m.mark, m.updated_at
            FROM marks m JOIN documents d ON d.id = m.doc_id
            ORDER BY m.updated_at DESC"""
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def _ensure_wrong_dismissed(conn: sqlite3.Connection) -> None:
    """惰性创建「移出错题本」表（doc_id 为本人库内题目 id）。"""
    conn.execute(
        """CREATE TABLE IF NOT EXISTS wrong_dismissed(
            doc_id INTEGER PRIMARY KEY,
            created_at REAL DEFAULT 0)"""
    )


def list_wrong_book(limit: int = 0) -> list[dict]:
    """错题本：最近答过且最后一次答错的题（含次数统计）。

    已被用户「移出错题本」的题不计入（wrong_dismissed 表）。
    `limit<=0` 表示不分页（兼容旧前端一次性拉全量）。
    """
    conn = connect()
    _ensure_wrong_dismissed(conn)
    # 只取列表需要的 12 列：`d.*` 会把 72MB 的 `data`（整题 JSON）一并读出来，
    # 5641 行错题实测 583ms，其中 90% 是搬运这 30MB 数据；正确答案改由
    # `json_each` 在库内就地取（只回传一个 label），实测 583ms→58ms。
    try:
        lim = int(limit)
    except (TypeError, ValueError):
        lim = 0
    limit_sql = "" if lim <= 0 else f" LIMIT {min(lim, 5000)}"
    rows = conn.execute(
        f"""SELECT {",".join("d." + c for c in _LIST_COLS.split(","))},
                   a.selected AS last_selected, a.ms AS last_ms,
                   a.created_at AS last_at, s.tries, s.wrongs,
                   (SELECT o.value ->> 'label' FROM json_each(
                        CASE WHEN json_valid(d.data)
                             THEN json_extract(d.data, '$.options') END) o
                     WHERE o.value ->> 'correct' IN (1, 'true')
                     LIMIT 1) AS answer
            FROM documents d
            JOIN answers a ON a.doc_id = d.id
            JOIN (SELECT doc_id, COUNT(*) tries, SUM(correct=0) wrongs, MAX(id) max_id
                  FROM answers GROUP BY doc_id) s
              ON s.doc_id = d.id AND a.id = s.max_id
            WHERE a.correct = 0 AND d.kind = '真题'
              AND d.id NOT IN (SELECT doc_id FROM wrong_dismissed)
            ORDER BY a.created_at DESC{limit_sql}"""
    ).fetchall()
    # 变式歼灭标记（annihilations 表由 variant.finish_annihilation 惰性创建）
    try:
        anni_rows = conn.execute("SELECT doc_id FROM annihilations").fetchall()
        anni_ids = {r["doc_id"] for r in anni_rows}
    except sqlite3.Error:
        anni_ids = set()
    out = []
    for r in rows:
        d = {k: r[k] for k in _LIST_COLS.split(",") if k in r.keys()}
        d.update({
            "last_selected": r["last_selected"], "last_ms": r["last_ms"],
            "last_at": r["last_at"], "tries": r["tries"], "wrongs": r["wrongs"],
            "annihilated": r["id"] in anni_ids,
            # 正确答案已在 SQL 里用 json_each 就地取好，不再反序列化 data
            "answer": r["answer"] or "",
        })
        out.append(d)
    conn.close()
    return out


def dismiss_wrong_book(doc_id: int) -> bool:
    """把一道题移出错题本（仅影响错题本展示，不动答题记录）。"""
    conn = connect()
    _ensure_wrong_dismissed(conn)
    conn.execute(
        "INSERT OR REPLACE INTO wrong_dismissed(doc_id, created_at) VALUES(?, ?)",
        (int(doc_id), time.time()),
    )
    conn.commit()
    conn.close()
    return True


def restore_wrong_book(doc_id: int) -> bool:
    """把一道题重新放回错题本。"""
    conn = connect()
    _ensure_wrong_dismissed(conn)
    cur = conn.execute("DELETE FROM wrong_dismissed WHERE doc_id=?", (int(doc_id),))
    conn.commit()
    conn.close()
    return cur.rowcount > 0


def list_wrong_dismissed() -> list[int]:
    """已移出错题本的 doc_id 列表。"""
    conn = connect()
    _ensure_wrong_dismissed(conn)
    rows = conn.execute("SELECT doc_id FROM wrong_dismissed ORDER BY created_at DESC").fetchall()
    conn.close()
    return [r["doc_id"] for r in rows]


# ---------------- 掌握度（自适应推题 1.1 / 知识图谱 1.4） ----------------

MASTERY_DEFAULT = 0.5          # 初始掌握度
MASTERY_UP = 0.15              # 答对加分
MASTERY_DOWN = 0.25            # 答错扣分
MASTERY_DECAY_PER_DAY = 0.02   # 未复习衰减速度
MASTERY_DECAY_AFTER_DAYS = 7   # 超过 N 天未复习才开始衰减
# 自适应组卷的权重下限：已掌握的题也保留一点被抽中概率，避免"会的永远不再出现"。
MASTERY_WEIGHT_FLOOR = 0.05
# 考点图谱分页的安全默认上限：不传 limit 时取这么多条。
# 题库有上万条考点（99%+ 未练），裸调 /api/mastery 会返回 ~1.45MB；
# 任何新客户端忘记传 limit 都会让手机端一次渲染上万行直接卡死。
MASTERY_PAGE_DEFAULT = 300
# 掌握度衰减的执行策略（建议9）：先按批同步跑，超过预算就把剩余批次丢后台。
# /api/stats 每次都会触发衰减（内部 1 小时节流），题库涨大后首次衰减可能很慢，
# 不能让统计接口跟着一起卡住。
DECAY_BATCH = 500              # 每批处理的题数
DECAY_BUDGET_MS = 200          # 同步阶段最多占用的毫秒数，超出即转后台


def _ensure_mastery(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS mastery(
            doc_id INTEGER PRIMARY KEY,
            qid TEXT DEFAULT '',
            score REAL DEFAULT 0.5,
            updated_at REAL DEFAULT 0,
            correct_streak INTEGER DEFAULT 0)"""
    )


def update_mastery(doc_id: int, is_correct: bool) -> float:
    """更新单题掌握度：答对 +0.15（连对加成，最多再 +0.1），答错 -0.25，夹在 0~1。"""
    conn = connect()
    try:
        _ensure_mastery(conn)
        conn.execute("BEGIN IMMEDIATE")
        key, qid, row = _progress_target(conn, "mastery", int(doc_id))
        score = float(row["score"]) if row else MASTERY_DEFAULT
        streak = int(row["correct_streak"]) if row else 0
        if is_correct:
            streak += 1
            bonus = 0.02 * min(streak - 1, 5)
            score = min(1.0, score + MASTERY_UP + bonus)
        else:
            streak = 0
            score = max(0.0, score - MASTERY_DOWN)
        conn.execute(
            "INSERT OR REPLACE INTO mastery(doc_id,qid,score,updated_at,correct_streak) "
            "VALUES(?,?,?,?,?)", (key, qid, score, time.time(), streak))
        conn.commit()
        return score
    finally:
        conn.close()


_last_decay_at = 0.0
# 后台衰减批次（建议9）：同一时间只允许一个在跑，避免多次触发互相打架
_decay_bg_lock = threading.Lock()
_decay_bg_thread: threading.Thread | None = None


def _decay_rows(conn: sqlite3.Connection, rows: list, now: float,
                deadline: float | None = None) -> tuple[int, int]:
    """对一批 mastery 行做衰减并写回。

    返回 `(调整条数, 实际处理条数)`。`deadline` 是 `time.perf_counter()` 时间点，
    超过它就提前收工——按行判定（而不是按批）才能真正把同步阶段的耗时框在预算内。
    """
    changed = 0
    done = 0
    for r in rows:
        days = int((now - (r["updated_at"] or now)) // 86400)
        if days > MASTERY_DECAY_AFTER_DAYS:
            eff = min(days - MASTERY_DECAY_AFTER_DAYS, 60)  # 封顶，避免一次衰减到底
            new_score = max(0.0, float(r["score"]) - eff * MASTERY_DECAY_PER_DAY)
            if abs(new_score - float(r["score"])) >= 1e-9:
                result = conn.execute(
                    "UPDATE mastery SET score=?, updated_at=? WHERE doc_id=? "
                    "AND score=? AND updated_at IS ?",
                    (new_score, now, r["doc_id"], r["score"], r["updated_at"]),
                )
                changed += result.rowcount
        done += 1
        if deadline is not None and time.perf_counter() > deadline:
            break
    return changed, done


def _log_decay(elapsed_ms: float, changed: int, total: int, *,
               deferred: int = 0, background: bool = False,
               budget_ms: float | None = None) -> None:
    """衰减耗时日志（建议9）。题库扩大后能直接从日志看出是否触发后台分批。"""
    tag = "后台批次" if background else "同步阶段"
    msg = (f"  [decay] 掌握度衰减·{tag}：调整 {changed}/{total} 题，"
           f"耗时 {elapsed_ms:.1f}ms")
    if deferred:
        b = DECAY_BUDGET_MS if budget_ms is None else budget_ms
        msg += f"（超出 {b:g}ms 预算，剩余 {deferred} 题转后台）"
    log.info("%s", msg.strip())


def _decay_worker(rows: list, now: float, attempts: int = 3) -> None:
    """后台分批跑完剩余的衰减（每次尝试都开新连接，失败可安全重试）。

    为什么需要重试：WAL 下「最后一个连接关闭」会 checkpoint 并**删除** `-wal`/`-shm`。
    如果主线程此刻正好在收尾、而后台连接还映射着已被删掉的 `-shm`，写操作会得到
    `attempt to write a readonly database`。这是瞬时状态，换一条新连接重试即可；
    衰减本身是幂等的（按 `updated_at` 重算），重试不会重复扣分。
    """
    global _decay_bg_thread
    last_err: Exception | None = None
    try:
        for k in range(max(1, attempts)):
            try:
                t0 = time.perf_counter()
                conn = connect()
                try:
                    _ensure_mastery(conn)
                    changed = 0
                    for i in range(0, len(rows), DECAY_BATCH):
                        c, _done = _decay_rows(conn, rows[i:i + DECAY_BATCH], now)
                        changed += c
                        conn.commit()
                finally:
                    conn.close()
                _log_decay((time.perf_counter() - t0) * 1000, changed, len(rows),
                           background=True)
                return
            except sqlite3.OperationalError as e:
                last_err = e
                if k == 0:
                    # 让这个 WAL 竞态在日志里可见（否则会被重试悄悄掩盖）
                    log.warning("后台衰减批次遇到瞬时错误，换连接重试：%r", e)
                time.sleep(0.15 * (k + 1))
        log.error("后台衰减失败（已重试 %s 次，不影响接口）：%r db=%s",
                  attempts, last_err, DB_PATH)
    except Exception as e:                          # noqa: BLE001
        log.error("后台衰减异常（不影响接口）：%r db=%s", e, DB_PATH)
    finally:
        # 只清理「自己这一条」：期间可能已有新批次被调度，不能把它的引用抹掉
        with _decay_bg_lock:
            if _decay_bg_thread is threading.current_thread():
                _decay_bg_thread = None


def _schedule_decay_bg(rows: list, now: float) -> bool:
    """把剩余衰减丢到守护线程。已有批次在跑则跳过（下一小时再补）。"""
    global _decay_bg_thread
    with _decay_bg_lock:
        if _decay_bg_thread is not None and _decay_bg_thread.is_alive():
            return False
        t = threading.Thread(target=_decay_worker, args=(rows, now),
                             name="goshore-decay", daemon=True)
        _decay_bg_thread = t
        t.start()
        return True


def wait_decay_bg(timeout: float = 10.0) -> bool:
    """等待后台衰减跑完（测试与优雅退出用）。返回是否已结束。"""
    with _decay_bg_lock:
        t = _decay_bg_thread
    if t is None:
        return True
    t.join(timeout)
    return not t.is_alive()


def decay_mastery(force: bool = False, min_interval: float = 3600.0,
                  budget_ms: float | None = None) -> int:
    """按天数批量衰减长期未复习题目的掌握度（幂等，可重复调用）。

    以每题的 updated_at 为基准，每满一天衰减 MASTERY_DECAY_PER_DAY，
    最多衰减到 0。默认 1 小时内只真正执行一次（force=True 可强制）。
    返回**同步阶段**被调整的题数。

    执行策略（建议9）：按 DECAY_BATCH 分批同步执行，累计耗时一旦超过
    budget_ms（默认 DECAY_BUDGET_MS）就把剩余批次交给后台守护线程，
    保证 /api/stats 不会被首次大批量衰减拖住。整条链路的耗时都会打进日志。
    """
    global _last_decay_at
    now = time.time()
    if not force and now - _last_decay_at < min_interval:
        return 0
    _last_decay_at = now

    budget = DECAY_BUDGET_MS if budget_ms is None else float(budget_ms)
    t0 = time.perf_counter()
    deadline = t0 + budget / 1000.0
    rows: list = []
    pending: list = []
    changed = 0
    conn = connect()
    try:
        _ensure_mastery(conn)
        rows = conn.execute(
            "SELECT doc_id, score, updated_at FROM mastery").fetchall()
        for i in range(0, len(rows), DECAY_BATCH):
            chunk = rows[i:i + DECAY_BATCH]
            c, done = _decay_rows(conn, chunk, now, deadline)
            changed += c
            conn.commit()
            if done < len(chunk):            # 预算用尽，批内提前收工
                pending = rows[i + done:]
                break
            if time.perf_counter() > deadline:
                pending = rows[i + len(chunk):]
                break
    finally:
        conn.close()

    elapsed_ms = (time.perf_counter() - t0) * 1000
    if pending:
        _log_decay(elapsed_ms, changed, len(rows), deferred=len(pending),
                   budget_ms=budget)
        _schedule_decay_bg(pending, now)
    elif rows:
        _log_decay(elapsed_ms, changed, len(rows))
    return changed


def mastery_map() -> dict[int, float]:
    """doc_id -> 掌握度。"""
    conn = connect()
    try:
        _ensure_mastery(conn)
        rows = conn.execute(
            f"""SELECT d.id AS doc_id,m.score FROM documents d
                JOIN mastery m ON m.doc_id={_progress_key_sql('mastery')}
                UNION ALL
                SELECT doc_id,score FROM mastery m WHERE COALESCE(qid,'')=''
                AND NOT EXISTS(SELECT 1 FROM documents d WHERE d.id=m.doc_id)"""
        ).fetchall()
        return {int(r["doc_id"]): float(r["score"]) for r in rows}
    finally:
        conn.close()


def _allowed_exam_names(conn, target: str = "", paper: str = "",
                        year: str = "") -> list[str] | None:
    """目标/卷别/年度筛选后的卷名集合；未指定筛选时返回 None（不过滤）。

    与 list_exams 使用同一套残片归并：同一份卷的旧残片名不进入候选池，
    避免把「地市级」与「地市级网友回忆版」当成两套卷重复抽题。
    结果只依赖题库与筛选参数，按题库签名缓存（原先每次 6 万行 GROUP BY exam
    约 130ms，组卷/抽题每次都要算）。
    """
    if not (target or paper or year):
        return None

    def compute() -> list[str]:
        rows = conn.execute(
            "SELECT exam, COUNT(*) c FROM documents WHERE kind='真题' AND exam!='' "
            "AND module NOT IN ('申论','综合分析') GROUP BY exam"
        ).fetchall()
        groups: dict[str, list] = {}
        for r in rows:
            groups.setdefault(_exam_key(r["exam"]), []).append(r)
        kept = []
        for group in groups.values():
            group.sort(key=lambda r: -r["c"])
            full = group[0]["c"]
            kept.append(group[0])
            kept.extend(r for r in group[1:] if r["c"] * 2 > full)
        return [
            r["exam"] for r in kept
            if exam_targets.exam_filter_match(r["exam"], target, paper, year)
        ]

    return _static_cached(("allowed_exam_names", target, paper, year), compute)


def _exam_in_clause(names: list[str] | None, col: str = "exam") -> tuple[str, tuple]:
    if names is None:
        return "", ()
    if not names:
        return " AND 0", ()
    return (f" AND {col} IN ({','.join('?' * len(names))})", tuple(names))


def _adaptive_base_pool(module: str, kaodian: str, target: str,
                        paper: str, year: str) -> list[tuple[int, str]]:
    """自适应候选基础池 `[(doc_id, qid)]`（只依赖题库与筛选参数，静态缓存）。"""
    def compute() -> list[tuple[int, str]]:
        conn = connect()
        try:
            where = ["kind='真题'"]
            args: list = []
            if module:
                frag, a = _module_where(module)
                where.append(frag)
                args.extend(a)
            if kaodian:
                where.append("kaodian=?")
                args.append(kaodian)
            names = _allowed_exam_names(conn, target, paper, year)
            if names is not None and not names:
                return []
            exam_sql, exam_args = _exam_in_clause(names)
            rows = conn.execute(
                f"SELECT id, qid FROM documents WHERE {' AND '.join(where)}{exam_sql}",
                tuple(args) + exam_args,
            ).fetchall()
            return [(int(r["id"]), str(r["qid"] or "")) for r in rows]
        finally:
            conn.close()
    return _static_cached(
        ("adaptive_base", module, kaodian, target, paper, year), compute)


def adaptive_pool(module: str = "", kaodian: str = "", target: str = "",
                  paper: str = "", year: str = "") -> list[tuple[int, float]]:
    """自适应组卷的候选池 `[(doc_id, 掌握度), ...]`。

    仅取真题（kind='真题'），module / kaodian 可选过滤；target/paper/year 按目标
    卷源范围过滤。抽签逻辑见 `weighted_sample()`——把「取数据」和「按权重抽签」
    拆开，是为了让加权规则能用统计型测试大规模验证（抽样不必反复开库）。

    性能：题库侧的 `(id, qid)` 池静态缓存；掌握度表通常很小，读进内存按
    `_progress_key_sql` 的三段优先级解析，避免 6 万行 LEFT JOIN 时每行跑
    3 个相关子查询（实测 636ms → 数十 ms）。
    """
    base = _adaptive_base_pool(module, kaodian, target, paper, year)
    if not base:
        return []
    conn = connect()
    try:
        _ensure_mastery(conn)
        by_id_qid: dict[tuple[int, str], float] = {}
        by_qid: dict[str, tuple[int, float]] = {}
        by_id_empty: dict[int, float] = {}
        for r in conn.execute("SELECT doc_id, qid, score FROM mastery"):
            did = int(r["doc_id"])
            qid = str(r["qid"] or "")
            sc = r["score"]
            if qid:
                by_id_qid[(did, qid)] = sc
                cur = by_qid.get(qid)
                if cur is None or did < cur[0]:
                    by_qid[qid] = (did, sc)
            else:
                by_id_empty[did] = sc
        protected = protected_doc_ids(conn)
    finally:
        conn.close()
    out: list[tuple[int, float]] = []
    for did, qid in base:
        if did in protected:
            continue
        sc = None
        if qid:
            sc = by_id_qid.get((did, qid))
            if sc is None:
                hit = by_qid.get(qid)
                sc = hit[1] if hit else None
        if sc is None:
            sc = by_id_empty.get(did)
        out.append((did, float(sc) if sc is not None else float(MASTERY_DEFAULT)))
    return out


def weighted_sample(pool: list[tuple[int, float]], n: int,
                    rng: random.Random | None = None) -> list[int]:
    """按「掌握度越低权重越大」无放回抽 n 个 doc_id（纯函数，不碰数据库）。

    权重 = `max(MASTERY_WEIGHT_FLOOR, 1 - 掌握度)`。抽签与数据库无关，因此可以
    用固定种子做上万次抽样，验证加权确实生效而不是退化成均匀随机。
    权重只在开头算一次，之后每抽中一个就从权重表移除并扣减总权重，
    避免每次抽样都重建 6 万长度的权重数组。
    """
    rnd = rng if rng is not None else random
    rest = list(pool)
    if not rest:
        return []
    n = max(1, min(int(n), len(rest)))
    weights = [max(MASTERY_WEIGHT_FLOOR, 1.0 - s) for _, s in rest]
    total = sum(weights)
    out: list[int] = []
    for _ in range(n):
        r = rnd.random() * total
        acc = 0.0
        pick = len(rest) - 1
        for i, w in enumerate(weights):
            acc += w
            if r <= acc:
                pick = i
                break
        out.append(rest.pop(pick)[0])
        total -= weights.pop(pick)
    return out


def adaptive_paper(module: str = "", n: int = 15, kaodian: str = "",
                   target: str = "", paper: str = "", year: str = "") -> list[int]:
    """自适应组卷：按掌握度加权抽样，掌握度越低越容易被抽中。

    - 仅从真题（kind='真题'）中抽；module / kaodian 可选过滤。
    - target/paper/year 限定目标卷源范围；范围内无题时不跨范围乱补。
    - 权重 = 1 - 掌握度，设 MASTERY_WEIGHT_FLOOR 下限避免已掌握题完全抽不到。
    - 加权无放回抽样，返回 doc_id 列表。
    - 池子里题不够时按「同考点大类 → 同模块 → 全库」补真题（不 AI 生成）。
    """
    ids = weighted_sample(adaptive_pool(module, kaodian, target, paper, year), n)
    if len(ids) < n:
        conn = connect()
        try:
            names = _allowed_exam_names(conn, target, paper, year)
            if names is None or names:
                ids.extend(_supplement_paper_ids(
                    conn, module, kaodian, n - len(ids), ids, names))
        finally:
            conn.close()
    return ids


def _kaodian_mastery_all(module: str = "") -> list[dict]:
    """考点级掌握度图谱全量计算：正确率、题量、最近练习时间、平均掌握度。

    未练过的考点也会返回（rate=None），便于前端标红提示。
    """
    conn = connect()
    _ensure_mastery(conn)
    mod_where, margs = (_module_where(module, "d") if module else ("", []))
    mod_where = f"AND {mod_where}" if mod_where else ""
    args = list(margs)
    # 考点维度：正确率/题量/最近练习（来自作答）
    #
    # 必须先把「作答 → 当前题目 id」解析成物化 CTE，再与 documents 等值 JOIN。
    # 若把 _resolved_doc_sql 的 CASE(子查询) 直接写进 JOIN ON，SQLite 用不上索引，
    # 只能拿 documents（真题 7 万行）做外层、对每条题号全表 SCAN answers（2 万行），
    # 约 14 亿次比较，接口永不返回（实测 >300s，#/review 一直转圈）。
    # MATERIALIZED 让 CASE 只按作答行算一遍；CROSS JOIN 固定「作答在前、题目在后」
    # 的连接顺序，保证每条作答都走 documents 主键检索（实测 7.1 万题/2 万答 0.2s）。
    stat: dict[tuple, dict] = {}
    for r in conn.execute(
        f"""WITH ans AS MATERIALIZED (
                SELECT a.correct, a.created_at, {_resolved_doc_sql('a')} AS rid
                FROM answers a)
            SELECT {_eff_module_sql('d')} module, d.kaodian,
                   SUM(CASE WHEN ans.correct IS NOT NULL THEN 1 ELSE 0 END) n,
                   SUM(CASE WHEN ans.correct=1 THEN 1 ELSE 0 END) ok,
                   MAX(ans.created_at) last_at
            FROM ans CROSS JOIN documents d ON d.id=ans.rid
            WHERE d.kind='真题' AND d.kaodian!='' {mod_where}
            GROUP BY {_eff_module_sql('d')}, d.kaodian""",
        args,
    ).fetchall():
        stat[(r["module"], r["kaodian"])] = {
            "n": r["n"], "ok": r["ok"] or 0, "last_at": r["last_at"]}
    # 考点维度：题量 + 平均掌握度（来自题库，含未练）
    total: dict[tuple, dict] = {}
    for r in conn.execute(
        f"""SELECT {_eff_module_sql('d')} module, d.kaodian, COUNT(*) q,
                   AVG(COALESCE(m.score, {MASTERY_DEFAULT})) am
            FROM documents d LEFT JOIN mastery m ON m.doc_id={_progress_key_sql('mastery')}
            WHERE d.kind='真题' AND d.kaodian!='' {mod_where}
            GROUP BY {_eff_module_sql('d')}, d.kaodian""",
        args,
    ).fetchall():
        total[(r["module"], r["kaodian"])] = {"q": r["q"], "am": r["am"]}
    conn.close()

    out = []
    for (mod, kd), t in total.items():
        s = stat.get((mod, kd))
        n = s["n"] if s else 0
        ok = s["ok"] if s else 0
        rate = round(ok / n * 100) if n else None
        avg_m = round(float(t["am"] if t["am"] is not None else MASTERY_DEFAULT), 2)
        if rate is None:
            level = "red"                      # 未练 → 红
        elif rate >= 80:
            level = "green"
        elif rate >= 50:
            level = "amber"
        else:
            level = "red"
        out.append({
            "module": mod, "kaodian": kd, "total": t["q"],
            "n": n, "ok": ok, "rate": rate,
            "last_at": (s or {}).get("last_at"),
            "mastery": avg_m, "level": level,
        })
    # 排序：练过的优先（掌握度低的排最前，最需要补），未练过的沉底并按题量降序。
    # 旧版按 红→黄→绿 排序时，上万条"未练"（恒为红）会占满首页，用户看不到
    # 自己真正练过、真正薄弱的考点——这是 #/mastery 首屏 4 秒的根因之一。
    out.sort(key=lambda x: (0 if x["n"] else 1, x["mastery"], -x["total"]))
    return out


def kaodian_mastery(module: str = "") -> list[dict]:
    """考点级掌握度图谱全量列表（供 planner 等内部调用）。"""
    return _kaodian_mastery_all(module)


def kaodian_mastery_page(module: str = "", only_practiced: bool = False,
                         limit: int = 0, offset: int = 0) -> dict:
    """考点级掌握度图谱分页版。

    题库有上万条考点、其中 99%+ 从未练习过；前端一次性渲染全部行会产生
    56 万字符 DOM、首屏 4 秒以上。此接口支持只取"练过的"与分页，
    并把总数/已练数一并返回，便于前端显示"还有 N 条"。

    limit 语义（防新客户端忘传参数把 1.45MB 全量拉回来）：
      不传 / 0  → 取 DEFAULT_LIMIT 条（安全默认）
      > 0       → 取指定条数
      < 0（-1） → 显式要全量
    """
    rows = _kaodian_mastery_all(module)
    practiced = sum(1 for x in rows if x["n"])
    if only_practiced:
        rows = [x for x in rows if x["n"]]
    total = len(rows)
    # 分档统计按"筛选后的全量"算，而不是按当页算——否则图例数字会随翻页跳动、误导用户
    levels = {"green": 0, "amber": 0, "red": 0}
    for x in rows:
        levels[x["level"]] = levels.get(x["level"], 0) + 1
    off = max(0, int(offset or 0))
    try:
        lim_raw = int(limit)
    except (TypeError, ValueError):
        lim_raw = 0
    if lim_raw < 0:
        page = rows[off:]                       # 显式全量（内部调用/导出场景）
    else:
        page = rows[off:off + (lim_raw or MASTERY_PAGE_DEFAULT)]
    return {
        "items": page, "total": total, "practiced": practiced,
        "shown": len(page), "offset": off, "levels": levels,
        "limit": lim_raw,                       # 回显，便于调用方确认实际语义
    }


def review_dashboard() -> dict:
    """复习驾驶舱聚合数据，避免前端为同一批错题重复请求。"""
    conn = connect()
    now = time.time()
    due = _due_review_count(conn, now)
    rows = conn.execute(
        """SELECT d.id, d.title, d.module, d.kaodian, d.data,
                  a.selected last_selected, a.created_at last_at,
                  s.tries, s.wrongs, wr.reason
           FROM documents d
           JOIN answers a ON a.doc_id=d.id
           JOIN (SELECT doc_id, COUNT(*) tries, SUM(correct=0) wrongs, MAX(id) max_id
                 FROM answers GROUP BY doc_id) s ON s.doc_id=d.id AND a.id=s.max_id
           LEFT JOIN wrong_reasons wr ON wr.doc_id=d.id
           WHERE a.correct=0 AND d.kind='真题'
           ORDER BY s.wrongs DESC, a.created_at DESC
           LIMIT 200"""
    ).fetchall()
    by_module, by_reason = {}, {}
    untagged = repeat = 0
    items = []
    for r in rows:
        reason = r["reason"] or "未标注"
        by_module[r["module"] or "未分类"] = by_module.get(r["module"] or "未分类", 0) + 1
        by_reason[reason] = by_reason.get(reason, 0) + 1
        if reason == "未标注": untagged += 1
        if (r["wrongs"] or 0) >= 2: repeat += 1
        items.append({k: r[k] for k in ("id", "title", "module", "kaodian", "last_selected", "last_at", "tries", "wrongs", "reason")})
    conn.close()
    out = {
        "due": due, "wrong_total": len(items), "repeat": repeat, "untagged": untagged,
        "by_module": sorted(({"name": k, "count": v} for k, v in by_module.items()), key=lambda x: -x["count"]),
        "by_reason": sorted(({"name": k, "count": v} for k, v in by_reason.items()), key=lambda x: -x["count"]),
        "items": items[:30],
    }
    # 申论失分点单独挂一块：它不在 documents/review_plan 体系里。
    # 查不到就当没有，不能因为一张新表把行测驾驶舱也带崩。
    try:
        out["essay_weak"] = essay_weak_overview()
    except Exception:
        out["essay_weak"] = None
    return out


def sequential_paper(module: str = "", kaodian: str = "", n: int = 10,
                     target: str = "", paper: str = "", year: str = "") -> list[int]:
    """顺序组卷（功能 1.1 的「顺序模式」）：按 doc_id 升序取题，便于系统化推进。"""
    conn = connect()
    where, args = ["kind='真题'"], []
    if module:
        frag, a = _module_where(module)
        where.append(frag); args.extend(a)
    if kaodian:
        where.append("kaodian LIKE ?"); args.append(kaodian + "%")
    names = _allowed_exam_names(conn, target, paper, year)
    if names is not None and not names:
        conn.close()
        return []
    exam_sql, exam_args = _exam_in_clause(names)
    args.extend(exam_args)
    protect_sql, protect_args = reservation_protect_sql(conn)
    args.extend(protect_args)
    rows = conn.execute(
        f"SELECT id FROM documents WHERE {' AND '.join(where)}{exam_sql}{protect_sql} "
        "ORDER BY id LIMIT ?",
        tuple(args) + (max(1, min(50, n)),),
    ).fetchall()
    conn.close()
    return [r["id"] for r in rows]


def _supplement_paper_ids(conn, module: str, kaodian: str, need: int,
                          taken: list[int],
                          exam_names: list[str] | None = None) -> list[int]:
    """严格筛选凑不满题量时，按「同考点大类 → 同模块 → 全库」逐级补真题。

    只抽题库里的真题（kind='真题'），**不调用 AI 生成**——组卷的题必须能在
    「题目详情」里查到原卷出处。补入题会排除 taken 与本次已补的题，不会重复。
    资料分析始终整篇材料补（material_fp 分组），不把同一篇材料的几个小题拆散；
    其他模块只取独立题（material_fp=''），避免把资料分析小题混进行测卷。
    政治理论单列后不在缺题时回落到全库，避免把常识/资料题当作政治理论。
    """
    out: list[int] = []
    if need <= 0:
        return out
    if exam_names is not None and not exam_names:
        return out
    exam_sql, exam_args = _exam_in_clause(exam_names)
    protect_sql, protect_args = reservation_protect_sql(conn)

    def _take(where: str, args: tuple, limit: int) -> list[int]:
        if limit <= 0:
            return []
        cur = list(set(taken) | set(out))
        excl = f" AND id NOT IN ({','.join('?' * len(cur))})" if cur else ""
        rows = conn.execute(
            f"SELECT id FROM documents WHERE kind='真题' AND {where}"
            f"{exam_sql}{protect_sql}{excl} ORDER BY RANDOM() LIMIT ?",
            tuple(args) + exam_args + protect_args + tuple(cur) + (limit,),
        ).fetchall()
        return [r["id"] for r in rows]

    def _pick_single(where: str, args: tuple) -> None:
        out.extend(_take(where + " AND material_fp=''", args, need - len(out)))

    def _pick_material(where: str, args: tuple) -> None:
        # 一次抽一整篇材料，直到凑够 need 或题库里没有别的材料
        while need - len(out) > 0:
            cur = list(set(taken) | set(out))
            excl = f" AND id NOT IN ({','.join('?' * len(cur))})" if cur else ""
            fp = conn.execute(
                "SELECT DISTINCT material_fp FROM documents WHERE kind='真题'"
                f" AND material_fp!='' AND {where}{exam_sql}{protect_sql}{excl}"
                " ORDER BY RANDOM() LIMIT 1",
                tuple(args) + exam_args + protect_args + tuple(cur),
            ).fetchone()
            if not fp:
                return
            sub_exam, sub_args = _exam_in_clause(exam_names)
            for s in conn.execute(
                "SELECT id FROM documents WHERE kind='真题' AND material_fp=?"
                f"{sub_exam}{protect_sql} ORDER BY id",
                (fp["material_fp"],) + sub_args + protect_args,
            ).fetchall():
                if s["id"] in taken or s["id"] in out:
                    continue
                out.append(s["id"])
                if need - len(out) <= 0:
                    return

    big = (kaodian or "").split(" / ")[0].strip()
    steps: list[tuple[str, tuple, bool]] = []
    if big and module:
        steps.append((f"{_eff_module_sql()}=? AND kaodian LIKE ?",
                      (module, big + "%"), True))
    elif big:
        steps.append(("kaodian LIKE ?", (big + "%",), False))
    if module:
        steps.append((f"{_eff_module_sql()}=?", (module,), True))
    if module != POLITICAL_THEORY:
        steps.append(("1", (), False))            # 兜底：全库（政治理论除外）

    whole = module == "资料分析"
    for where, args, is_mod in steps:
        if need - len(out) <= 0:
            break
        if whole and is_mod:
            _pick_material(where, args)
        else:
            _pick_single(where, args)
    return out


def count_paper_pool(module: str = "", kaodian: str = "", trap: bool = False,
                     target: str = "", paper: str = "", year: str = "") -> int:
    """严格筛选命中的真题数（组卷页提示「题量不足」用，不抽题、不生成）。

    这是**上界**：资料分析同一篇材料的各小题都算 1 道可抽题。前端只用它判断
    「严格匹配够不够」，补题与否由 random_paper / _supplement_paper_ids 决定。
    """
    conn = connect()
    where, args = ["kind='真题'"], []
    if trap:
        where.append("qid IN (SELECT qid FROM doubts WHERE status='confirmed')")
    if module:
        frag, a = _module_where(module)
        where.append(frag); args.extend(a)
    if kaodian:
        where.append("kaodian LIKE ?"); args.append(kaodian + "%")
    names = _allowed_exam_names(conn, target, paper, year)
    if names is not None and not names:
        conn.close()
        return 0
    exam_sql, exam_args = _exam_in_clause(names)
    args.extend(exam_args)
    protect_sql, protect_args = reservation_protect_sql(conn)
    args.extend(protect_args)
    try:
        row = conn.execute(
            f"SELECT COUNT(*) c FROM documents WHERE {' AND '.join(where)}{exam_sql}{protect_sql}",
            tuple(args)).fetchone()
        return int(row["c"] or 0)
    finally:
        conn.close()


def random_paper(module: str = "", kaodian: str = "", n: int = 10,
                 trap: bool = False, target: str = "", paper: str = "",
                 year: str = "") -> list[int]:
    """随机组卷：返回 doc_id 列表（真题）。
    资料分析按整篇材料抽取（同材料小题连续出现）。
    trap=True：疑点陷阱题集——只抽疑点工作台「确认问题」的题，不足时补普通题。
    target/paper/year 限定目标卷源范围（政治理论按有效模块单列）。"""
    conn = connect()

    if trap:
        rows = conn.execute(
            "SELECT id FROM documents WHERE kind='真题' AND qid IN "
            "(SELECT qid FROM doubts WHERE status='confirmed') ORDER BY RANDOM() LIMIT ?",
            (n,)).fetchall()
        ids: list[int] = [r["id"] for r in rows]
        if len(ids) < n:
            # 不足时用普通真题补齐（排除已选）
            excl = f" AND id NOT IN ({','.join('?' * len(ids))})" if ids else ""
            args = (tuple(ids) if ids else ()) + (n - len(ids),)
            more = conn.execute(
                f"SELECT id FROM documents WHERE kind='真题'{excl} ORDER BY RANDOM() LIMIT ?",
                args).fetchall()
            ids.extend(r["id"] for r in more)
        if ids:
            qs = ",".join("?" * len(ids))
            mod_map = {
                r["id"]: r["module"]
                for r in conn.execute(
                    f"SELECT id, {_eff_module_sql()} module FROM documents "
                    f"WHERE id IN ({qs})", ids
                ).fetchall()
            }
            order = {m: i for i, m in enumerate(MODULE_ORDER_FULL)}
            ids.sort(key=lambda x: (order.get(mod_map.get(x, ""), 99), x))
        conn.close()
        return ids[:n]

    where, args = ["kind='真题'"], []
    if module:
        frag, a = _module_where(module)
        where.append(frag); args.extend(a)
    if kaodian:
        # 考点按前缀匹配：归一前缀（如「逻辑判断 / 加强论证-补充论据」）可命中
        # 各种括号补充变体；大类混练传「逻辑判断 /」
        where.append("kaodian LIKE ?"); args.append(kaodian + "%")
    names = _allowed_exam_names(conn, target, paper, year)
    if names is not None and not names:
        conn.close()
        return []
    protect_sql, protect_args = reservation_protect_sql(conn)
    if protect_sql:
        where.append(protect_sql[5:])   # 去掉开头的 " AND "，作为独立条件加入
        args.extend(protect_args)
    exam_sql, exam_args = _exam_in_clause(names)
    sql_where = " AND ".join(where) + exam_sql
    args_all = tuple(args) + exam_args

    # 资料分析：按材料指纹分组抽（n<5 时单题随机即可，无需整篇材料）
    if module in ("", "资料分析") and not kaodian and n >= 5:
        # 抽出若干篇材料（每篇取全部小题）
        fp_rows = conn.execute(
            f"SELECT DISTINCT material_fp FROM documents WHERE {sql_where} "
            "AND module='资料分析' AND material_fp!='' ORDER BY RANDOM() LIMIT ?",
            args_all + (max(1, n // 5),),
        ).fetchall()
        ids: list[int] = []
        for r in fp_rows:
            sub = conn.execute(
                f"SELECT id FROM documents WHERE {sql_where} AND material_fp=? ORDER BY id",
                args_all + (r["material_fp"],),
            ).fetchall()
            ids.extend(s["id"] for s in sub)
        # 若指定模块就是资料分析，直接返回；材料不够整篇时按材料补齐
        if module == "资料分析":
            if len(ids) < n:
                ids.extend(_supplement_paper_ids(
                    conn, module, kaodian, n - len(ids), ids, names))
            conn.close()
            return ids[:n]
    else:
        ids = []

    # 其他题按单题随机
    # 资料分析整篇抽取后 len(ids) 可能已超过 n（材料小题数不等），此时不能
    # 再抽单题：SQLite 的 LIMIT 负数表示不限量，会把整库 6 万题都取回来，
    # 随后 `IN (...)` 直接触发 too many SQL variables。
    need = max(0, n - len(ids))
    if need:
        rows = conn.execute(
            f"SELECT id FROM documents WHERE {sql_where} "
            + ("AND material_fp='' " if module == "" else "")
            + "ORDER BY RANDOM() LIMIT ?",
            args_all + (need,),
        ).fetchall()
        ids.extend(r["id"] for r in rows)

    # 题库凑不满：按「同考点大类 → 同模块 → 全库」补真题（全部来自题库）
    if len(ids) < n:
        ids.extend(_supplement_paper_ids(
            conn, module, kaodian, n - len(ids), ids, names))

    # 按考试模块顺序排序（政治理论→常识→言语→数量→判断→资料→综合）
    if ids:
        qs = ",".join("?" * len(ids))
        mod_map = {
            r["id"]: r["module"]
            for r in conn.execute(
                f"SELECT id, {_eff_module_sql()} module FROM documents "
                f"WHERE id IN ({qs})", ids
            ).fetchall()
        }
        order = {m: i for i, m in enumerate(MODULE_ORDER_FULL)}
        ids.sort(key=lambda x: (order.get(mod_map.get(x, ""), 99), x))

    conn.close()
    return ids[:n]


def kaodian_list() -> list[dict]:
    """考点分布（真题），供组卷筛选（政治理论按有效模块单列）。"""
    def compute() -> list[dict]:
        conn = connect()
        try:
            counts: dict[tuple[str, str], int] = {}
            # 先用覆盖索引 (kind,module,kaodian) 聚合，不读 data 大字段；
            # 常识判断单独拆政治理论，避免对 6 万道真题逐行 json_extract。
            for r in conn.execute(
                "SELECT module, kaodian, COUNT(*) c FROM documents "
                "WHERE kind='真题' AND kaodian!='' GROUP BY module, kaodian"
            ):
                if r["module"] == "常识判断":
                    continue
                counts[(r["module"], r["kaodian"])] = r["c"]
            for r in conn.execute(
                "SELECT CASE WHEN json_valid(data) AND json_extract(data,'$.src')=? "
                "THEN ? ELSE '常识判断' END AS m, kaodian, COUNT(*) c "
                "FROM documents WHERE kind='真题' AND module='常识判断' AND kaodian!='' "
                "GROUP BY m, kaodian", (POLITICAL_SRC, POLITICAL_THEORY)
            ):
                counts[(r["m"], r["kaodian"])] = r["c"]
            rows = [{"module": m, "kaodian": k, "c": c}
                    for (m, k), c in counts.items()]
            rows.sort(key=lambda x: -x["c"])
            return rows
        finally:
            conn.close()
    return _static_cached(("kaodian_list",), compute)


def kaodian_tree(module: str, top: int = 10) -> list[dict]:
    """某模块真题考点树：大类 → 高频细分考点 top N（去括号补充归一，按题数排序）。

    长尾考点不逐个列出（AI 标注文本变体过多），统一通过「整个大类混合练」覆盖。
    返回节点：{name, total, children:[{name, prefix(完整前缀，抽题用), n}]}。"""
    import re as _re

    def compute() -> list[dict]:
        conn = connect()
        try:
            frag, margs = _module_where(module)
            rows = conn.execute(
                f"SELECT kaodian, COUNT(*) c FROM documents WHERE kind='真题' AND {frag}"
                " GROUP BY kaodian", tuple(margs)).fetchall()
        finally:
            conn.close()
        tree: dict[str, dict] = {}
        for r in rows:
            k = _re.sub(r"（[^）]*）|\([^)]*\)", "", r["kaodian"] or "").strip()
            if not k:
                continue
            big, _, sub = k.partition(" / ")
            node = tree.setdefault(big, {"name": big, "total": 0, "subs": {}})
            node["total"] += r["c"]
            key = sub or big
            node["subs"][key] = node["subs"].get(key, 0) + r["c"]
        out = sorted(tree.values(), key=lambda x: -x["total"])
        for n in out:
            subs = sorted(n.pop("subs").items(), key=lambda x: -x[1])
            n["children"] = [
                {"name": s, "prefix": f"{n['name']} / {s}" if " / " not in s
                 else s, "n": c}
                for s, c in subs[:top] if c >= 2]
        return out

    return _static_cached(("kaodian_tree", str(module or ""), int(top)), compute)


def exam_days_left(exam_date: str | None, today: _date | None = None) -> int | None:
    """N3 首页考试倒计时：距考试还剩几天（本地日历日）。

    - `exam_date` 为空 / 非法 / 非字符串 → 返回 None（首页不显示横幅）。
    - 只取日期前 10 位，容忍 'YYYY-MM-DD HH:MM' 这类带时间的写法。
    - 返回值：正数=还有 N 天；0=今天考试；负数=已过期 N 天。
    """
    if not exam_date or not isinstance(exam_date, str):
        return None
    try:
        exam = _date.fromisoformat(exam_date.strip()[:10])
    except (ValueError, TypeError):
        return None
    return (exam - (today or _date.today())).days


def _goal_progress(today_q: int, today_seconds: int, goal_q: int,
                   goal_m: int, goal_streak: int) -> dict:
    """G2 每日目标的今日进度（供首页进度环使用）。

    `pct` 取「题量完成度」与「专注时长完成度」中**较小**的一个 —— 双目标时
    必须两项都达标才算完成，取 min 才能让环在都满时才走到 100%。
    单项未设目标（=0）时该项按 100% 计，不拖后腿。两项都未设 → pct=0 且
    `enabled=False`，首页据此不渲染进度环。
    """
    enabled = bool(goal_q or goal_m)
    q_pct = min(100, round(today_q / goal_q * 100)) if goal_q else 100
    m_pct = min(100, round(today_seconds / 60 / goal_m * 100)) if goal_m else 100
    pct = min(q_pct, m_pct) if enabled else 0
    return {
        "enabled": enabled,
        "questions": today_q, "minutes": round(today_seconds / 60, 1),
        "goal_questions": goal_q, "goal_minutes": goal_m,
        "q_pct": q_pct if enabled else 0,
        "m_pct": m_pct if enabled else 0,
        "pct": pct,
        "done": bool(enabled and pct >= 100),
        "streak": goal_streak if enabled else 0,
    }


def stats_overview(goal_questions: int = 0, goal_minutes: int = 0) -> dict:
    """Dashboard 汇总数据。

    G2：入参 `goal_questions` / `goal_minutes` 为当前每日目标（0=不设目标）。
    由接口层从设置读入后传入，db 不反向依赖 config。
    """
    decay_mastery()   # 掌握度随时间衰减（内部节流，1 小时最多一次）
    conn = connect()
    # 用本地日界（下面 day_start 才是真正在用的那个）
    lt = time.localtime()
    day_start = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))

    doc_counts = {r["kind"] or "未分类": r["c"] for r in conn.execute(
        "SELECT kind, COUNT(*) c FROM documents GROUP BY kind")}

    ans_total = conn.execute("SELECT COUNT(*) c FROM answers").fetchone()["c"]
    ans_correct = conn.execute("SELECT COUNT(*) c FROM answers WHERE correct=1").fetchone()["c"]
    ans_graded = conn.execute(
        "SELECT COUNT(*) c FROM answers WHERE correct IS NOT NULL").fetchone()["c"]
    today_ans = conn.execute(
        "SELECT COUNT(*) c, SUM(correct IS NOT NULL) graded, SUM(correct=1) ok "
        "FROM answers WHERE created_at>=?",
        (day_start,)).fetchone()
    today_guessed = conn.execute(
        "SELECT COUNT(*) c FROM answers WHERE created_at>=? AND guessed=1",
        (day_start,)).fetchone()["c"]
    focus_row = conn.execute(
        "SELECT seconds FROM focus_log WHERE day=?",
        (time.strftime("%Y-%m-%d"),)).fetchone()
    today_focus = focus_row["seconds"] if focus_row else 0

    # 连续学习天数（有作答或速算记录的日子）
    #
    # 本地日一律交给 SQLite 的 `date(...,'unixepoch','localtime')` 算，不要在
    # Python 里对每行调一次 strftime/localtime：2 万条作答就是 4 万次 strftime，
    # 实测占 stats_overview 的 ~80ms（本机时区与 SQLite localtime 口径一致，
    # 已逐条比对 3000 条无差异）。
    days = set()
    for r in conn.execute(
        "SELECT DISTINCT date(created_at,'unixepoch','localtime') d FROM answers"
    ):
        if r["d"]:
            days.add(r["d"])
    for r in conn.execute(
        "SELECT DISTINCT date(created_at,'unixepoch','localtime') d FROM speed_rounds"
    ):
        if r["d"]:
            days.add(r["d"])
    for r in conn.execute("SELECT day FROM focus_log WHERE seconds>0"):
        days.add(r["day"])
    streak = 0
    d = lt
    while True:
        key = time.strftime("%Y-%m-%d", d)
        if key in days:
            streak += 1
            d = time.localtime(time.mktime(d) - 86400)
        else:
            # 今天还没学不算断
            if streak == 0 and key == time.strftime("%Y-%m-%d", lt):
                d = time.localtime(time.mktime(d) - 86400)
                continue
            break

    # G2 每日目标：今日完成度 + 连续达标天数
    gq = max(0, int(goal_questions or 0))
    gm = max(0, int(goal_minutes or 0))
    # 达标日集合：当日题量≥目标 且 专注分钟≥目标（目标为 0 的那项不参与判定）
    goal_days: set[str] = set()
    if gq or gm:
        # 按日聚合交给 SQLite（一次 GROUP BY），别在 Python 里逐行 strftime：
        # 2 万条作答光这一步就是 ~40ms。
        per_day: dict[str, dict] = {}
        for r in conn.execute(
            """SELECT date(created_at,'unixepoch','localtime') d, COUNT(*) n
               FROM answers GROUP BY d"""
        ):
            if r["d"]:
                per_day.setdefault(r["d"], {"q": 0, "m": 0})["q"] += r["n"]
        for r in conn.execute("SELECT day, seconds FROM focus_log"):
            per_day.setdefault(r["day"], {"q": 0, "m": 0})["m"] += r["seconds"] or 0
        for k, v in per_day.items():
            ok_q = (v["q"] >= gq) if gq else True
            ok_m = (v["m"] / 60 >= gm) if gm else True
            if ok_q and ok_m:
                goal_days.add(k)
    goal_streak = 0
    if gq or gm:
        d = lt
        while True:
            key = time.strftime("%Y-%m-%d", d)
            if key in goal_days:
                goal_streak += 1
                d = time.localtime(time.mktime(d) - 86400)
            else:
                # 今天尚未达标不算断（与学习连续天数同一口径）
                if goal_streak == 0 and key == time.strftime("%Y-%m-%d", lt):
                    d = time.localtime(time.mktime(d) - 86400)
                    continue
                break
    goal = _goal_progress(today_ans["c"] or 0, today_focus, gq, gm, goal_streak)

    wrong_count = conn.execute(
        """SELECT COUNT(*) c FROM (
             SELECT doc_id, MAX(id) mid FROM answers GROUP BY doc_id) s
           JOIN answers a ON a.id = s.mid WHERE a.correct=0"""
    ).fetchone()["c"]
    # F-4 已歼灭错题：曾经错过、且最近一次作答为对
    annihilated = conn.execute(
        """SELECT COUNT(*) c FROM (
             SELECT doc_id,
                    MAX(CASE WHEN correct=0 THEN id END) lw,
                    MAX(CASE WHEN correct=1 THEN id END) lr
             FROM answers GROUP BY doc_id) s
           WHERE s.lw IS NOT NULL AND s.lr > s.lw"""
    ).fetchone()["c"]
    mark_count = conn.execute("SELECT COUNT(*) c FROM marks").fetchone()["c"]

    speed_best = conn.execute(
        "SELECT MAX(correct) best FROM speed_rounds WHERE json_extract(config,'$.challenge')=1"
    ).fetchone()["best"] or 0

    # 最近 14 天每日做题数（一次 GROUP BY 拿全，别再循环 14 次 COUNT）
    day_lo = day_start - 13 * 86400
    per_day_cnt = {r["d"]: r["c"] for r in conn.execute(
        """SELECT date(created_at,'unixepoch','localtime') d, COUNT(*) c
           FROM answers WHERE created_at>=? GROUP BY d""", (day_lo,))}
    daily = []
    for i in range(13, -1, -1):
        ds = day_start - i * 86400
        key = time.strftime("%Y-%m-%d", time.localtime(ds))
        daily.append({"date": time.strftime("%m-%d", time.localtime(ds)),
                      "count": per_day_cnt.get(key, 0)})

    # 模块正确率
    mod_stats = []
    # 用 `CROSS JOIN` 固定连接顺序，且让 answers 驱动：先扫作答表（个人库，
    # 通常几千~几万行），再按主键回查 documents。反过来（documents 驱动）
    # 在 split 模式下会扫题库 7 万行 documents 再逐行回查 answers，
    # 实测 121ms；answers 驱动后 0.1ms。
    for r in conn.execute(
        f"""SELECT {_eff_module_sql('d')} module, SUM(a.correct IS NOT NULL) n,
                  SUM(a.correct=1) ok
           FROM answers a CROSS JOIN documents d ON d.id=a.doc_id
           WHERE d.module!='' GROUP BY {_eff_module_sql('d')}
           HAVING n>=3 ORDER BY n DESC"""
    ):
        mod_stats.append({"module": r["module"], "n": r["n"],
                          "rate": round((r["ok"] or 0) / r["n"] * 100)})

    # 速算趋势（最近 20 轮）
    speed_trend = []
    for r in conn.execute(
        "SELECT total, correct, avg_ms, created_at, config FROM speed_rounds ORDER BY id DESC LIMIT 20"
    ):
        speed_trend.append({
            "t": r["created_at"], "total": r["total"], "correct": r["correct"],
            "avg_ms": r["avg_ms"],
            "challenge": bool(json.loads(r["config"]).get("challenge")),
        })
    speed_trend.reverse()

    # F6 错因分布（错因 2.0：优先手填，其次 AI 分类）
    reason_dist = wrong_reason_distribution(conn)

    # F8 高频错题 TOP10
    #
    # 等价改写：原写法 `JOIN answers a ON a.id=s.mid AND a.correct=0` 会把
    # 2 万条聚合结果逐行回表取 a 的整行，再和 documents 求交，实测 32ms；
    # 改成相关子查询只取 `correct` 一列（命中主键）后 7ms，结果集完全一致。
    # `s.wrongs>0` 是「最后一次作答为错」的必要条件，先过滤掉大部分行。
    top_wrong = []
    for r in conn.execute(
        f"""SELECT d.id, d.title, {_eff_module_sql('d')} module, d.kaodian,
                  s.wrongs, s.tries
           FROM (SELECT doc_id, COUNT(*) tries, SUM(correct=0) wrongs, MAX(id) mid
                 FROM answers GROUP BY doc_id) s
           JOIN documents d ON d.id=s.doc_id
           WHERE d.kind='真题' AND s.wrongs>0
             AND (SELECT correct FROM answers WHERE id=s.mid)=0
           ORDER BY s.wrongs DESC, s.tries DESC LIMIT 10"""
    ):
        top_wrong.append(dict(r))

    review_due = _due_review_count(conn, time.time())
    card_due = conn.execute(
        "SELECT COUNT(*) c FROM card_plan WHERE due_at<=?", (time.time(),)
    ).fetchone()["c"]
    card_total = conn.execute("SELECT COUNT(*) c FROM cards").fetchone()["c"]

    conn.close()
    return {
        "doc_counts": doc_counts,
        "answers_total": ans_total,
        "answers_graded": ans_graded,
        "answers_correct": ans_correct,
        "today_answers": today_ans["c"] or 0,
        "today_graded": today_ans["graded"] or 0,
        "today_correct": today_ans["ok"] or 0,
        "today_guessed": today_guessed or 0,
        "today_focus": today_focus,
        "streak": streak,
        "wrong_count": wrong_count,
        "annihilated": annihilated,
        "mark_count": mark_count,
        "speed_best_challenge": speed_best,
        "daily": daily,
        "module_stats": mod_stats,
        "speed_trend": speed_trend,
        "reason_dist": reason_dist,
        "top_wrong": top_wrong,
        "review_due": review_due,
        "card_due": card_due,
        "card_total": card_total,
        "goal": goal,
    }


def answer_history(limit: int = 100, offset: int = 0) -> dict:
    """获取做题历史记录（含题目信息），按时间倒序。

    同时回传 `qid`（稳定题号）：接口层刻意**不删** `doc_id`，前端可以逐步切到
    qid —— 换题库源目录 / 重建题库后 `doc_id` 会指向别的题，而 qid 不会。
    """
    conn = connect()
    total = conn.execute("SELECT COUNT(*) c FROM answers").fetchone()["c"]
    rows = conn.execute(
        """SELECT a.id, a.doc_id, a.selected, a.correct, a.ms, a.created_at,
                  d.qid, d.title, d.module, d.kaodian, d.region, d.year, d.exam
           FROM answers a
           JOIN documents d ON d.id = a.doc_id
           ORDER BY a.created_at DESC
           LIMIT ? OFFSET ?""",
        (limit, offset),
    ).fetchall()
    items = []
    for r in rows:
        items.append({
            "id": r["id"],
            "doc_id": r["doc_id"],
            "qid": r["qid"] or "",
            "title": r["title"],
            "module": r["module"],
            "kaodian": r["kaodian"],
            "region": r["region"],
            "year": r["year"],
            "exam": r["exam"],
            "selected": r["selected"],
            # 保留三态：NULL = 题库缺答案，前端显示“待补”而不是“答错”
            "correct": None if r["correct"] is None else bool(r["correct"]),
            "ms": r["ms"],
            "created_at": r["created_at"],
        })
    conn.close()
    return {"items": items, "total": total}


# ---------------- 每周学习诊断报告 ----------------

# 各模块每题建议用时（秒），用于节奏诊断
SUGGEST_SEC = {
    "政治理论": 24, "常识判断": 24, "言语理解与表达": 60, "言语理解": 60,
    "判断推理": 75, "资料分析": 45, "综合分析": 42, "数量关系": 24,
}


def _period_module_stats(conn, start: float, end: float) -> tuple[list[dict], set]:
    """时间段内按模块聚合做题数据 + 学习日期集合。"""
    rows = conn.execute(
        f"""SELECT {_eff_module_sql('d')} module, a.correct, a.ms, a.created_at
           FROM answers a JOIN documents d ON d.id=a.doc_id
           WHERE a.created_at>=? AND a.created_at<? AND d.module!=''""",
        (start, end)).fetchall()
    mods: dict[str, dict] = {}
    days = set()
    for r in rows:
        m = mods.setdefault(r["module"], {"n": 0, "graded": 0, "ok": 0, "ms": 0})
        m["n"] += 1
        if r["correct"] is not None:
            m["graded"] += 1
            m["ok"] += 1 if r["correct"] else 0
        m["ms"] += r["ms"] or 0
        days.add(time.strftime("%Y-%m-%d", time.localtime(r["created_at"])))
    out = []
    for m, d in mods.items():
        out.append({
            "module": m, "n": d["n"], "ok": d["ok"],
            "rate": round(d["ok"] / d["graded"] * 100) if d["graded"] else 0,
            "avg_s": round(d["ms"] / d["n"] / 1000, 1),
            "min": round(d["ms"] / 60000, 1),
        })
    return sorted(out, key=lambda x: -x["n"]), days


def weekly_report(target: str = "all") -> dict:
    """本周（周一起）vs 上周诊断：模块对比、薄弱考点、批改/速算趋势、规则化建议。

    EXAM-P1-002：增加 `target` 目标筛选（all/guokao/neimenggu）与 `plan_metrics`
    分目标指标、`todo` 本周待处理事项；旧字段全部保留。
    """
    lt = time.localtime()
    day_start = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
    week_start = day_start - lt.tm_wday * 86400          # 本周一 0 点
    last_start = week_start - 7 * 86400                  # 上周一 0 点
    now = time.time()

    conn = connect()
    _ensure_grade_score(conn)

    cur_mods, cur_days = _period_module_stats(conn, week_start, now)
    last_mods, _ = _period_module_stats(conn, last_start, week_start)

    cur_total = sum(m["n"] for m in cur_mods)
    last_total = sum(m["n"] for m in last_mods)
    cur_min = round(sum(m["min"] for m in cur_mods), 1)

    # 模块周对比（带正确率/题量 delta）
    last_map = {m["module"]: m for m in last_mods}
    compare = []
    for m in cur_mods:
        lm = last_map.get(m["module"])
        compare.append({**m,
                        "d_rate": m["rate"] - lm["rate"] if lm else None,
                        "d_n": m["n"] - lm["n"] if lm else None})

    # 薄弱考点 top5（本周样本≥2，正确率升序）
    weak = []
    rows = conn.execute(
        """SELECT d.module, d.kaodian,
                  SUM(a.correct IS NOT NULL) n, SUM(a.correct) ok
           FROM answers a JOIN documents d ON d.id=a.doc_id
           WHERE a.created_at>=? AND d.kaodian!=''
           GROUP BY d.kaodian HAVING n>=2
           ORDER BY SUM(a.correct)*1.0/SUM(a.correct IS NOT NULL) LIMIT 5""",
        (week_start,)).fetchall()
    for r in rows:
        weak.append({"module": r["module"], "kaodian": r["kaodian"],
                     "n": r["n"], "ok": r["ok"],
                     "rate": round((r["ok"] or 0) / r["n"] * 100)})

    # 批改（近14天，本周/上周得分率）
    grades = []
    for r in conn.execute(
            "SELECT category, total_score, score, created_at FROM essay_grades"
            " WHERE created_at>=? ORDER BY id", (now - 14 * 86400,)).fetchall():
        grades.append(dict(r))
    def _grade_avg(items):
        v = [g for g in items if g["total_score"] and g["score"]]
        if not v:
            return None
        return round(sum(g["score"] / g["total_score"] for g in v) / len(v) * 100)
    g_cur = _grade_avg([g for g in grades if g["created_at"] >= week_start])
    g_last = _grade_avg([g for g in grades if last_start <= g["created_at"] < week_start])
    g_n = len([g for g in grades if g["created_at"] >= week_start])

    # 速算 / 列式专项 近7天
    def _drill_brief(table):
        rows = conn.execute(
            f"SELECT total, correct FROM {table} WHERE created_at>=?",
            (week_start,)).fetchall()
        if not rows:
            return None
        return {"rounds": len(rows),
                "rate": round(sum(r["correct"] / r["total"] for r in rows) / len(rows) * 100)}
    speed_b = _drill_brief("speed_rounds")
    formula_b = _drill_brief("formula_rounds")

    # G1 节奏小结：本周「会做但超时」题数（correct=1 且用时超模块阈值）
    pace_rows = conn.execute(
        """SELECT a.ms, a.correct, d.module
           FROM answers a JOIN documents d ON d.id = a.doc_id
           WHERE a.created_at>=? AND a.ms>0""",
        (week_start,)).fetchall()
    pace_n = len(pace_rows)
    pace_slow_correct = sum(
        1 for r in pace_rows
        if r["correct"] and r["ms"] > slow_threshold(r["module"] or "") * 1000)

    # 复习到期
    review_due = _due_review_count(conn, now)

    # 高频错因 Top3（本周错题；错因 2.0：优先手填，其次 AI 分类）
    reason_top = [
        {"reason": r["r"], "c": r["c"]}
        for r in conn.execute(
            """SELECT CASE
                        WHEN COALESCE(w.reason,'') != '' THEN w.reason
                        WHEN COALESCE(w.ai_category,'') != '' THEN w.ai_category
                        ELSE '未标注' END AS r,
                      COUNT(*) c
               FROM answers a LEFT JOIN wrong_reasons w ON w.doc_id = a.doc_id
               WHERE a.correct = 0 AND a.created_at >= ?
               GROUP BY r ORDER BY c DESC LIMIT 3""",
            (week_start,)).fetchall()
    ]

    # EXAM-P1-002：分目标指标与本周待处理事项
    plan_metrics = _plan_weekly_metrics(conn, week_start, now, target)
    todo: list[dict] = []
    rc = plan_metrics["retest_completion"]
    if rc["due"] and rc["submitted"] < rc["due"]:
        todo.append({
            "type": "retest_due", "title": "继续待复测任务",
            "text": f"本周还有 {rc['due'] - rc['submitted']} 项到期复测未提交",
            "action": "retest",
        })
    if plan_metrics["first_answer"]["wrong"]:
        w = plan_metrics["first_answer"]["wrong"]
        todo.append({
            "type": "wrong_reason", "title": "查看首答错因",
            "text": f"本周独立首答答错 {w} 道，建议先看错因再做一组新材料复测",
            "action": "first_wrong",
        })
    if plan_metrics["delayed_retest"]["judged"] and \
            (plan_metrics["delayed_retest"]["rate"] or 0) < 0.6:
        todo.append({
            "type": "retest_low", "title": "换题再测",
            "text": "延迟复测正确率偏低，下次练习已选一组同能力新材料",
            "action": "retest",
        })
    if not todo and cur_total == 0:
        todo.append({"type": "empty", "title": "本周暂无记录",
                     "text": "先从计划页生成一份可完成的日程，或抽一组题热手",
                     "action": "plan"})
    conn.close()

    # ---- 规则化建议 ----
    advice = []
    if cur_total == 0:
        advice.append("本周还没有做题记录：先从「组卷」抽 15-20 题热手，或练一轮速算。")
    if len(cur_days) < 4 and cur_total > 0:
        advice.append(f"本周学习 {len(cur_days)} 天：建议每天至少做一组题，连续性比单日突击更有效。")
    for m in cur_mods:
        if m["n"] >= 5 and m["rate"] < 60:
            advice.append(f"「{m['module']}」正确率 {m['rate']}%（{m['n']}题）："
                          f"按考点拆分精练，比整套刷更有效。")
        sug = SUGGEST_SEC.get(m["module"])
        if sug and m["avg_s"] > sug * 1.25:
            advice.append(f"「{m['module']}」平均每题 {m['avg_s']} 秒、节奏偏慢："
                          f"可练速算/列式专项，先把判断和列式速度提上来。")
    if weak:
        w = weak[0]
        advice.append(f"薄弱考点「{w['kaodian']}」正确率 {w['rate']}%："
                      f"可在组卷页按该考点专攻。")
    # G1 节奏：会做但太慢的题单列一条建议
    if pace_slow_correct >= 3:
        advice.append(f"本周有 {pace_slow_correct} 道「会做但超时」的题："
                      f"正确率不是问题，节奏才是——去「用时分析」按超时清单限时重做。")
    if review_due:
        advice.append(f"有 {review_due} 道题到了复习时间：今天先清「复习」，再做新题。")
    if g_cur is not None and g_cur < 60:
        advice.append(f"申论/综应本周平均得分率 {g_cur}%：对照批改细则补漏点，小题先求要点齐全。")
    if not advice:
        advice.append("本周状态不错：保持节奏，可安排一次限时模考查漏。")

    return {
        "range": f"{time.strftime('%m月%d日', time.localtime(week_start))}"
                 f"—{time.strftime('%m月%d日', time.localtime(now))}",
        "generated_at": now,
        "summary": {
            "total": cur_total, "last_total": last_total,
            "minutes": cur_min, "days": len(cur_days),
        },
        "compare": compare,
        "weak": weak,
        "grades": {"cur": g_cur, "last": g_last, "n": g_n},
        "speed": speed_b,
        "formula": formula_b,
        "review_due": review_due,
        "reason_top": reason_top,
        "pace": {"n": pace_n, "slow_correct": pace_slow_correct},
        "advice": advice,
        "target": target or "all",
        "plan_metrics": plan_metrics,
        "todo": todo,
    }


# ---------------- G1 单题用时分析 ----------------

# 各模块单题默认超时阈值（秒）。文档指定：数量 90 / 资料 60 / 言语 45；
# 其余模块按该模块 SUGGEST_SEC（建议用时）的 1.5 倍兜底，保证任何模块都有阈值。
SLOW_SEC_DEFAULT = {
    "数量关系": 90, "资料分析": 60, "言语理解与表达": 45, "言语理解": 45,
}


def slow_threshold(module: str) -> int:
    """某模块的「超时」阈值（秒）。显式表优先，否则由建议用时推导，最后 60 秒兜底。"""
    if module in SLOW_SEC_DEFAULT:
        return SLOW_SEC_DEFAULT[module]
    sug = SUGGEST_SEC.get(module)
    return int(round(sug * 1.5)) if sug else 60


def _median(nums: list[int]) -> float:
    """中位数（不依赖 statistics，避免空表/单元素边界）。毫秒。"""
    if not nums:
        return 0.0
    s = sorted(nums)
    n = len(s)
    mid = n // 2
    return float(s[mid]) if n % 2 else (s[mid - 1] + s[mid]) / 2.0


def time_analysis(top_n: int = 10, slow_n: int = 30) -> dict:
    """单题用时分析（G1）。

    - `modules`：各模块 平均/中位单题用时（秒）、题量、超时题数、会做但超时题数。
      阈值按模块给（`slow_threshold`），**只有真正超阈值的作答才计入 slow**。
    - `top_slow`：耗时最长的作答 Top N（带 doc_id/title，可点进去重做）。
    - `slow_correct`：correct=1 且 ms 超阈值 —— 「会做但太慢」，单独成练习清单。
    - `overall`：全库单题均时/中位数/总作答数；无作答时 `has_data=False`。
    """
    conn = connect()
    # 两段式取数，而不是一条 `answers JOIN documents`：
    # documents 的 `data` 列（整题 JSON，本机 72MB）与元数据同排在一棵 B 树里，
    # 因此只要查询需要读 title（不在任何索引里），扫描就得把 23k 行的数据页
    # 全读一遍。实测 20k 条作答：
    #   `answers JOIN documents` 取 8 列        105ms
    #   只取 (id,module) —— 走 idx_docs_mod 覆盖索引  16ms
    # 而 time_analysis 的逐条循环只需要 module，title/kaodian 只用于
    # top_slow / slow_correct 这两个**有上限**的清单，按 id 单点回查即可。
    doc_module = {
        r["id"]: r["module"]
        for r in conn.execute("SELECT id, module FROM documents")
    }
    rows = conn.execute(
        """SELECT a.doc_id, a.ms, a.correct
           FROM answers a
           WHERE a.ms > 0"""
    ).fetchall()
    conn.close()

    overall_ms = [r[1] for r in rows]
    per_mod: dict[str, list] = {}
    top_rows: list[tuple] = []
    slow_correct: list[tuple] = []
    thr_cache: dict[str, float] = {}
    gm = doc_module.get
    tcm = thr_cache.get

    # 热循环（2 万条作答）刻意用**元组**而不是 dict：
    # 实测同一循环用 dict 8.0ms、用元组 3.9ms，差值全在 6 万次 dict 查找上。
    for doc_id, ms, correct in rows:
        module = gm(doc_id) or "未分类"
        lst = per_mod.get(module)
        if lst is None:
            lst = per_mod[module] = []
        lst.append(ms)
        thr = tcm(module)
        if thr is None:
            thr = thr_cache[module] = slow_threshold(module)
        is_slow = ms > thr * 1000
        if is_slow and correct:
            slow_correct.append((ms, doc_id, thr))
        top_rows.append((ms, doc_id, thr, is_slow, bool(correct)))

    modules = []
    for module, ms_list in per_mod.items():
        thr = thr_cache.get(module) or slow_threshold(module)
        slow_n_ = sum(1 for ms in ms_list if ms > thr * 1000)
        modules.append({
            "module": module, "n": len(ms_list),
            "avg_s": round(sum(ms_list) / len(ms_list) / 1000, 1),
            "median_s": round(_median(ms_list) / 1000, 1),
            "slow": slow_n_,
            "slow_correct": sum(
                1 for ms, did, _t in slow_correct
                if (gm(did) or "未分类") == module),
            "threshold": thr,
            "suggest_s": SUGGEST_SEC.get(module),
        })
    modules.sort(key=lambda x: -x["n"])

    top_rows.sort(reverse=True)
    slow_correct.sort(reverse=True)
    top_slow = [{"doc_id": did, "module": gm(did), "ms": ms,
                 "correct": c_, "threshold": thr, "slow": sl}
                for ms, did, thr, sl, c_ in top_rows[:top_n]]
    slow_top = [{"doc_id": did, "module": gm(did), "ms": ms, "threshold": thr}
                for ms, did, thr in slow_correct[:slow_n]]

    # 只为最终展示的题目补 title / kaodian（数量有上限，主键单点查）
    want_ids = list({x["doc_id"] for x in top_slow} | {x["doc_id"] for x in slow_top})
    if want_ids:
        conn = connect()
        try:
            qs = ",".join("?" * len(want_ids))
            meta = {
                r["id"]: (r["title"] or "", r["kaodian"] or "")
                for r in conn.execute(
                    f"SELECT id, title, kaodian FROM documents WHERE id IN ({qs})",
                    want_ids)
            }
        finally:
            conn.close()
        for x in top_slow + slow_top:
            x["title"], x["kaodian"] = meta.get(x["doc_id"], ("", ""))

    return {
        "has_data": bool(rows),
        "overall": {
            "n": len(rows),
            "avg_s": round(sum(overall_ms) / len(overall_ms) / 1000, 1) if rows else 0,
            "median_s": round(_median(overall_ms) / 1000, 1),
        },
        "modules": modules,
        "top_slow": top_slow,
        "slow_correct": slow_top,
        "slow_correct_total": len(slow_correct),
    }


# ---------------- F9 辨析卡（词语卡 + 错题考点卡） ----------------

def import_cards() -> dict:
    """从卡片目录增量同步辨析卡（按 id 幂等）。

    新卡 INSERT；已存在的卡 UPDATE 引用内容（释义/辨析可能随版本优化）；
    JSON 已移除的旧卡仅当用户从未评定时才清理。**绝不删除
    card_reviews / card_plan**，保留用户评分与不会词本记录。
    """
    if IS_MOBILE:
        cards_dir = Path(MOBILE_CARDS_DIR) if MOBILE_CARDS_DIR else None
    else:
        cards_dir = DB_PATH.parent / "cards"
    if not cards_dir or not cards_dir.exists():
        return {"ok": False, "error": "卡片目录不存在"}
    conn = connect()
    if not IS_MOBILE:
        init_db(conn)
    payload = []
    for fp in cards_dir.glob("*.json"):
        try:
            obj = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            continue
        payload.extend(obj.get("questions", []) + obj.get("cards", []))
    inserted = updated = 0
    new_ids = set()
    for q in payload:
        # 只同步言语理解模块的 word_card（其他模块的 error_card 无评判标准，不导入）
        if q.get("type") != "word_card":
            continue
        module = q.get("module", "")
        if module not in ("言语理解", "言语理解与表达"):
            continue
        cid = q["id"]
        new_ids.add(cid)
        fields = (
            module, q.get("subtype", ""), q.get("category", ""),
            q.get("stem", ""), q.get("answer", ""), q.get("analysis", ""),
            q.get("source", fp.name),
            json.dumps(q.get("tags", []), ensure_ascii=False),
        )
        exists = conn.execute(
            "SELECT 1 FROM cards WHERE id=?", (cid,)).fetchone()
        try:
            if exists:
                conn.execute(
                    """UPDATE cards SET module=?,subtype=?,category=?,stem=?,
                       answer=?,analysis=?,source=?,tags=? WHERE id=?""",
                    fields + (cid,),
                )
                updated += 1
            else:
                conn.execute(
                    """INSERT INTO cards
                       (id,card_type,module,subtype,category,stem,answer,
                        analysis,user_answer,source,tags)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        cid, q.get("type", ""), module,
                        q.get("subtype", ""), q.get("category", ""),
                        q.get("stem", ""), q.get("answer", ""),
                        q.get("analysis", ""), q.get("userAnswer", ""),
                        q.get("source", fp.name),
                        json.dumps(q.get("tags", []), ensure_ascii=False),
                    ),
                )
                inserted += 1
        except Exception:
            continue
    # 清理 JSON 已移除、且用户从未评定（无复习痕迹）的旧卡
    old_ids = {r[0] for r in conn.execute("SELECT id FROM cards").fetchall()}
    removed = 0
    for oid in old_ids - new_ids:
        has_review = conn.execute(
            "SELECT 1 FROM card_reviews WHERE card_id=?", (oid,)).fetchone()
        if not has_review:
            conn.execute("DELETE FROM cards WHERE id=?", (oid,))
            conn.execute("DELETE FROM card_plan WHERE card_id=?", (oid,))
            removed += 1
    conn.commit()
    total = conn.execute("SELECT COUNT(*) c FROM cards").fetchone()["c"]
    conn.close()
    return {"ok": True, "added": inserted, "updated": updated,
            "removed": removed, "total": total}


def list_cards(card_type: str = "", category: str = "", module: str = "") -> list[dict]:
    conn = connect()
    where, args = [], []
    for col, val in [("card_type", card_type), ("category", category), ("module", module)]:
        if val:
            where.append(f"{col}=?"); args.append(val)
    sql = "SELECT * FROM cards"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id"
    rows = conn.execute(sql, tuple(args)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["tags"] = json.loads(d.get("tags") or "[]")
        out.append(d)
    conn.close()
    return out


def card_facets() -> dict:
    conn = connect()
    out = {}
    for col in ("card_type", "module", "category"):
        out[col + "s"] = [
            dict(r) for r in conn.execute(
                f"SELECT {col} AS k, COUNT(*) c FROM cards WHERE {col}!='' "
                f"GROUP BY {col} ORDER BY c DESC"
            )
        ]
    conn.close()
    return out


def card_review(card_id: str, level: int) -> None:
    """卡片自评：2认识/1模糊/0不会。按艾宾浩斯 1→2→4→7→15→30 天升档，模糊不会回 1 天。"""
    DAY = 86400.0
    conn = connect()
    conn.execute(
        "INSERT INTO card_reviews(card_id,level,created_at) VALUES(?,?,?)",
        (card_id, level, time.time()),
    )
    if level >= 2:
        r = conn.execute("SELECT stage FROM card_plan WHERE card_id=?", (card_id,)).fetchone()
        if r:
            stage = r["stage"] + 1
            if stage > len(EBBINGHAUS_DAYS):
                conn.execute("DELETE FROM card_plan WHERE card_id=?", (card_id,))
            else:
                due = time.time() + EBBINGHAUS_DAYS[stage - 1] * DAY
                conn.execute("UPDATE card_plan SET stage=?, due_at=? WHERE card_id=?",
                             (stage, due, card_id))
    else:
        conn.execute(
            "INSERT OR REPLACE INTO card_plan(card_id,stage,due_at) VALUES(?,?,?)",
            (card_id, 1, time.time() + EBBINGHAUS_DAYS[0] * DAY),
        )
    conn.commit()
    conn.close()


def due_cards() -> list[dict]:
    conn = connect()
    rows = conn.execute(
        """SELECT c.*, p.stage FROM card_plan p
           JOIN cards c ON c.id = p.card_id
           WHERE p.due_at <= ? ORDER BY p.due_at""",
        (time.time(),),
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["tags"] = json.loads(d.get("tags") or "[]")
        out.append(d)
    conn.close()
    return out


def weak_cards() -> list[dict]:
    """不会词本：每卡最近一次自评为“不会(0)/模糊(1)”的卡片。

    附带 reviewed_at（最近评定时间）与 miss_count（累计“不会”次数），
    不会在前、同档按最近评定时间倒序。
    """
    conn = connect()
    rows = conn.execute(
        """SELECT c.*, last.level AS weak_level, last.created_at AS reviewed_at,
                  (SELECT COUNT(*) FROM card_reviews cr
                   WHERE cr.card_id = c.id AND cr.level = 0) AS miss_count
           FROM (
               SELECT card_id, level, created_at FROM card_reviews
               WHERE id IN (SELECT MAX(id) FROM card_reviews GROUP BY card_id)
           ) last
           JOIN cards c ON c.id = last.card_id
           WHERE last.level <= 1
           ORDER BY last.level ASC, last.created_at DESC""").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["tags"] = json.loads(d.get("tags") or "[]")
        out.append(d)
    conn.close()
    return out


# ---------------- 手机端：自导入题目直写个人库 ----------------

MOBILE_MYDOC_ID_BASE = 10_000_000
_MOBILE_MODULES = ["常识判断", "言语理解", "数量关系", "判断推理",
                   "资料分析", "综合分析"]


def mobile_commit_items(items: list[dict], defaults: dict) -> dict:
    """手机端导入：规范化题目写入当前账号 my_documents（无 vault md 环节）。

    与桌面端共用 `importer.plan_import`：重复导入（同题同卷）跳过并保留原行与
    学习记录；跨卷复用生成带套卷后缀的独立 qid/path；缺答案/缺材料/缺配图阻止导入。
    """
    from . import importer as _importer  # 延迟导入，避免 db ↔ importer 循环依赖

    plan = _importer.plan_import(items, defaults or {})
    conn = connect()
    row = conn.execute(
        "SELECT COALESCE(MAX(id),0) m FROM my_documents").fetchone()
    next_id = max(int(row["m"]), MOBILE_MYDOC_ID_BASE)
    batch = time.strftime("%Y%m%d%H%M%S")
    now = time.time()
    saved, failed = 0, []
    for j, prow in enumerate(plan["planned"], 1):
        item = prow["item"]
        new_id = next_id + j
        qid = prow["qid"] or f"imp-{batch}-{new_id}"
        rel = prow["rel"]
        module = prow["module"]
        region = item.get("region") or defaults.get("region", "")
        year = item.get("year") or defaults.get("year", "")
        exam = item.get("exam") or defaults.get("exam", "")
        try:
            dataobj = {
                "stem": item["stem"],
                "material": item.get("material", ""),
                "no": item.get("no") or 0,
                "options": [{
                    "label": o["label"], "text": o["text"],
                    "correct": o["label"] == item["answer"],
                } for o in item["options"]],
                "official": item.get("analysis", ""),
            }
            data = json.dumps(dataobj, ensure_ascii=False)
            title = _re.sub(r"\s+", "", item["stem"])[:24]
            search_text = " ".join([
                item["stem"],
                " ".join(o["text"] for o in item["options"]),
                item.get("analysis", ""),
            ])
            conn.execute(
                """INSERT INTO my_documents(
                    id,path,kind,qid,title,module,daclass,region,year,exam,
                    kaodian,tags,difficulty,mtime,data,search_text,material_fp)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(path) DO UPDATE SET
                     kind=excluded.kind,qid=excluded.qid,title=excluded.title,
                     module=excluded.module,daclass=excluded.daclass,
                     region=excluded.region,year=excluded.year,exam=excluded.exam,
                     kaodian=excluded.kaodian,tags=excluded.tags,
                     mtime=excluded.mtime,data=excluded.data,
                     search_text=excluded.search_text,
                     material_fp=excluded.material_fp""",
                (new_id, rel, "真题", qid, title, module, "", region, year,
                 exam, item.get("kaodian", ""), '["自导入"]', "", now,
                 data, search_text, ""),
            )
            saved += 1
        except Exception as e:
            failed.append(f"第{prow['index']}题入库失败：{e}")
    conn.commit()
    # 本连接的 `documents` 视图是在 connect() 时定型的，本次刚插入的私有题
    # 不在视图里；视图存量 + 本次新增数才是插入后的真实总数。
    total = conn.execute(
        "SELECT COUNT(*) c FROM documents WHERE kind='真题'").fetchone()["c"] \
        + saved
    conn.close()
    summary = plan["summary"]
    skipped_items = [
        {k: ev.get(k) for k in (
            "index", "no", "stem", "type", "action", "message",
            "existing_id", "existing_qid", "existing_exam")}
        for ev in plan["issues"] if ev["action"] in ("skip", "block")
    ]
    return {"ok": True, "saved": saved,
            "duplicates": summary["skip_duplicate"],
            "blocked": summary["block"],
            "cross_paper": summary["cross_paper"],
            "failed": failed, "total": total,
            "skipped_items": skipped_items, "summary": summary}


def list_my_documents() -> list[dict]:
    """当前账号「我的题库」：用户导入的私有题目（手机端导入落 my_documents）。

    返回轻量列表（不含完整 data），供前端展示与删除。
    """
    conn = connect()
    try:
        rows = conn.execute(
            """SELECT id,title,module,kaodian,region,year,exam,
                      difficulty,qid,kind,mtime,data
               FROM my_documents
               ORDER BY id DESC"""
        ).fetchall()
    except sqlite3.Error:
        conn.close()
        return []
    out = []
    for r in rows:
        d = dict(r)
        raw = d.pop("data", "") or "{}"
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            data = {}
        d["stem"] = data.get("stem") or d.get("title") or ""
        d["options"] = len(data.get("options", []) or [])
        d["has_analysis"] = bool(data.get("official") or data.get("analysis"))
        out.append(d)
    conn.close()
    return out


def delete_my_document(doc_id: int) -> bool:
    """从「我的题库」删除一条私有题目（仅本人库，不动共享题库）。"""
    conn = connect()
    try:
        cur = conn.execute("DELETE FROM my_documents WHERE id=?", (int(doc_id),))
        conn.commit()
        return cur.rowcount > 0
    except (sqlite3.Error, ValueError):
        return False
    finally:
        conn.close()


# ---------------- F5 真实配比模考（EXAM-P0 版本化模板） ----------------

def _template_name(target: str, paper: str, year: str) -> str:
    t = exam_targets.target_info(target)
    p = exam_targets.paper_info(target, paper)
    if target == "shiye_c":
        return "事业单位C类职测"
    if t and p:
        return f"{t['name']} · {p['short']} 行测（{year} 配比）"
    return f"{t['name'] if t else target} 模拟组卷"


# 兼容旧 key：guokao 改为 2026 副省级六模块配比（旧版仅五模块，缺政治理论）
EXAM_TEMPLATES = {
    "guokao": {
        "name": "国考行测（副省级 · 2026 配比）",
        "target": "guokao", "paper": "provincial", "year": "2026",
        "minutes": 120,
        "parts": [("政治理论", 20), ("常识判断", 15), ("言语理解", 30),
                  ("数量关系", 15), ("判断推理", 35), ("资料分析", 20)],
    },
    "shiye_c": {
        "name": "事业单位C类职测",
        "target": "shiye_c", "paper": "c", "year": "2026",
        "minutes": 90,
        "parts": [("常识判断", 20), ("言语理解", 25), ("数量关系", 15),
                  ("判断推理", 30), ("综合分析", 10)],
    },
}


def template_paper(key: str = "", target: str = "", paper: str = "",
                   year: str = "") -> dict:
    """按真实配比抽题；某模块题量不足时整体等比缩减（F5.2）。

    - 传 target/paper/year 时使用 `exam_targets.template_for` 的版本化配比；
    - 兼容旧 key（guokao / shiye_c）；
    - 国考/内蒙古按目标卷源范围取题，政治理论按有效模块单列；
    - 返回 `origin=mock`、`parts` 明细、`lack`、`scale` 与年度核对提示。
    资料分析按整篇材料抽取。
    """
    target_year = ""
    if target:
        cfg = exam_targets.paper_preview(target, paper, year)
        if not cfg.get("ok"):
            return cfg
        paper = cfg["paper"]
        target_year = cfg.get("target_year", "")
        name = _template_name(target, paper, cfg.get("year", ""))
    elif key:
        t = EXAM_TEMPLATES.get(key)
        if not t:
            return {"ok": False, "error": "未知模板"}
        target = t.get("target", "")
        paper = t.get("paper", "")
        target_year = t.get("year", "")
        cfg = {
            "ok": True, "target": target, "paper": paper,
            "year": t.get("year", ""), "target_year": target_year,
            "minutes": t["minutes"], "parts": list(t["parts"]),
            "rule_source": exam_targets.target_info(target).get("rule_source", "")
            if exam_targets.target_info(target) else "",
            "verified": True, "unverified": [], "note": "",
        }
        name = t["name"]
    else:
        return {"ok": False, "error": "未知模板"}

    parts = [(str(m), int(n)) for m, n in cfg["parts"]]
    conn = connect()
    # 国考/内蒙古按目标+年度+卷别限定题源；事业单位/拓展联考沿用全库口径
    filter_target = target if target in ("guokao", "neimenggu") else ""
    filter_paper = paper if filter_target == "guokao" else ""
    filter_year = cfg.get("year", "") if filter_target else ""
    names = _allowed_exam_names(conn, filter_target, filter_paper, filter_year)
    exam_sql, exam_args = _exam_in_clause(names)
    protect_sql, protect_args = reservation_protect_sql(conn)
    avail: dict[str, int] = {}
    excluded: dict[str, int] = {}
    for mod, _ in parts:
        frag, margs = _module_where(mod)
        base_args = tuple(margs) + exam_args
        raw = int(conn.execute(
            f"SELECT COUNT(*) c FROM documents WHERE kind='真题' AND {frag}{exam_sql}",
            base_args).fetchone()["c"] or 0)
        left = int(conn.execute(
            f"SELECT COUNT(*) c FROM documents WHERE kind='真题' AND {frag}{exam_sql}{protect_sql}",
            base_args + protect_args).fetchone()["c"] or 0)
        avail[mod] = left
        excluded[mod] = max(0, raw - left)
    # 实际可抽总量 / 模板总量 统一算 scale，题量为 0 的模块按 0 计入
    total_want = sum(n for _, n in parts)
    plan: dict[str, int] = {}
    lack = []
    for mod, n in parts:
        plan[mod] = min(avail[mod], n)
        if avail[mod] == 0:
            msg = f"{mod}（题库暂无）"
            if excluded[mod]:
                msg = f"{mod}（题库暂无，留卷排除 {excluded[mod]}）"
            lack.append(msg)
        elif avail[mod] < n:
            msg = f"{mod}（需{n}/有{avail[mod]}）"
            if excluded[mod]:
                msg = f"{mod}（需{n}/有{avail[mod]}，留卷排除 {excluded[mod]}）"
            lack.append(msg)
    scale = sum(plan.values()) / total_want if total_want else 0
    ids: list[int] = []
    for mod, n in parts:
        want = plan[mod]
        if want <= 0:
            continue
        frag, margs = _module_where(mod)
        base_args = tuple(margs) + exam_args
        if mod == "资料分析":
            # 按材料整篇抽（同样受目标卷源范围与留卷保护约束）
            fps = conn.execute(
                f"SELECT DISTINCT material_fp FROM documents WHERE kind='真题' "
                f"AND {frag} AND material_fp!=''{exam_sql}{protect_sql} ORDER BY RANDOM() LIMIT ?",
                base_args + protect_args + (max(1, want // 5),)).fetchall()
            got: list[int] = []
            for r in fps:
                sub = conn.execute(
                    f"SELECT id FROM documents WHERE kind='真题' AND material_fp=?"
                    f"{exam_sql}{protect_sql} ORDER BY id",
                    (r["material_fp"],) + exam_args + protect_args).fetchall()
                got.extend(s["id"] for s in sub)
            ids.extend(got[:want])
        else:
            rows = conn.execute(
                f"SELECT id FROM documents WHERE kind='真题' AND {frag}{exam_sql}{protect_sql} "
                "ORDER BY RANDOM() LIMIT ?",
                base_args + protect_args + (want,)).fetchall()
            ids.extend(r["id"] for r in rows)
    conn.close()
    parts_detail = [
        {"module": mod, "want": n, "avail": avail[mod], "planned": plan[mod],
         "reserved_excluded": excluded[mod]}
        for mod, n in parts
    ]
    meta = {
        "target": target, "paper": paper, "year": cfg.get("year", ""),
        "target_year": target_year,
        "rule_source": cfg.get("rule_source", ""),
        "verified": bool(cfg.get("verified", True)),
        "unverified": list(cfg.get("unverified", [])),
        "unverified_fields": list(cfg.get("unverified_fields") or []),
        "sample_year": cfg.get("sample_year", ""),
        "actual_year": cfg.get("actual_year", cfg.get("year", "")),
        "note": cfg.get("note", ""),
        "origin": "mock",
        "source_label": "模拟组卷 · 题库真题按配比抽取",
        "parts": parts_detail,
        "scale": round(scale, 3),
        "lack": lack,
        "reservation_excluded_total": sum(excluded.values()),
        "blocked_by_reservations": bool(
            not ids and sum(excluded.values()) > 0),
    }
    if not ids:
        err = "当前目标与年度暂无可用真题，已列出各模块缺口；可切换年度/目标或使用自定义训练"
        if meta["blocked_by_reservations"]:
            err = ("当前目标与年度可用真题已被留卷保护排除，未静默补回；"
                   "可在留卷管理解除对应套卷后重试")
        return {
            "ok": False,
            "error": err,
            "name": name, "ids": [], **meta,
        }
    return {
        "ok": True, "name": name,
        "minutes": max(5, round(cfg["minutes"] * scale)),
        "ids": ids, **meta,
    }


# ---------------- 词语填空 ----------------

def save_wordfill(q: dict) -> int:
    """保存一道生成的词语填空题，返回 id。"""
    conn = connect()
    cur = conn.execute(
        """INSERT INTO wordfill_questions
           (passage, blanks, options, answer, analysis, words, category, difficulty, verified, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (
            q["passage"], q.get("blanks", 1),
            json.dumps(q["options"], ensure_ascii=False),
            q["answer"], q["analysis"],
            json.dumps(q.get("words", []), ensure_ascii=False),
            q.get("category", ""), q.get("difficulty", "mid"),
            1 if q.get("verified") else 0,
            time.time(),
        ),
    )
    conn.commit()
    qid = cur.lastrowid
    conn.close()
    return qid


def get_wordfill(qid: int) -> dict | None:
    conn = connect()
    row = conn.execute(
        "SELECT * FROM wordfill_questions WHERE id=?", (qid,)
    ).fetchone()
    conn.close()
    if not row:
        return None
    d = dict(row)
    d["options"] = json.loads(d["options"])
    d["words"] = json.loads(d["words"])
    return d


def random_wordfill(n: int = 1, category: str = "", difficulty: str = "") -> list[dict]:
    """从已有题库随机取 n 道。"""
    conn = connect()
    where, args = [], []
    if category:
        where.append("category=?"); args.append(category)
    if difficulty:
        where.append("difficulty=?"); args.append(difficulty)
    sql = "SELECT * FROM wordfill_questions"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY RANDOM() LIMIT ?"
    rows = conn.execute(sql, tuple(args) + (n,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["options"] = json.loads(d["options"])
        d["words"] = json.loads(d["words"])
        out.append(d)
    conn.close()
    return out


def wordfill_count() -> int:
    conn = connect()
    c = conn.execute("SELECT COUNT(*) c FROM wordfill_questions").fetchone()["c"]
    conn.close()
    return c


def add_wordfill_answer(qid: int, selected: str, correct: bool, ms: int) -> None:
    conn = connect()
    conn.execute(
        "INSERT INTO wordfill_answers(qid,selected,correct,ms,created_at) VALUES(?,?,?,?,?)",
        (qid, selected, int(correct), ms, time.time()),
    )
    conn.commit()
    conn.close()


def wordfill_stats() -> dict:
    """词语填空统计。"""
    conn = connect()
    total_q = conn.execute("SELECT COUNT(*) c FROM wordfill_questions").fetchone()["c"]
    total_a = conn.execute("SELECT COUNT(*) c FROM wordfill_answers").fetchone()["c"]
    ok_a = conn.execute("SELECT COUNT(*) c FROM wordfill_answers WHERE correct=1").fetchone()["c"]
    wrong_q = conn.execute(
        """SELECT COUNT(DISTINCT s.qid) c FROM (
             SELECT qid, MAX(id) mid FROM wordfill_answers GROUP BY qid) s
           JOIN wordfill_answers a ON a.id=s.mid WHERE a.correct=0"""
    ).fetchone()["c"]
    conn.close()
    return {
        "total_questions": total_q,
        "total_answers": total_a,
        "total_correct": ok_a,
        "wrong_count": wrong_q,
    }


# ---------------- 难度标记（按真实作答正确率） ----------------

def _recompute_difficulty(doc_id: int) -> None:
    """作答 ≥2 次后按错误率定难度：≥50% 难★★★，≥25% 中★★，其余 易★。"""
    conn = connect()
    r = conn.execute(
        "SELECT COUNT(*) n, SUM(correct=0) w FROM answers WHERE doc_id=?",
        (doc_id,)).fetchone()
    n, w = r["n"] or 0, r["w"] or 0
    if n >= 2:
        rate = w / n
        diff = "hard" if rate >= 0.5 else ("mid" if rate >= 0.25 else "easy")
        # 题库是否只读：手机端（共享库只读附加）与桌面 split 模式（content.db
        # 只读附加）都是 TEMP VIEW。此时难度不能写回题库 —— 题库是可分发、
        # 可整体替换的文件，写进去既改不动（视图）也会让个人数据混进题库。
        # 改为写个人覆写表 doc_overrides，TEMP VIEW 用
        # COALESCE(o.difficulty,d.difficulty) 读出来。
        if not _is_real_table(conn, "documents"):
            conn.execute(
                f"INSERT OR REPLACE INTO doc_overrides(doc_id,qid,difficulty)"
                f" VALUES(?,{_QID_OF_DOC},?)",
                (doc_id, doc_id, diff))
        else:
            conn.execute("UPDATE documents SET difficulty=? WHERE id=?", (diff, doc_id))
        conn.commit()
    conn.close()


# ---------------- 难度批量初始化（关键词启发式） ----------------

# 关键词 → 难度映射表（按命中优先级）
_DIFF_KW_EASY = ("送分", "基础题", "基本概念", "入门", "常识题", "简单题")
_DIFF_KW_HARD = ("陷阱", "易混", "易错", "难题", "较难", "高阶", "深度", "综合分析题", "复杂")


def _guess_difficulty(title: str, search_text: str, kaodian: str, tags: str,
                      qid: str, path: str) -> str:
    """关键词启发式 + 确定性哈希兜底，给未标难度的题打初始档。

    1. 命中 hard 关键词 → hard
    2. 命中 easy 关键词 → easy
    3. 无关键词命中时，按 (qid|path) 的稳定哈希做三档分布（≈25% easy / 55% mid / 20% hard）
    """
    blob = f"{title}{search_text}{kaodian}{tags}"
    for kw in _DIFF_KW_HARD:
        if kw in blob:
            return "hard"
    for kw in _DIFF_KW_EASY:
        if kw in blob:
            return "easy"
    # 兜底：确定性哈希分布，保证三档有合理占比且可复现
    import hashlib
    seed = qid or path or title
    h = int(hashlib.md5(seed.encode("utf-8")).hexdigest(), 16) % 100
    if h < 25:
        return "easy"
    if h < 80:
        return "mid"
    return "hard"


def tag_difficulty_batch(progress=None) -> dict:
    """扫描 difficulty 为空的所有题目，用关键词启发式批量打标。

    桌面端直接 UPDATE documents；移动端写入 doc_overrides（共享题库只读）。
    幂等：已有难度的题目不受影响。
    """
    conn = connect()
    rows = conn.execute(
        "SELECT id,title,search_text,kaodian,tags,qid,path FROM documents "
        "WHERE difficulty IS NULL OR difficulty=''"
    ).fetchall()
    total = len(rows)
    # 同 `_recompute_difficulty`：题库是只读附加的（手机端 / 桌面 split）时，
    # 难度只能落到个人库（my_documents 覆盖，或 doc_overrides 覆写）。
    shared_readonly = not _is_real_table(conn, "documents")
    easy = mid = hard = 0
    for i, r in enumerate(rows):
        diff = _guess_difficulty(
            r["title"] or "", r["search_text"] or "", r["kaodian"] or "",
            r["tags"] or "", r["qid"] or "", r["path"] or ""
        )
        if shared_readonly:
            # 先尝试更新 my_documents（用户私有导入题可直接写）
            cur = conn.execute(
                "UPDATE my_documents SET difficulty=? WHERE id=? "
                "AND (difficulty IS NULL OR difficulty='')",
                (diff, r["id"]))
            if cur.rowcount == 0:
                # 不在 my_documents → 共享题库，写入个人覆写
                conn.execute(
                    "INSERT OR REPLACE INTO doc_overrides(doc_id,difficulty) VALUES(?,?)",
                    (r["id"], diff))
        else:
            conn.execute(
                "UPDATE documents SET difficulty=? WHERE id=?", (diff, r["id"]))
        if diff == "easy":
            easy += 1
        elif diff == "hard":
            hard += 1
        else:
            mid += 1
        if (i + 1) % 500 == 0:
            conn.commit()
            if progress:
                progress(i + 1, total, "tag")
    conn.commit()
    conn.close()
    return {"ok": True, "total": total, "easy": easy, "mid": mid, "hard": hard}


def difficulty_map(doc_ids: list[int]) -> dict[int, str]:
    if not doc_ids:
        return {}
    conn = connect()
    qs = ",".join("?" * len(doc_ids))
    rows = conn.execute(
        f"SELECT id, difficulty FROM documents WHERE id IN ({qs})", doc_ids).fetchall()
    conn.close()
    return {r["id"]: r["difficulty"] for r in rows if r["difficulty"]}


# ---------------- 就地跳下一题 ----------------

def next_doc_id(doc_id: int) -> int | None:
    """同套卷的下一题（id 顺序即导入顺序），到卷尾则返回 None。"""
    conn = connect()
    row = conn.execute(
        """SELECT id FROM documents
           WHERE kind='真题' AND exam=(SELECT exam FROM documents WHERE id=?)
             AND id>? ORDER BY id LIMIT 1""",
        (doc_id, doc_id)).fetchone()
    if not row:
        row = conn.execute(
            "SELECT id FROM documents WHERE kind='真题' AND id>? ORDER BY id LIMIT 1",
            (doc_id,)).fetchone()
    conn.close()
    return row["id"] if row else None


# ---------------- 半月时政 ----------------

def _shizheng_key(period: str) -> tuple[int, int, int]:
    """「2026年10月上半月」→ (2026, 10, 1)，用来做真正的时间排序。

    表里 period 是字符串，SQL 的 ORDER BY period DESC 比的是字节序：
    "2026年1" 小于 "2026年9"，10/11/12 月会被排到 9 月之后。
    答疑取「最近两期」时就会拿到旧的一期。
    """
    m = _re.search(r"(\d{4})\s*年\s*(\d{1,2})\s*月", str(period))
    year, month = (int(m[1]), int(m[2])) if m else (0, 0)
    half = 1 if "上" in str(period) else 2 if "下" in str(period) else 0
    return (year, month, half)


def list_shizheng() -> list[dict]:
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT period, title, content, created_at FROM shizheng").fetchall()
    finally:
        conn.close()
    # 按解析出的时间键倒序（最近一期在前），别用字符串排序
    return sorted((dict(r) for r in rows),
                  key=lambda r: _shizheng_key(r["period"]), reverse=True)


def get_shizheng(period: str) -> dict | None:
    conn = connect()
    try:
        row = conn.execute("SELECT * FROM shizheng WHERE period=?", (period,)).fetchone()
    finally:
        conn.close()
    return dict(row) if row else None


def save_shizheng(period: str, title: str, content: str) -> None:
    conn = connect()
    try:
        if _is_real_table(conn, "shizheng"):
            conn.execute(
                "INSERT OR REPLACE INTO shizheng(period,title,content,created_at)"
                " VALUES(?,?,?,?)",
                (period, title, content, time.time()))
            conn.commit()
            return
        if split_enabled():
            # split 模式：shizheng 的真实表在 content.db 里（题库的一部分，可分发）。
            # 时政内容是**题库数据**不是个人数据，所以写回题库文件，而不是塞进
            # user.db（user.db 里没有、也不该有 shizheng 表）。
            w = content_writer()
            try:
                w.execute(
                    "INSERT OR REPLACE INTO shizheng(period,title,content,created_at)"
                    " VALUES(?,?,?,?)",
                    (period, title, content, time.time()))
                w.commit()
            finally:
                w.close()
            return
        # 手机端：共享题库是只读附加的文件，时政内容属于题库数据，这里写不进去
        # （拆分前就是 "cannot modify shizheng because it is a view"，语义不变，
        #  不能像桌面 split 那样去写本机的 content.db —— 那会在手机上凭空生出一个
        #  题库文件）。时政更新由题库分发/桌面端负责。
        conn.execute(
            "INSERT OR REPLACE INTO shizheng(period,title,content,created_at)"
            " VALUES(?,?,?,?)",
            (period, title, content, time.time()))
    finally:
        conn.close()


def _ensure_sz_quiz(conn: sqlite3.Connection) -> None:
    """shizheng 表补 quiz 列（自测题 JSON，旧库迁移）。

    只在 shizheng 是**真实表**时执行：手机端 / 桌面 split 下它是只读附加题库的
    TEMP VIEW，ALTER 一定会失败；这些场景的 quiz 列由题库文件（content.db /
    桌面单库）自己维护（SHARED_SCHEMA 已含该列）。
    """
    if not _is_real_table(conn, "shizheng"):
        return
    cols = {r[1] for r in conn.execute("PRAGMA table_info(shizheng)")}
    if "quiz" not in cols:
        conn.execute("ALTER TABLE shizheng ADD COLUMN quiz TEXT DEFAULT ''")
        conn.commit()


def save_shizheng_quiz(period: str, quiz: str) -> None:
    """保存某期时政的自测题 JSON 文本。

    题库只读（手机端 / 桌面 split）时写个人库的 `shizheng_quiz`（TEMP VIEW 会
    与共享表 join 把覆写值读出来）；legacy 单库仍直接写 `shizheng.quiz`。
    """
    conn = connect()
    if not _is_real_table(conn, "shizheng"):
        conn.execute(
            "INSERT OR REPLACE INTO shizheng_quiz(period,quiz) VALUES(?,?)",
            (period, quiz))
    else:
        _ensure_sz_quiz(conn)
        conn.execute("UPDATE shizheng SET quiz=? WHERE period=?", (quiz, period))
    conn.commit()
    conn.close()


def get_shizheng_quiz(period: str) -> str:
    conn = connect()
    if not _is_real_table(conn, "shizheng"):
        # 个人覆写优先；共享表里的 quiz 是「迁移前桌面端直接写进题库」的历史值，
        # 用 COALESCE 兜底，保证拆分后原有自测题不丢。
        try:
            row = conn.execute(
                "SELECT COALESCE(q.quiz, s.quiz) AS quiz FROM shared.shizheng s "
                "LEFT JOIN shizheng_quiz q ON q.period=s.period WHERE s.period=?",
                (period,)).fetchone()
        except sqlite3.OperationalError:
            # 老手机库的共享 shizheng 可能还没有 quiz 列 → 退回只读个人覆写
            row = conn.execute(
                "SELECT quiz FROM shizheng WHERE period=?", (period,)).fetchone()
    else:
        _ensure_sz_quiz(conn)
        row = conn.execute(
            "SELECT quiz FROM shizheng WHERE period=?", (period,)).fetchone()
    conn.close()
    return (row["quiz"] if row else "") or ""


# ---------------- AI 答疑会话 ----------------

AI_SESSION_MAX_MESSAGES = 200


def _ai_session_row(row) -> dict:
    try:
        msgs = json.loads(row["messages"] or "[]")
    except ValueError:
        msgs = []
    if not isinstance(msgs, list):
        msgs = []
    first_user = ""
    for m in msgs:
        if isinstance(m, dict) and m.get("role") == "user":
            c = m.get("content")
            if isinstance(c, str) and c.strip():
                first_user = c.strip()
                break
    preview = _re.sub(r"[【\[].*?[】\]]", "", first_user).strip().replace("\n", " ")
    title = (row["title"] or "").strip() or (preview[:24] + ("…" if len(preview) > 24 else ""))
    return {
        "id": row["id"],
        "title": title or "未命名对话",
        "created_at": row["created_at"] or 0,
        "updated_at": row["updated_at"] or 0,
        "count": sum(1 for m in msgs if isinstance(m, dict) and m.get("role") == "user"),
        "preview": preview[:80],
        "messages": msgs,
    }


def list_ai_sessions() -> list[dict]:
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT id,title,created_at,updated_at,messages FROM ai_ask_sessions"
            " ORDER BY updated_at DESC").fetchall()
    finally:
        conn.close()
    items = [_ai_session_row(r) for r in rows]
    # 列表接口不返回完整正文，避免一次把几百条会话的全文塞给前端
    for it in items:
        it.pop("messages", None)
    return items


def get_ai_session(sid: int) -> dict | None:
    conn = connect()
    try:
        row = conn.execute(
            "SELECT id,title,created_at,updated_at,messages FROM ai_ask_sessions WHERE id=?",
            (sid,)).fetchone()
    finally:
        conn.close()
    return _ai_session_row(row) if row else None


def create_ai_session(title: str = "", messages: list | None = None) -> dict:
    now = time.time()
    conn = connect()
    try:
        cur = conn.execute(
            "INSERT INTO ai_ask_sessions(title,created_at,updated_at,messages) VALUES(?,?,?,?)",
            ((title or "").strip(), now, now,
             json.dumps(messages or [], ensure_ascii=False)))
        conn.commit()
        sid = cur.lastrowid
    finally:
        conn.close()
    return get_ai_session(int(sid)) or {"id": sid}


def save_ai_session(sid: int, messages: list, title: str | None = None) -> dict | None:
    msgs = messages if isinstance(messages, list) else []
    msgs = msgs[-AI_SESSION_MAX_MESSAGES:]
    conn = connect()
    try:
        row = conn.execute("SELECT title FROM ai_ask_sessions WHERE id=?", (sid,)).fetchone()
        if not row:
            return None
        new_title = (title or "").strip() if title is not None else (row["title"] or "")
        conn.execute(
            "UPDATE ai_ask_sessions SET messages=?, title=?, updated_at=? WHERE id=?",
            (json.dumps(msgs, ensure_ascii=False), new_title, time.time(), sid))
        conn.commit()
    finally:
        conn.close()
    return get_ai_session(sid)


def delete_ai_session(sid: int) -> bool:
    conn = connect()
    try:
        cur = conn.execute("DELETE FROM ai_ask_sessions WHERE id=?", (sid,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


# ---------------- 申论/综应 批改记录 ----------------

def _ensure_topic_columns(conn: sqlite3.Connection) -> None:
    """EXAM-P1-001：批改快照/任务版本列、专题草稿与作答版本表（幂等）。"""
    changed = False
    gcols = {r[1] for r in conn.execute("PRAGMA table_info(essay_grades)")}
    if gcols:
        for col, ddl in (
            ("score", "REAL DEFAULT 0"),
            ("level", "TEXT DEFAULT ''"),
            ("task_id", "TEXT DEFAULT ''"),
            ("topic_id", "TEXT DEFAULT ''"),
            ("material_id", "TEXT DEFAULT ''"),
            ("material_version", "INTEGER DEFAULT 0"),
            ("checklist_version", "INTEGER DEFAULT 0"),
            ("submission_id", "TEXT DEFAULT ''"),
            ("source", "TEXT DEFAULT ''"),
            ("snapshot_json", "TEXT DEFAULT ''"),
            ("parent_submission_id", "TEXT DEFAULT ''"),
            ("revised_item_id", "TEXT DEFAULT ''"),
            ("hint_used", "INTEGER DEFAULT 0"),
            ("review_scope", "TEXT DEFAULT ''"),
        ):
            if col not in gcols:
                conn.execute(f"ALTER TABLE essay_grades ADD COLUMN {col} {ddl}")
                changed = True
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_essay_grade_submission"
            " ON essay_grades(submission_id) WHERE submission_id<>''")
    wcols = {r[1] for r in conn.execute("PRAGMA table_info(essay_weak_points)")}
    if wcols:
        for col, ddl in (
            ("task_id", "TEXT DEFAULT ''"),
            ("topic_id", "TEXT DEFAULT ''"),
            ("material_id", "TEXT DEFAULT ''"),
            ("point_id", "TEXT DEFAULT ''"),
            ("capability", "TEXT DEFAULT ''"),
        ):
            if col not in wcols:
                conn.execute(f"ALTER TABLE essay_weak_points ADD COLUMN {col} {ddl}")
                changed = True
    ecols = {r[1] for r in conn.execute("PRAGMA table_info(essay_weak_events)")}
    if ecols:
        for col, ddl in (
            ("task_id", "TEXT DEFAULT ''"),
            ("topic_id", "TEXT DEFAULT ''"),
            ("material_id", "TEXT DEFAULT ''"),
            ("point_id", "TEXT DEFAULT ''"),
            ("capability", "TEXT DEFAULT ''"),
            ("status", "TEXT DEFAULT ''"),
            ("score", "REAL DEFAULT 0"),
            ("full", "REAL DEFAULT 0"),
            ("evidence_json", "TEXT DEFAULT ''"),
            ("submission_id", "TEXT DEFAULT ''"),
        ):
            if col not in ecols:
                conn.execute(f"ALTER TABLE essay_weak_events ADD COLUMN {col} {ddl}")
                changed = True
    conn.execute(
        """CREATE TABLE IF NOT EXISTS topic_drafts (
            task_id TEXT PRIMARY KEY,
            topic_id TEXT DEFAULT '',
            content TEXT DEFAULT '',
            cursor_pos INTEGER DEFAULT 0,
            selected_paragraph TEXT DEFAULT '',
            panel TEXT DEFAULT 'answer',
            scroll_json TEXT DEFAULT '{}',
            updated_at REAL DEFAULT 0)""")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS topic_submissions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            submission_id TEXT NOT NULL UNIQUE,
            task_id TEXT NOT NULL,
            topic_id TEXT DEFAULT '',
            material_id TEXT DEFAULT '',
            material_version INTEGER DEFAULT 0,
            checklist_version INTEGER DEFAULT 0,
            answer TEXT DEFAULT '',
            hint_used INTEGER DEFAULT 0,
            mode TEXT DEFAULT 'local',
            parent_submission_id TEXT DEFAULT '',
            revised_item_id TEXT DEFAULT '',
            version INTEGER DEFAULT 1,
            grade_id INTEGER DEFAULT 0,
            created_at REAL DEFAULT 0)""")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_topic_sub_task"
        " ON topic_submissions(task_id, id)")
    if changed:
        conn.commit()


def _ensure_grade_score(conn: sqlite3.Connection) -> None:
    """essay_grades 表补列（含 EXAM-P1-001 专题列，兼容旧库惰性迁移）。"""
    _ensure_topic_columns(conn)


def _parse_grade_score(result: str) -> float:
    """从批改结果解析实际得分（OUTPUT_SPEC 格式：『## 总分：X / 15分』）。"""
    m = _re.search(r"总分[：:]\s*(\d+(?:\.\d+)?)", result or "")
    return float(m.group(1)) if m else 0.0


def get_essay_rubric(key: str) -> str:
    """读取无真题时缓存的固定评分要点文本；没有/读取失败返回空串。"""
    if not key:
        return ""
    conn = connect()
    try:
        try:
            row = conn.execute(
                "SELECT value FROM _meta WHERE key=?", (key,)).fetchone()
        except sqlite3.OperationalError:
            return ""
        return (row["value"] if row else "") or ""
    finally:
        conn.close()


def save_essay_rubric(key: str, value: str) -> None:
    """缓存固定评分要点文本（存放在保留表 _meta，键带 essay_rubric: 前缀）。"""
    if not key or not value:
        return
    conn = connect()
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS _meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute(
            "INSERT OR REPLACE INTO _meta(key,value) VALUES(?,?)", (key, value))
        conn.commit()
    finally:
        conn.close()


def save_essay_grade(category: str, question: str, answer: str,
                     total_score: int, result: str, score: float | None = None,
                     level: str = "", points_json: str = "", dims_json: str = "",
                     rewrite_json: str = "", *, task_id: str = "",
                     topic_id: str = "", material_id: str = "",
                     material_version: int = 0, checklist_version: int = 0,
                     submission_id: str = "", source: str = "",
                     snapshot_json: str = "", parent_submission_id: str = "",
                     revised_item_id: str = "", hint_used: bool = False,
                     review_scope: str = "") -> int:
    """保存批改记录。score 为空时从 result 文本解析（兼容纯文本降级）。"""
    conn = connect()
    _ensure_grade_score(conn)
    if score is None:
        score = _parse_grade_score(result)
    cur = conn.execute(
        "INSERT INTO essay_grades"
        "(category,question,answer,total_score,result,score,level,"
        "points_json,dims_json,rewrite_json,task_id,topic_id,material_id,"
        "material_version,checklist_version,submission_id,source,snapshot_json,"
        "parent_submission_id,revised_item_id,hint_used,review_scope,created_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (category, question[:2000], answer[:8000], total_score, result,
         float(score or 0), level or "", points_json or "", dims_json or "",
         rewrite_json or "", task_id or "", topic_id or "", material_id or "",
         int(material_version or 0), int(checklist_version or 0),
         submission_id or "", source or "", snapshot_json or "",
         parent_submission_id or "", revised_item_id or "",
         1 if hint_used else 0, review_scope or "", time.time()))
    conn.commit()
    gid = cur.lastrowid
    conn.close()
    return gid


def list_essay_grades(limit: int = 50) -> list[dict]:
    conn = connect()
    _ensure_grade_score(conn)
    rows = conn.execute(
        "SELECT id, category, question, total_score, result, score, level,"
        " task_id, topic_id, material_id, material_version, checklist_version,"
        " submission_id, source, parent_submission_id, revised_item_id,"
        " review_scope, points_json, created_at FROM essay_grades ORDER BY id DESC LIMIT ?",
        (limit,)).fetchall()
    items = []
    for r in rows:
        d = dict(r)
        if not d["score"] and d["result"]:          # 旧记录惰性回填
            d["score"] = _parse_grade_score(d["result"])
            if d["score"]:
                conn.execute("UPDATE essay_grades SET score=? WHERE id=?",
                             (d["score"], d["id"]))
        items.append(d)
    conn.commit()
    conn.close()
    return items


def essay_score_trend(category: str = "", limit: int = 30) -> list[dict]:
    """历史提分曲线：按时间升序返回历次批改得分率（rate = score / total）。"""
    conn = connect()
    _ensure_grade_score(conn)
    sql = ("SELECT id, category, score, total_score, level, result, created_at"
           " FROM essay_grades WHERE total_score>0")
    args: list = []
    if category:
        sql += " AND category=?"
        args.append(category)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(max(1, min(200, int(limit))))
    rows = conn.execute(sql, args).fetchall()
    conn.close()
    items = []
    for r in reversed(rows):
        total = float(r["total_score"] or 0)
        score = float(r["score"] or 0)
        if not score and r["result"]:               # 旧记录惰性回填
            score = _parse_grade_score(r["result"])
        items.append({
            "id": r["id"],
            "category": r["category"],
            "score": round(score, 1),
            "total": int(total),
            "level": r["level"] or "",
            "rate": round(score / total, 4) if total else 0.0,
            "created_at": r["created_at"],
        })
    return items


def get_essay_grade(gid: int) -> dict | None:
    conn = connect()
    _ensure_grade_score(conn)
    row = conn.execute("SELECT * FROM essay_grades WHERE id=?", (gid,)).fetchone()
    conn.close()
    return dict(row) if row else None


def get_essay_grade_by_submission(submission_id: str) -> dict | None:
    sid = str(submission_id or "").strip()
    if not sid:
        return None
    conn = connect()
    _ensure_grade_score(conn)
    row = conn.execute(
        "SELECT * FROM essay_grades WHERE submission_id=? ORDER BY id LIMIT 1",
        (sid,)).fetchone()
    conn.close()
    return dict(row) if row else None


# ---------------- L3：申论失分点 → 薄弱点复习队列 ----------------

# 同一考点累计失分到这个次数，标记为「反复错」（前端可据此强调）。
ESSAY_WEAK_REPEAT_MIN = 2

# 缺失/部分命中 → 归因到哪一类问题（设计文档 4.3 的映射表）。
_ESSAY_WEAK_REASON = {
    "sl_guina": "要点遗漏",
    "zy_wenxian": "要点遗漏",
    "sl_fenxi": "结构缺失",
    "sl_duice": "对策不可操作",
    "sl_yingyongwen": "格式失分",
    "sl_dazuowen": "立意偏差/论证单薄",
    "zy_zuowen": "立意偏差/论证单薄",
}


def essay_weak_reason(category: str) -> str:
    """题型 → 失分归因（未登记的题型归到「要点遗漏」）。"""
    return _ESSAY_WEAK_REASON.get(category or "", "要点遗漏")


def _ensure_essay_weak(conn: sqlite3.Connection) -> None:
    """老库惰性建表/补列（新库由 PERSONAL_SCHEMA 直接建好）。"""
    conn.execute(
        """CREATE TABLE IF NOT EXISTS essay_weak_points (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            category TEXT NOT NULL,
            point_name TEXT NOT NULL,
            miss_count INTEGER DEFAULT 0,
            last_status TEXT DEFAULT '',
            last_grade_id INTEGER DEFAULT 0,
            source TEXT DEFAULT '',
            stage INTEGER DEFAULT 1,
            due_at REAL DEFAULT 0,
            updated_at REAL,
            last_rewrite TEXT DEFAULT '',
            last_result TEXT DEFAULT '',
            last_review_at REAL DEFAULT 0,
            review_count INTEGER DEFAULT 0,
            task_id TEXT DEFAULT '',
            topic_id TEXT DEFAULT '',
            material_id TEXT DEFAULT '',
            point_id TEXT DEFAULT '',
            capability TEXT DEFAULT '',
            UNIQUE(category, point_name))""")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS essay_weak_events (
            grade_id INTEGER NOT NULL,
            category TEXT NOT NULL,
            point_name TEXT NOT NULL,
            created_at REAL,
            task_id TEXT DEFAULT '',
            topic_id TEXT DEFAULT '',
            material_id TEXT DEFAULT '',
            point_id TEXT DEFAULT '',
            capability TEXT DEFAULT '',
            status TEXT DEFAULT '',
            score REAL DEFAULT 0,
            full REAL DEFAULT 0,
            evidence_json TEXT DEFAULT '',
            submission_id TEXT DEFAULT '',
            PRIMARY KEY(grade_id, point_name))""")
    _ensure_topic_columns(conn)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(essay_weak_points)")}
    changed = False
    for col, ddl in (
        ("last_rewrite", "TEXT DEFAULT ''"),
        ("last_result", "TEXT DEFAULT ''"),
        ("last_review_at", "REAL DEFAULT 0"),
        ("review_count", "INTEGER DEFAULT 0"),
    ):
        if col not in cols:
            conn.execute(f"ALTER TABLE essay_weak_points ADD COLUMN {col} {ddl}")
            changed = True
    # 老库升级：事件表为空时把每个薄弱点最近一次批改视为已入队，
    # 避免 PERSONAL_SCHEMA 先建好空表后重试该批改重复计数。
    if conn.execute("SELECT COUNT(*) FROM essay_weak_events").fetchone()[0] == 0:
        cur = conn.execute(
            "INSERT OR IGNORE INTO essay_weak_events"
            "(grade_id, category, point_name, created_at)"
            " SELECT last_grade_id, category, point_name, updated_at"
            " FROM essay_weak_points WHERE last_grade_id > 0")
        if cur.rowcount:
            changed = True
    if changed:
        conn.commit()


def _essay_weak_dict(row) -> dict:
    d = dict(row)
    d["reason"] = essay_weak_reason(d.get("category") or "")
    d["repeat"] = int(d.get("miss_count") or 0) >= ESSAY_WEAK_REPEAT_MIN
    return d


def record_essay_weak_points(gid: int, category: str, points, now: float | None = None,
                             context: dict | None = None) -> list[dict]:
    """把一次批改的失分点写进薄弱点复习队列（命中项忽略）。

    只收「缺失 / 部分命中」两种状态；去重键 `(category, point_name)`，
    同一考点再次失分时 miss_count 累加、档位回到第 1 档（艾宾浩斯从头再来）。
    `source` 记为 `essay_grade:{gid}`，便于从复习项反查原始批改。
    同一 `grade_id`（含重试、同批改内同名要点）只计一次，由
    `essay_weak_events(grade_id, point_name)` 保证。
    EXAM-P1-001：事件额外保存任务/材料/评分项/能力/证据/提交版本，
    详情可按评分项追溯，不再只靠同名考点找最近一次批改。
    """
    if not points:
        return []
    now = time.time() if now is None else float(now)
    day = 86400.0
    due_at = now + EBBINGHAUS_DAYS[0] * day
    ctx = context if isinstance(context, dict) else {}
    conn = connect()
    _ensure_essay_weak(conn)
    out: list[dict] = []
    for p in points:
        if not isinstance(p, dict):
            continue
        name = str(p.get("name") or "").strip()
        status = str(p.get("status") or "").strip()
        if not name or status not in ("缺失", "部分命中"):
            continue
        task_id = str(p.get("task_id") or ctx.get("task_id") or "")
        topic_id = str(p.get("topic_id") or ctx.get("topic_id") or "")
        material_id = str(p.get("material_id") or ctx.get("material_id") or "")
        point_id = str(p.get("point_id") or p.get("item_id") or "")
        capability = str(p.get("capability") or "")
        submission_id = str(p.get("submission_id") or ctx.get("submission_id") or "")
        ev = p.get("evidence")
        evidence_json = (json.dumps(ev, ensure_ascii=False)
                         if isinstance(ev, dict) else str(p.get("evidence_json") or ""))
        score = float(p.get("score") or 0)
        full = float(p.get("full") or 0)
        before = conn.total_changes
        conn.execute(
            "INSERT OR IGNORE INTO essay_weak_events"
            "(grade_id,category,point_name,created_at,task_id,topic_id,"
            " material_id,point_id,capability,status,score,full,"
            " evidence_json,submission_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (int(gid), category, name, now, task_id, topic_id, material_id,
             point_id, capability, status, score, full, evidence_json,
             submission_id))
        if conn.total_changes == before:
            # 同一批改记录已处理过该要点：不重复累计，只回读当前状态
            row = conn.execute(
                "SELECT * FROM essay_weak_points WHERE category=? AND point_name=?",
                (category, name)).fetchone()
            if row:
                item = _essay_weak_dict(row)
                item["status"] = item.get("last_status") or status
                item["deduped"] = True
                out.append(item)
            continue
        prev = conn.execute(
            "SELECT id, miss_count FROM essay_weak_points"
            " WHERE category=? AND point_name=?",
            (category, name)).fetchone()
        if prev:
            wid = int(prev["id"])
            miss = int(prev["miss_count"] or 0) + 1
            conn.execute(
                "UPDATE essay_weak_points SET miss_count=?, last_status=?,"
                " last_grade_id=?, source=?, stage=1, due_at=?, updated_at=?,"
                " task_id=?, topic_id=?, material_id=?, point_id=?, capability=?"
                " WHERE id=?",
                (miss, status, int(gid), f"essay_grade:{gid}", due_at, now,
                 task_id, topic_id, material_id, point_id, capability, wid))
        else:
            miss = 1
            cur = conn.execute(
                "INSERT INTO essay_weak_points"
                "(category,point_name,miss_count,last_status,last_grade_id,"
                " source,stage,due_at,updated_at,task_id,topic_id,material_id,"
                " point_id,capability) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (category, name, miss, status, int(gid),
                 f"essay_grade:{gid}", 1, due_at, now, task_id, topic_id,
                 material_id, point_id, capability))
            wid = int(cur.lastrowid or 0)
        out.append({
            "id": wid,
            "category": category,
            "point_name": name,
            "reason": essay_weak_reason(category),
            "status": status,
            "miss_count": miss,
            "repeat": miss >= ESSAY_WEAK_REPEAT_MIN,
            "source": f"essay_grade:{gid}",
            "stage": 1,
            "due_at": due_at,
            "task_id": task_id,
            "topic_id": topic_id,
            "material_id": material_id,
            "point_id": point_id,
            "capability": capability,
            "deduped": False,
        })
    conn.commit()
    conn.close()
    return out


def list_essay_weak_points(category: str = "", due_only: bool = False,
                           limit: int = 100) -> list[dict]:
    """复习队列：按失分次数降序（同次数按最近失分时间降序）。"""
    conn = connect()
    _ensure_essay_weak(conn)
    sql = ("SELECT id, category, point_name, miss_count, last_status,"
           " last_grade_id, source, stage, due_at, updated_at,"
           " last_rewrite, last_result, last_review_at, review_count,"
           " task_id, topic_id, material_id, point_id, capability"
           " FROM essay_weak_points WHERE 1=1")
    args: list = []
    if category:
        sql += " AND category=?"
        args.append(category)
    if due_only:
        sql += " AND due_at <= ?"
        args.append(time.time())
    sql += " ORDER BY miss_count DESC, updated_at DESC LIMIT ?"
    args.append(max(1, min(500, int(limit))))
    rows = conn.execute(sql, args).fetchall()
    conn.close()
    return [_essay_weak_dict(r) for r in rows]


def get_essay_weak_detail(wid: int) -> dict | None:
    """单个薄弱点详情：含关联批改记录；批改记录缺失时返回可读提示。"""
    conn = connect()
    _ensure_essay_weak(conn)
    row = conn.execute(
        "SELECT * FROM essay_weak_points WHERE id=?", (int(wid),)).fetchone()
    if not row:
        conn.close()
        return None
    d = _essay_weak_dict(row)
    grade = None
    gid = int(d.get("last_grade_id") or 0)
    if gid > 0:
        g = conn.execute(
            "SELECT id, category, question, answer, total_score, result, score,"
            " level, points_json, dims_json, rewrite_json, task_id, topic_id,"
            " material_id, material_version, checklist_version, submission_id,"
            " source, snapshot_json, parent_submission_id, revised_item_id,"
            " hint_used, review_scope, created_at"
            " FROM essay_grades WHERE id=?", (gid,)).fetchone()
        if g:
            grade = dict(g)
            try:
                grade["points"] = json.loads(grade.get("points_json") or "[]")
            except (TypeError, ValueError):
                grade["points"] = []
            try:
                grade["snapshot"] = json.loads(grade.get("snapshot_json") or "null")
            except (TypeError, ValueError):
                grade["snapshot"] = None
    # 评分项级追溯：同名考点跨材料时，逐条列出对应批改/原题/证据
    occurrences: list[dict] = []
    occ_rows = conn.execute(
        "SELECT e.grade_id, e.category, e.point_name, e.task_id, e.topic_id,"
        " e.material_id, e.point_id, e.capability, e.status, e.score, e.full,"
        " e.evidence_json, e.submission_id, e.created_at,"
        " g.question, g.answer, g.source, g.snapshot_json, g.checklist_version"
        " FROM essay_weak_events e LEFT JOIN essay_grades g ON g.id=e.grade_id"
        " WHERE e.category=? AND e.point_name=?"
        " ORDER BY e.grade_id DESC LIMIT 30",
        (d.get("category") or "", d.get("point_name") or "")).fetchall()
    for r in occ_rows:
        o = dict(r)
        snap = {}
        try:
            snap = json.loads(o.get("snapshot_json") or "{}") or {}
        except (TypeError, ValueError):
            snap = {}
        try:
            o["evidence"] = json.loads(o.get("evidence_json") or "null")
        except (TypeError, ValueError):
            o["evidence"] = None
        o.pop("snapshot_json", None)
        o["question"] = o.get("question") or snap.get("question", "")
        o["task_title"] = snap.get("task_title", "")
        o["material_title"] = snap.get("material_title", "")
        o["topic_title"] = snap.get("topic_title", "")
        occurrences.append(o)
    # 补写版本：取最近一次批改对应任务的作答版本（原答 + 修订）
    rewrite_versions: list[dict] = []
    task_id = d.get("task_id") or (grade or {}).get("task_id") or ""
    if not task_id:
        task_id = next((o.get("task_id") for o in occurrences if o.get("task_id")), "")
    if task_id:
        for s in conn.execute(
                "SELECT submission_id, task_id, topic_id, material_id, answer,"
                " hint_used, mode, parent_submission_id, revised_item_id,"
                " version, grade_id, created_at FROM topic_submissions"
                " WHERE task_id=? ORDER BY id ASC LIMIT 30", (task_id,)).fetchall():
            rewrite_versions.append(dict(s))
    conn.close()
    # 能力、原题与新材料复测建议
    capability = d.get("capability") or ""
    if not capability:
        for p in (grade or {}).get("points") or []:
            if str(p.get("name") or p.get("point_name") or "") == d.get("point_name"):
                capability = str(p.get("capability") or "")
                if capability:
                    break
    d["capability"] = capability
    retest_tasks: list[dict] = []
    if capability:
        try:
            from . import local_topics as _lt
            retest_tasks = _lt.find_tasks_by_capability(
                capability, exclude_topic_id=d.get("topic_id") or
                (grade or {}).get("topic_id") or "")
        except Exception:  # noqa: BLE001
            retest_tasks = []
    d["grade"] = grade
    d["occurrences"] = occurrences
    d["rewrite_versions"] = rewrite_versions
    d["retest_tasks"] = retest_tasks
    d["grade_missing"] = grade is None
    if grade is None:
        d["grade_hint"] = (
            f"关联的批改记录（#{gid}）已不存在，仍可回看失分点并补写自评。"
            if gid > 0 else "该失分点未关联批改记录，仍可补写要点并提交自评。")
    else:
        d["grade_hint"] = ""
    return d


def review_essay_weak_point(wid: int, passed: bool, rewrite: str = "",
                            now: float | None = None) -> dict | None:
    """提交失分点复习自评并更新艾宾浩斯排期。

    通过：档位升一档（封顶 30 天档）；未通过：回到第 1 档（1 天后）。
    补写内容与自评结果一并持久化，便于再次打开页面查看。
    """
    now = time.time() if now is None else float(now)
    conn = connect()
    _ensure_essay_weak(conn)
    row = conn.execute(
        "SELECT * FROM essay_weak_points WHERE id=?", (int(wid),)).fetchone()
    if not row:
        conn.close()
        return None
    stage = int(row["stage"] or 1)
    if passed:
        stage = min(stage + 1, len(EBBINGHAUS_DAYS))
    else:
        stage = 1
    due_at = now + EBBINGHAUS_DAYS[stage - 1] * 86400.0
    result = "passed" if passed else "failed"
    rewrite = (rewrite or "").strip()[:4000]
    conn.execute(
        "UPDATE essay_weak_points SET stage=?, due_at=?, last_result=?,"
        " last_rewrite=?, last_review_at=?,"
        " review_count=COALESCE(review_count, 0) + 1, updated_at=? WHERE id=?",
        (stage, due_at, result, rewrite, now, now, int(wid)))
    conn.commit()
    row = conn.execute(
        "SELECT * FROM essay_weak_points WHERE id=?", (int(wid),)).fetchone()
    conn.close()
    return _essay_weak_dict(row) if row else None


def essay_weak_overview(limit: int = 8) -> dict:
    """双端共用的失分点复习摘要：概览 + 最近薄弱点列表。"""
    return {
        "summary": essay_weak_summary(),
        "items": list_essay_weak_points(limit=limit),
    }


def essay_weak_summary() -> dict:
    """薄弱点概览：总数 / 今日到期数 / 反复错数。"""
    conn = connect()
    _ensure_essay_weak(conn)
    now = time.time()
    row = conn.execute(
        "SELECT COUNT(*) total,"
        " SUM(CASE WHEN due_at<=? THEN 1 ELSE 0 END) due,"
        " SUM(CASE WHEN miss_count>=? THEN 1 ELSE 0 END) repeated"
        " FROM essay_weak_points", (now, ESSAY_WEAK_REPEAT_MIN)).fetchone()
    conn.close()
    return {
        "total": int(row["total"] or 0),
        "due": int(row["due"] or 0),
        "repeated": int(row["repeated"] or 0),
    }


# ---------------- 时政抓取去重（功能 2.2） ----------------

def _ensure_sz_seen(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS shizheng_seen(
            url TEXT PRIMARY KEY, period TEXT DEFAULT '',
            created_at REAL DEFAULT 0)""")


def seen_shizheng_urls() -> set[str]:
    """已抓取过的时政 URL 集合（增量去重用）。"""
    conn = connect()
    _ensure_sz_seen(conn)
    rows = conn.execute("SELECT url FROM shizheng_seen").fetchall()
    conn.close()
    return {r["url"] for r in rows}


def mark_shizheng_seen(pairs: list[tuple[str, str]]) -> int:
    """记录已抓取 URL（pairs: [(url, period), ...]），返回新增条数。"""
    if not pairs:
        return 0
    conn = connect()
    _ensure_sz_seen(conn)
    before = conn.execute("SELECT COUNT(*) c FROM shizheng_seen").fetchone()["c"]
    conn.executemany(
        "INSERT OR IGNORE INTO shizheng_seen(url,period,created_at) VALUES(?,?,?)",
        [(u, p, time.time()) for u, p in pairs])
    conn.commit()
    after = conn.execute("SELECT COUNT(*) c FROM shizheng_seen").fetchone()["c"]
    conn.close()
    return after - before


# ---------------- 能力雷达 & 学习计划（功能 2.1） ----------------

# 雷达 5 个客观模块（与 MODULE_ORDER 一致），另加「综应」维度
RADAR_MODULES = ["常识判断", "言语理解", "数量关系", "判断推理", "资料分析"]


def _radar_level(rate, n: int) -> str:
    """三档水平（与掌握度图谱同阈值：≥80% 强 / ≥50% 中 / <50% 弱）。"""
    if not n or rate is None:
        return "未练"
    if rate >= 0.8:
        return "强"
    if rate >= 0.5:
        return "中"
    return "弱"


def ability_radar() -> list[dict]:
    """能力雷达：5 个客观模块正确率 + 综应（申论/综应批改平均得分率）。

    返回 [{module, n, correct, rate, level}]；rate 为 0~1，未练为 None。
    """
    conn = connect()
    rows = conn.execute(
        f"""SELECT {_eff_module_sql('d')} m, SUM(a.correct IS NOT NULL) n,
                  SUM(CASE WHEN a.correct=1 THEN 1 ELSE 0 END) ok
           FROM answers a JOIN documents d ON d.id=a.doc_id
           WHERE d.module!='' GROUP BY {_eff_module_sql('d')}""").fetchall()
    stat = {r["m"]: (r["n"], r["ok"] or 0) for r in rows}
    _ensure_grade_score(conn)
    g = conn.execute(
        "SELECT AVG(score*1.0/total_score) r, COUNT(*) n"
        " FROM essay_grades WHERE total_score>0 AND score>0").fetchone()
    conn.close()

    out = []
    for m in RADAR_MODULES:
        n, ok = stat.get(m, (0, 0))
        rate = (ok / n) if n else None
        out.append({"module": m, "n": n, "correct": ok,
                    "rate": round(rate, 4) if rate is not None else None,
                    "level": _radar_level(rate, n)})
    gn, gr = (g["n"] or 0), g["r"]
    out.append({"module": "综应", "n": gn, "correct": 0,
                "rate": round(gr, 4) if gr is not None else None,
                "level": _radar_level(gr, gn)})
    return out


def _ensure_study_plan(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS study_plan(
            day TEXT, module TEXT, n INTEGER DEFAULT 0,
            done INTEGER DEFAULT 0, kaodian TEXT DEFAULT '',
            PRIMARY KEY(day, module))""")


def _ensure_plan_tables(conn: sqlite3.Connection) -> None:
    """EXAM-P1-002 v17：生成版本 / 稳定任务 / 练习事件（个人数据表）。"""
    conn.execute(
        """CREATE TABLE IF NOT EXISTS plan_generations(
            generation_id TEXT PRIMARY KEY,
            created_at REAL DEFAULT 0,
            targets_json TEXT NOT NULL DEFAULT '[]',
            params_json TEXT NOT NULL DEFAULT '{}',
            summary_json TEXT NOT NULL DEFAULT '{}',
            idempotency_key TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'active')"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS plan_tasks(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL UNIQUE,
            generation_id TEXT NOT NULL DEFAULT '',
            plan_version INTEGER NOT NULL DEFAULT 1,
            day TEXT NOT NULL DEFAULT '',
            target_key TEXT NOT NULL DEFAULT '',
            targets_json TEXT NOT NULL DEFAULT '[]',
            common INTEGER NOT NULL DEFAULT 0,
            module TEXT NOT NULL DEFAULT '',
            kaodian TEXT NOT NULL DEFAULT '',
            n INTEGER NOT NULL DEFAULT 0,
            minutes INTEGER NOT NULL DEFAULT 0,
            done INTEGER NOT NULL DEFAULT 0,
            locked INTEGER NOT NULL DEFAULT 0,
            lock_reason TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'planned',
            kind TEXT NOT NULL DEFAULT 'practice',
            purpose TEXT NOT NULL DEFAULT '',
            difficulty TEXT NOT NULL DEFAULT '',
            batch TEXT NOT NULL DEFAULT '',
            round INTEGER NOT NULL DEFAULT 0,
            material_fp TEXT NOT NULL DEFAULT '',
            material_group TEXT NOT NULL DEFAULT '',
            task_ref TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT 'generated',
            order_idx INTEGER NOT NULL DEFAULT 0,
            started_at REAL NOT NULL DEFAULT 0,
            created_at REAL NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL DEFAULT 0,
            archived_at REAL NOT NULL DEFAULT 0,
            meta_json TEXT NOT NULL DEFAULT '{}')"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_plan_tasks_day ON plan_tasks(day)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_plan_tasks_gen ON plan_tasks(generation_id)"
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS plan_events(
            event_id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL DEFAULT '',
            session_id TEXT NOT NULL DEFAULT '',
            account TEXT NOT NULL DEFAULT '',
            kind TEXT NOT NULL DEFAULT 'first',
            target TEXT NOT NULL DEFAULT '',
            targets_json TEXT NOT NULL DEFAULT '[]',
            module TEXT NOT NULL DEFAULT '',
            kaodian TEXT NOT NULL DEFAULT '',
            capability TEXT NOT NULL DEFAULT '',
            doc_id INTEGER NOT NULL DEFAULT 0,
            qid TEXT NOT NULL DEFAULT '',
            material_fp TEXT NOT NULL DEFAULT '',
            correct INTEGER,
            independent INTEGER NOT NULL DEFAULT 0,
            hint_used INTEGER NOT NULL DEFAULT 0,
            pre_hint TEXT NOT NULL DEFAULT '',
            score REAL DEFAULT 0,
            full_score REAL DEFAULT 0,
            budget_minutes REAL DEFAULT 0,
            actual_minutes REAL DEFAULT 0,
            start_at REAL NOT NULL DEFAULT 0,
            end_at REAL NOT NULL DEFAULT 0,
            local_day TEXT NOT NULL DEFAULT '',
            occurred_at REAL NOT NULL DEFAULT 0,
            meta_json TEXT NOT NULL DEFAULT '{}',
            created_at REAL NOT NULL DEFAULT 0)"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_plan_events_day ON plan_events(local_day)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_plan_events_task ON plan_events(task_id)"
    )


def _migrate_legacy_study_plan(conn: sqlite3.Connection) -> int:
    """把旧 study_plan 导入 plan_tasks（source='legacy'，幂等）。

    旧表按 (day, module) 唯一；新表用稳定 task_id=`legacy-<day>-<module>` 防重复导入。
    日期、模块、考点、题量、完成状态逐项保留，兼容视图与旧数据完全一致。
    """
    _ensure_study_plan(conn)
    try:
        rows = conn.execute(
            "SELECT day,module,n,done,kaodian FROM study_plan ORDER BY day,module"
        ).fetchall()
    except sqlite3.OperationalError:
        return 0
    now = time.time()
    added = 0
    for r in rows:
        task_id = f"legacy-{r['day']}-{r['module']}"
        exists = conn.execute(
            "SELECT 1 FROM plan_tasks WHERE task_id=?", (task_id,)).fetchone()
        if exists:
            continue
        done = 1 if r["done"] else 0
        conn.execute(
            """INSERT OR IGNORE INTO plan_tasks
               (task_id,generation_id,plan_version,day,target_key,targets_json,common,
                module,kaodian,n,minutes,done,locked,status,kind,source,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (task_id, "legacy", 1, r["day"], "", "[]", 0,
             r["module"], r["kaodian"] or "", int(r["n"] or 0), 0, done, 0,
             "done" if done else "planned", "practice", "legacy", now, now))
        added += 1
    return added


def _plan_task_dict(row) -> dict:
    d = dict(row)
    try:
        d["targets"] = json.loads(d.get("targets_json") or "[]")
    except (TypeError, ValueError):
        d["targets"] = []
    try:
        d["meta"] = json.loads(d.get("meta_json") or "{}")
    except (TypeError, ValueError):
        d["meta"] = {}
    d["done"] = int(d.get("done") or 0)
    d["common"] = bool(d.get("common"))
    d["locked"] = bool(d.get("locked"))
    return d


def save_study_plan(items: list[dict]) -> int:
    """覆盖式保存计划（旧接口兼容）：清掉 items 覆盖到的日期再写入，并同步新表。"""
    if not items:
        return 0
    conn = connect()
    _ensure_study_plan(conn)
    _ensure_plan_tables(conn)
    days = sorted({it["day"] for it in items})
    conn.executemany("DELETE FROM study_plan WHERE day=?", [(d,) for d in days])
    conn.executemany(
        "INSERT OR REPLACE INTO study_plan(day,module,n,done,kaodian)"
        " VALUES(?,?,?,?,?)",
        [(it["day"], it["module"], int(it.get("n") or 0),
          int(it.get("done") or 0), it.get("kaodian") or "") for it in items])
    conn.executemany(
        "DELETE FROM plan_tasks WHERE day=? AND source='legacy' AND generation_id='legacy'",
        [(d,) for d in days])
    now = time.time()
    for it in items:
        task_id = f"legacy-{it['day']}-{it['module']}"
        done = 1 if it.get("done") else 0
        conn.execute(
            """INSERT OR REPLACE INTO plan_tasks
               (task_id,generation_id,plan_version,day,target_key,targets_json,common,
                module,kaodian,n,minutes,done,locked,status,kind,source,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (task_id, "legacy", 1, it["day"], "", "[]", 0, it["module"],
             it.get("kaodian") or "", int(it.get("n") or 0),
             int(it.get("minutes") or 0), done, 0,
             "done" if done else "planned", "practice", "legacy", now, now))
    conn.commit()
    conn.close()
    return len(items)


def list_study_plan(day_from: str = "", include_archived: bool = False) -> list[dict]:
    """计划任务列表（新表优先，兼容旧字段 day/module/n/done/kaodian）。"""
    conn = connect()
    _ensure_study_plan(conn)
    _ensure_plan_tables(conn)
    _migrate_legacy_study_plan(conn)
    sql = "SELECT * FROM plan_tasks"
    where: list[str] = []
    args: list = []
    if day_from:
        where.append("day>=?")
        args.append(day_from)
    if not include_archived:
        where.append("archived_at=0")
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY day, order_idx, id"
    rows = conn.execute(sql, tuple(args)).fetchall()
    conn.commit()
    conn.close()
    return [_plan_task_dict(r) for r in rows]


def get_plan_task(task_id: str) -> dict | None:
    conn = connect()
    _ensure_plan_tables(conn)
    row = conn.execute(
        "SELECT * FROM plan_tasks WHERE task_id=?", (str(task_id or ""),)).fetchone()
    conn.close()
    return _plan_task_dict(row) if row else None


def plan_toggle_choices(day: str, module: str) -> list[dict]:
    """旧接口按 day+module 勾选时，同名多项需让用户选择具体任务。"""
    conn = connect()
    _ensure_plan_tables(conn)
    rows = conn.execute(
        "SELECT * FROM plan_tasks WHERE day=? AND module=? AND archived_at=0"
        " ORDER BY order_idx, id", (str(day or ""), str(module or ""))).fetchall()
    conn.close()
    return [_plan_task_dict(r) for r in rows]


def toggle_plan_task(task_id: str, done: bool) -> bool:
    conn = connect()
    _ensure_plan_tables(conn)
    now = time.time()
    row = conn.execute(
        "SELECT * FROM plan_tasks WHERE task_id=?", (str(task_id or ""),)).fetchone()
    if not row:
        conn.close()
        return False
    status = "done" if done else (
        "started" if float(row["started_at"] or 0) > 0 else "planned")
    conn.execute(
        "UPDATE plan_tasks SET done=?, status=?, updated_at=? WHERE task_id=?",
        (1 if done else 0, status, now, str(task_id)))
    # 旧表同步（同名唯一时）
    if row["day"] and row["module"]:
        cnt = conn.execute(
            "SELECT COUNT(*) c FROM plan_tasks WHERE day=? AND module=? AND archived_at=0",
            (row["day"], row["module"])).fetchone()["c"]
        if int(cnt or 0) == 1:
            conn.execute(
                "UPDATE study_plan SET done=? WHERE day=? AND module=?",
                (1 if done else 0, row["day"], row["module"]))
    conn.commit()
    conn.close()
    return True


def toggle_study_plan(day: str, module: str, done: bool) -> bool:
    conn = connect()
    _ensure_study_plan(conn)
    _ensure_plan_tables(conn)
    rows = conn.execute(
        "SELECT task_id FROM plan_tasks WHERE day=? AND module=? AND archived_at=0",
        (str(day or ""), str(module or ""))).fetchall()
    now = time.time()
    if len(rows) == 1:
        tid = rows[0]["task_id"]
        status = "done" if done else "planned"
        conn.execute(
            "UPDATE plan_tasks SET done=?, status=?, updated_at=? WHERE task_id=?",
            (1 if done else 0, status, now, tid))
        conn.execute("UPDATE study_plan SET done=? WHERE day=? AND module=?",
                     (1 if done else 0, day, module))
        conn.commit()
        conn.close()
        return True
    if len(rows) > 1:
        # 同名多项：旧接口不做猜测，交由 API 提示选择 task_id
        conn.close()
        return False
    cur = conn.execute("UPDATE study_plan SET done=? WHERE day=? AND module=?",
                       (1 if done else 0, day, module))
    conn.commit()
    ok = cur.rowcount > 0
    conn.close()
    return ok


def study_plan_summary(today: str = "") -> dict:
    """计划进度：总题量/已完成/按天聚合/今日任务（新任务视图兼容旧字段）。"""
    items = list_study_plan()
    total = sum(int(it["n"] or 0) for it in items)
    done = sum(int(it["n"] or 0) for it in items if it["done"])
    by_day: dict[str, dict] = {}
    for it in items:
        d = by_day.setdefault(it["day"], {"day": it["day"], "total": 0, "done": 0,
                                          "modules": 0, "all_done": True})
        d["total"] += int(it["n"] or 0)
        d["modules"] += 1
        if it["done"]:
            d["done"] += int(it["n"] or 0)
        else:
            d["all_done"] = False
    today_items = [it for it in items if it["day"] == today] if today else []
    return {
        "total": total, "done": done,
        "rate": round(done / total, 4) if total else 0.0,
        "days": sorted(by_day.values(), key=lambda x: x["day"]),
        "today": today_items,
    }


# ---------------- EXAM-P1-002：生成版本与练习事件 ----------------

def save_plan_generation(generation_id: str, targets: list, params: dict,
                         summary: dict, idempotency_key: str = "") -> dict:
    conn = connect()
    _ensure_plan_tables(conn)
    now = time.time()
    conn.execute(
        """INSERT OR REPLACE INTO plan_generations
           (generation_id,created_at,targets_json,params_json,summary_json,
            idempotency_key,status)
           VALUES(?,?,?,?,?,?, 'active')""",
        (str(generation_id), now, json.dumps(targets or [], ensure_ascii=False),
         json.dumps(params or {}, ensure_ascii=False),
         json.dumps(summary or {}, ensure_ascii=False),
         str(idempotency_key or "")))
    conn.commit()
    row = conn.execute(
        "SELECT * FROM plan_generations WHERE generation_id=?",
        (str(generation_id),)).fetchone()
    conn.close()
    return _plan_generation_dict(row)


def _plan_generation_dict(row) -> dict:
    d = dict(row)
    for k in ("targets_json", "params_json", "summary_json"):
        try:
            d[k[:-5]] = json.loads(d.get(k) or "null")
        except (TypeError, ValueError):
            d[k[:-5]] = [] if k == "targets_json" else {}
        d.pop(k, None)
    return d


def get_plan_generation(generation_id: str) -> dict | None:
    conn = connect()
    _ensure_plan_tables(conn)
    row = conn.execute(
        "SELECT * FROM plan_generations WHERE generation_id=?",
        (str(generation_id or ""),)).fetchone()
    conn.close()
    return _plan_generation_dict(row) if row else None


def find_plan_generation_by_key(idempotency_key: str) -> dict | None:
    key = str(idempotency_key or "").strip()
    if not key:
        return None
    conn = connect()
    _ensure_plan_tables(conn)
    row = conn.execute(
        "SELECT * FROM plan_generations WHERE idempotency_key=?"
        " ORDER BY created_at DESC LIMIT 1", (key,)).fetchone()
    conn.close()
    return _plan_generation_dict(row) if row else None


def list_plan_generations(limit: int = 20) -> list[dict]:
    conn = connect()
    _ensure_plan_tables(conn)
    rows = conn.execute(
        "SELECT * FROM plan_generations ORDER BY created_at DESC LIMIT ?",
        (max(1, int(limit)),)).fetchall()
    conn.close()
    return [_plan_generation_dict(r) for r in rows]


def insert_plan_tasks(tasks: list[dict], generation_id: str,
                      plan_version: int = 1) -> int:
    """写入一批新任务（稳定 task_id 已存在则跳过，保证重复生成幂等）。"""
    if not tasks:
        return 0
    conn = connect()
    _ensure_plan_tables(conn)
    now = time.time()
    n = 0
    for i, t in enumerate(tasks):
        tid = str(t.get("task_id") or "")
        if not tid:
            continue
        if conn.execute("SELECT 1 FROM plan_tasks WHERE task_id=?", (tid,)).fetchone():
            continue
        conn.execute(
            """INSERT INTO plan_tasks
               (task_id,generation_id,plan_version,day,target_key,targets_json,common,
                module,kaodian,n,minutes,done,locked,lock_reason,status,kind,purpose,
                difficulty,batch,round,material_fp,material_group,task_ref,source,
                order_idx,started_at,created_at,updated_at,archived_at,meta_json)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (tid, str(generation_id or ""), int(plan_version or 1),
             str(t.get("day") or ""), str(t.get("target_key") or ""),
             json.dumps(t.get("targets") or [], ensure_ascii=False),
             1 if t.get("common") else 0,
             str(t.get("module") or ""), str(t.get("kaodian") or ""),
             int(t.get("n") or 0), int(t.get("minutes") or 0),
             1 if t.get("done") else 0, 1 if t.get("locked") else 0,
             str(t.get("lock_reason") or ""),
             str(t.get("status") or ("done" if t.get("done") else "planned")),
             str(t.get("kind") or "practice"), str(t.get("purpose") or ""),
             str(t.get("difficulty") or ""), str(t.get("batch") or ""),
             int(t.get("round") or 0), str(t.get("material_fp") or ""),
             str(t.get("material_group") or ""), str(t.get("task_ref") or ""),
             str(t.get("source") or "generated"), int(t.get("order_idx", i)),
             float(t.get("started_at") or 0), now, now, 0,
             json.dumps(t.get("meta") or {}, ensure_ascii=False)))
        n += 1
    conn.commit()
    conn.close()
    return n


def delete_plan_tasks(task_ids: list[str]) -> int:
    ids = [str(t) for t in (task_ids or []) if str(t or "").strip()]
    if not ids:
        return 0
    conn = connect()
    _ensure_plan_tables(conn)
    ph = ",".join("?" * len(ids))
    cur = conn.execute(f"DELETE FROM plan_tasks WHERE task_id IN ({ph})", tuple(ids))
    conn.commit()
    conn.close()
    return int(cur.rowcount or 0)


def archive_plan_tasks(target: str, before_day: str = "") -> int:
    """归档某目标在指定日期之前的未完成任务（目标过期）。"""
    conn = connect()
    _ensure_plan_tables(conn)
    now = time.time()
    rows = conn.execute(
        "SELECT * FROM plan_tasks WHERE archived_at=0").fetchall()
    n = 0
    for r in rows:
        d = _plan_task_dict(r)
        if target and target not in (d.get("targets") or []) and d.get("target_key") != target:
            continue
        if before_day and str(d.get("day") or "") >= before_day:
            continue
        if d.get("done"):
            continue
        conn.execute(
            "UPDATE plan_tasks SET status='archived', archived_at=?, updated_at=?"
            " WHERE task_id=?", (now, now, d["task_id"]))
        n += 1
    conn.commit()
    conn.close()
    return n


def update_plan_task(task_id: str, **fields) -> bool:
    allowed = {
        "day", "minutes", "n", "done", "locked", "lock_reason", "status",
        "started_at", "archived_at", "targets_json", "target_key", "meta_json",
        "purpose", "kind", "order_idx",
    }
    sets = []
    args: list = []
    for k, v in fields.items():
        if k not in allowed:
            continue
        if k in ("targets_json", "meta_json"):
            v = json.dumps(v, ensure_ascii=False)
        sets.append(f"{k}=?")
        args.append(v)
    if not sets:
        return False
    sets.append("updated_at=?")
    args.append(time.time())
    args.append(str(task_id or ""))
    conn = connect()
    _ensure_plan_tables(conn)
    cur = conn.execute(
        f"UPDATE plan_tasks SET {', '.join(sets)} WHERE task_id=?", tuple(args))
    conn.commit()
    conn.close()
    return cur.rowcount > 0


def record_plan_events(events: list[dict]) -> dict:
    """幂等写入练习事件：按 event_id 去重，重复同步/重试不累加。"""
    conn = connect()
    _ensure_plan_tables(conn)
    now = time.time()
    inserted = 0
    replayed = 0
    stored: list[dict] = []
    acct = str(current_user() or "")
    for raw in events or []:
        if not isinstance(raw, dict):
            continue
        ev = _normalize_plan_event(raw, acct, now)
        if not ev:
            continue
        cur = conn.execute(
            """INSERT OR IGNORE INTO plan_events
               (event_id,task_id,session_id,account,kind,target,targets_json,
                module,kaodian,capability,doc_id,qid,material_fp,correct,independent,
                hint_used,pre_hint,score,full_score,budget_minutes,actual_minutes,
                start_at,end_at,local_day,occurred_at,meta_json,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (ev["event_id"], ev["task_id"], ev["session_id"], ev["account"],
             ev["kind"], ev["target"], json.dumps(ev["targets"], ensure_ascii=False),
             ev["module"], ev["kaodian"], ev["capability"], ev["doc_id"],
             ev["qid"], ev["material_fp"], ev["correct"], ev["independent"],
             ev["hint_used"], ev["pre_hint"], ev["score"], ev["full_score"],
             ev["budget_minutes"], ev["actual_minutes"], ev["start_at"],
             ev["end_at"], ev["local_day"], ev["occurred_at"],
             json.dumps(ev["meta"], ensure_ascii=False), now))
        if cur.rowcount:
            inserted += 1
        else:
            replayed += 1
        stored.append(ev)
    conn.commit()
    conn.close()
    return {"ok": True, "inserted": inserted, "replayed": replayed,
            "total": len(events or []), "events": stored}


def _event_target_snapshot(raw: dict, task_row=None) -> tuple[str, list]:
    """作答时目标快照：显式传入优先，其次任务归属；缺目标归未归属（''）。"""
    targets: list[str] = []
    t_in = raw.get("targets")
    if isinstance(t_in, (list, tuple)):
        targets = [str(x) for x in t_in if str(x or "").strip()]
    t = str(raw.get("target") or "").strip()
    if t and t not in targets:
        targets = [t] + targets
    if not targets and task_row is not None:
        try:
            targets = json.loads(task_row["targets_json"] or "[]")
        except (TypeError, ValueError):
            targets = []
        if not targets and str(task_row["target_key"] or ""):
            targets = [str(task_row["target_key"])]
    if t:
        primary = t
    elif targets:
        primary = targets[0]
    else:
        primary = ""
    return primary, targets


def _normalize_plan_event(raw: dict, acct: str, now: float) -> dict | None:
    event_id = str(raw.get("event_id") or "").strip()
    if not event_id:
        event_id = "ev-" + uuid.uuid4().hex[:16]
    try:
        doc_id = int(raw.get("doc_id") or 0)
    except (TypeError, ValueError):
        doc_id = 0
    correct = _tri_bool(raw.get("correct"))
    hint_used = 1 if _tri_bool(raw.get("hint_used")) else 0
    pre_hint = str(raw.get("pre_hint") or "").strip().lower()
    if pre_hint in ("1", "true", "yes"):
        pre_hint = "hint"
    if pre_hint not in ("", "material", "reference", "hint"):
        pre_hint = "hint" if pre_hint else ""
    kind = str(raw.get("kind") or "first").strip().lower()
    independent_in = raw.get("independent")
    if independent_in is None:
        independent = 1 if (not hint_used and pre_hint in ("", "none")) else 0
    else:
        independent = 1 if _tri_bool(independent_in) else 0
    try:
        start_at = float(raw.get("start_at") or 0)
    except (TypeError, ValueError):
        start_at = 0.0
    try:
        end_at = float(raw.get("end_at") or 0)
    except (TypeError, ValueError):
        end_at = 0.0
    try:
        occurred_at = float(raw.get("occurred_at") or 0)
    except (TypeError, ValueError):
        occurred_at = 0.0
    if not occurred_at:
        occurred_at = end_at or start_at or now
    if not start_at and end_at and float(raw.get("actual_minutes") or 0) > 0:
        start_at = end_at - float(raw.get("actual_minutes") or 0) * 60
    if not end_at and start_at and float(raw.get("actual_minutes") or 0) > 0:
        end_at = start_at + float(raw.get("actual_minutes") or 0) * 60
    if not start_at:
        start_at = occurred_at
    if not end_at:
        end_at = start_at
    actual_minutes = raw.get("actual_minutes")
    if actual_minutes in (None, ""):
        actual_minutes = max(0.0, (end_at - start_at) / 60.0)
    try:
        actual_minutes = float(actual_minutes)
    except (TypeError, ValueError):
        actual_minutes = 0.0
    try:
        budget_minutes = float(raw.get("budget_minutes") or 0)
    except (TypeError, ValueError):
        budget_minutes = 0.0
    try:
        score = float(raw.get("score") or 0)
        full_score = float(raw.get("full_score") or 0)
    except (TypeError, ValueError):
        score = 0.0
        full_score = 0.0
    local_day = str(raw.get("local_day") or "").strip()
    if not local_day:
        local_day = time.strftime("%Y-%m-%d", time.localtime(start_at or occurred_at))
    task_id = str(raw.get("task_id") or "").strip()
    task_row = None
    if task_id:
        try:
            conn = connect()
            task_row = conn.execute(
                "SELECT targets_json,target_key FROM plan_tasks WHERE task_id=?",
                (task_id,)).fetchone()
            conn.close()
        except sqlite3.Error:
            task_row = None
    target, targets = _event_target_snapshot(raw, task_row)
    meta = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
    if raw.get("self_score") is not None:
        meta = {**meta, "self_score": raw.get("self_score")}
    if raw.get("ai_score") is not None:
        meta = {**meta, "ai_score": raw.get("ai_score")}
    if raw.get("stage"):
        meta = {**meta, "stage": raw.get("stage")}
    return {
        "event_id": event_id, "task_id": task_id,
        "session_id": str(raw.get("session_id") or ""),
        "account": str(raw.get("account") or acct),
        "kind": kind, "target": target, "targets": targets,
        "module": str(raw.get("module") or ""),
        "kaodian": str(raw.get("kaodian") or ""),
        "capability": str(raw.get("capability") or ""),
        "doc_id": doc_id, "qid": str(raw.get("qid") or ""),
        "material_fp": str(raw.get("material_fp") or ""),
        "correct": None if correct is None else (1 if correct else 0),
        "independent": independent, "hint_used": hint_used,
        "pre_hint": pre_hint, "score": score, "full_score": full_score,
        "budget_minutes": budget_minutes, "actual_minutes": actual_minutes,
        "start_at": start_at, "end_at": end_at, "local_day": local_day,
        "occurred_at": occurred_at, "meta": meta,
    }


def _plan_event_dict(row) -> dict:
    d = dict(row)
    for k, default in (("targets_json", []), ("meta_json", {})):
        try:
            d[k[:-5]] = json.loads(d.get(k) or "null") or default
        except (TypeError, ValueError):
            d[k[:-5]] = default
        d.pop(k, None)
    return d


def list_plan_events(day_from: str = "", day_to: str = "", target: str = "",
                     kind: str = "", limit: int = 5000) -> list[dict]:
    conn = connect()
    _ensure_plan_tables(conn)
    sql = "SELECT * FROM plan_events WHERE 1=1"
    args: list = []
    if day_from:
        sql += " AND local_day>=?"
        args.append(day_from)
    if day_to:
        sql += " AND local_day<=?"
        args.append(day_to)
    if kind:
        sql += " AND kind=?"
        args.append(kind)
    sql += " ORDER BY occurred_at, event_id LIMIT ?"
    args.append(max(1, int(limit)))
    rows = conn.execute(sql, tuple(args)).fetchall()
    conn.close()
    out = [_plan_event_dict(r) for r in rows]
    if target and target != "all":
        out = [e for e in out if target in (e.get("targets") or [])
               or e.get("target") == target]
    return out


def split_minutes_by_local_day(start_at: float, end_at: float,
                               actual_minutes: float = 0.0) -> dict[str, float]:
    """跨午夜事件按本地时间分摊到各自然日；起止缺失时回落到 actual_minutes。"""
    if not start_at:
        return {}
    end = end_at if end_at and end_at > start_at else start_at
    total_sec = end - start_at
    if total_sec <= 0:
        day = time.strftime("%Y-%m-%d", time.localtime(start_at))
        return {day: round(float(actual_minutes or 0.0), 2)}
    out: dict[str, float] = {}
    cur = start_at
    while cur < end:
        lt = time.localtime(cur)
        day_start = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
        day_end = day_start + 86400
        seg_end = min(end, day_end)
        seg_min = (seg_end - cur) / 60.0
        if actual_minutes and total_sec > 0:
            seg_min = float(actual_minutes) * ((seg_end - cur) / total_sec)
        day = time.strftime("%Y-%m-%d", time.localtime(cur))
        out[day] = round(out.get(day, 0.0) + seg_min, 2)
        cur = seg_end
    return out


def _plan_weekly_metrics(conn, week_start: float, now: float,
                         target: str = "all") -> dict:
    """周报分目标指标：首答/延迟复测/辅助/申论迁移/复测完成率/用时偏差。"""
    try:
        rows = conn.execute(
            "SELECT * FROM plan_events WHERE occurred_at>=? AND occurred_at<=?",
            (week_start, now)).fetchall()
    except sqlite3.OperationalError:
        rows = []
    events = [_plan_event_dict(r) for r in rows]
    if target and target != "all":
        events = [e for e in events if target in (e.get("targets") or [])
                  or e.get("target") == target]

    first = {"ok": 0, "wrong": 0, "unanswered": 0, "pending": 0,
             "judged": 0, "total": 0, "rate": None}
    delay = {"ok": 0, "wrong": 0, "judged": 0, "total": 0, "rate": None}
    aux = {"ok": 0, "wrong": 0, "judged": 0, "total": 0, "rate": None}
    essay = {"score": 0.0, "full": 0.0, "rate": None, "items": 0}
    deviation = {"actual_minutes": 0.0, "budget_minutes": 0.0, "diff": 0.0}
    unclassified = 0
    legacy_limited = 0
    daily: dict[str, float] = {}

    def _status_of(e):
        meta = e.get("meta") or {}
        st = str(meta.get("status") or "").lower()
        if st in ("pending", "待核"):
            return "pending"
        if st in ("blank", "unanswered", "skip", "skipped", "未答"):
            return "unanswered"
        c = e.get("correct")
        if c is None:
            return "unanswered"
        return "ok" if int(c) == 1 else "wrong"

    for e in events:
        if not e.get("target") and not (e.get("targets") or []):
            unclassified += 1
        if e.get("kind") == "first":
            first["total"] += 1
            st = _status_of(e)
            if st == "pending":
                first["pending"] += 1
            elif st == "unanswered":
                first["unanswered"] += 1
            elif st == "ok":
                first["ok"] += 1
            else:
                first["wrong"] += 1
            if (e.get("meta") or {}).get("legacy"):
                legacy_limited += 1
        elif e.get("kind") in ("delay_retest", "retest", "swap"):
            if int(e.get("independent") or 0) == 1 and not e.get("hint_used"):
                delay["total"] += 1
                st = _status_of(e)
                if st == "ok":
                    delay["ok"] += 1
                elif st == "wrong":
                    delay["wrong"] += 1
            else:
                aux["total"] += 1
                st = _status_of(e)
                if st == "ok":
                    aux["ok"] += 1
                elif st == "wrong":
                    aux["wrong"] += 1
        elif e.get("kind") in ("aux", "hint", "correction"):
            aux["total"] += 1
            st = _status_of(e)
            if st == "ok":
                aux["ok"] += 1
            elif st == "wrong":
                aux["wrong"] += 1
        elif e.get("kind") in ("essay_transfer", "essay_retest"):
            essay["items"] += 1
            essay["score"] += float(e.get("score") or 0)
            essay["full"] += float(e.get("full_score") or 0)
        if float(e.get("budget_minutes") or 0) > 0 or float(e.get("actual_minutes") or 0) > 0:
            deviation["actual_minutes"] += float(e.get("actual_minutes") or 0)
            deviation["budget_minutes"] += float(e.get("budget_minutes") or 0)
        for day, mins in split_minutes_by_local_day(
                float(e.get("start_at") or 0), float(e.get("end_at") or 0),
                float(e.get("actual_minutes") or 0)).items():
            daily[day] = round(daily.get(day, 0.0) + mins, 2)

    first["judged"] = first["ok"] + first["wrong"]
    first["rate"] = (round(first["ok"] / first["judged"], 4)
                     if first["judged"] else None)
    delay["judged"] = delay["ok"] + delay["wrong"]
    delay["rate"] = (round(delay["ok"] / delay["judged"], 4)
                     if delay["judged"] else None)
    aux["judged"] = aux["ok"] + aux["wrong"]
    aux["rate"] = (round(aux["ok"] / aux["judged"], 4) if aux["judged"] else None)
    essay["score"] = round(essay["score"], 2)
    essay["full"] = round(essay["full"], 2)
    essay["rate"] = (round(essay["score"] / essay["full"], 4)
                     if essay["full"] else None)
    deviation["actual_minutes"] = round(deviation["actual_minutes"], 1)
    deviation["budget_minutes"] = round(deviation["budget_minutes"], 1)
    deviation["diff"] = round(
        deviation["actual_minutes"] - deviation["budget_minutes"], 1)

    # 复测完成率：当期到期复测任务 / 已提交复测事件
    due_ids: list[str] = []
    try:
        trows = conn.execute(
            "SELECT task_id,day,targets_json,target_key FROM plan_tasks"
            " WHERE kind='retest' AND archived_at=0 AND day>=? AND day<=?",
            (time.strftime("%Y-%m-%d", time.localtime(week_start)),
             time.strftime("%Y-%m-%d", time.localtime(now)))).fetchall()
        for r in trows:
            try:
                tgs = json.loads(r["targets_json"] or "[]")
            except (TypeError, ValueError):
                tgs = []
            if target and target != "all" and target not in tgs \
                    and str(r["target_key"] or "") != target:
                continue
            due_ids.append(str(r["task_id"]))
    except sqlite3.OperationalError:
        due_ids = []
    submitted_ids = {str(e.get("task_id")) for e in events
                     if e.get("kind") in ("delay_retest", "retest")
                     and str(e.get("task_id") or "") in set(due_ids)}
    completion = {
        "due": len(due_ids),
        "submitted": len(submitted_ids),
        "rate": round(len(submitted_ids) / len(due_ids), 4) if due_ids else None,
    }
    return {
        "first_answer": first,
        "delayed_retest": delay,
        "auxiliary": aux,
        "essay_transfer": essay,
        "retest_completion": completion,
        "time_deviation": deviation,
        "unclassified": unclassified,
        "legacy_limited": legacy_limited,
        "daily_minutes": {k: daily[k] for k in sorted(daily)},
    }


# ---------------- 面试模块（功能 2.3） ----------------

# 播种串行锁：首次访问面试页时，前端会并行发出 /api/interview/questions 与
# /api/interview/stats，两个连接会同时走到"查空→灌数据"。若不加锁，二者会并发
# 执行 DDL + 批量 INSERT，实测出现过 `attempt to write a readonly database`
# 导致整个请求 500。锁 + 二次确认把这条路径变成幂等且不会失败。
_SEED_LOCK = threading.Lock()


def _ensure_interview_seed(conn: sqlite3.Connection) -> None:
    """建表（兜底）并在首次使用时灌入内置五类真题。

    快路径只读（表非空即返回，不取锁、不写库）；慢路径加锁后二次确认再写，
    且写入失败不向上抛——读取方拿到的数据是对的，不该因为播种失败而 500。
    """
    conn.execute(
        """CREATE TABLE IF NOT EXISTS interview_questions(
            id INTEGER PRIMARY KEY AUTOINCREMENT, category TEXT DEFAULT '',
            question TEXT DEFAULT '', reference TEXT DEFAULT '',
            source TEXT DEFAULT 'builtin', created_at REAL DEFAULT 0)""")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS interview_logs(
            id INTEGER PRIMARY KEY AUTOINCREMENT, qid INTEGER,
            category TEXT DEFAULT '', answer TEXT DEFAULT '',
            content_score REAL DEFAULT 0, logic_score REAL DEFAULT 0,
            express_score REAL DEFAULT 0, comment TEXT DEFAULT '',
            think_ms INTEGER DEFAULT 0, answer_ms INTEGER DEFAULT 0,
            created_at REAL DEFAULT 0)""")
    if conn.execute("SELECT COUNT(*) c FROM interview_questions").fetchone()["c"]:
        return
    with _SEED_LOCK:
        # 二次确认：等锁期间可能已被其他连接灌好
        if conn.execute("SELECT COUNT(*) c FROM interview_questions").fetchone()["c"]:
            return
        from . import interview as _iv
        try:
            conn.executemany(
                "INSERT INTO interview_questions(category,question,reference,source,created_at)"
                " VALUES(?,?,?,'builtin',?)",
                [(c, q, r, time.time()) for c, q, r in _iv.BUILTIN_QUESTIONS])
            conn.commit()
        except sqlite3.OperationalError:
            conn.rollback()   # 只读/锁定等异常：放弃播种，读取路径照常返回


def list_interview_questions(category: str = "") -> list[dict]:
    conn = connect()
    _ensure_interview_seed(conn)
    sql = "SELECT id,category,question FROM interview_questions"
    args: list = []
    if category:
        sql += " WHERE category=?"
        args.append(category)
    sql += " ORDER BY id"
    rows = conn.execute(sql, args).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_interview_question(qid: int) -> dict | None:
    conn = connect()
    _ensure_interview_seed(conn)
    row = conn.execute("SELECT * FROM interview_questions WHERE id=?",
                       (qid,)).fetchone()
    conn.close()
    return dict(row) if row else None


def interview_category_counts() -> list[dict]:
    conn = connect()
    _ensure_interview_seed(conn)
    rows = conn.execute(
        "SELECT category, COUNT(*) n FROM interview_questions"
        " GROUP BY category").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def save_interview_log(qid: int, category: str, answer: str, content_score: float,
                       logic_score: float, express_score: float, comment: str,
                       think_ms: int = 0, answer_ms: int = 0) -> int:
    conn = connect()
    _ensure_interview_seed(conn)
    cur = conn.execute(
        "INSERT INTO interview_logs(qid,category,answer,content_score,logic_score,"
        "express_score,comment,think_ms,answer_ms,created_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?)",
        (qid, category, answer[:8000], content_score, logic_score, express_score,
         comment, think_ms, answer_ms, time.time()))
    conn.commit()
    gid = cur.lastrowid
    conn.close()
    return gid


def list_interview_logs(limit: int = 30) -> list[dict]:
    conn = connect()
    _ensure_interview_seed(conn)
    rows = conn.execute(
        "SELECT id,category,answer,content_score,logic_score,express_score,"
        "comment,think_ms,answer_ms,created_at FROM interview_logs"
        " ORDER BY id DESC LIMIT ?", (max(1, min(200, limit)),)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_interview_log(lid: int) -> dict | None:
    conn = connect()
    row = conn.execute("SELECT * FROM interview_logs WHERE id=?", (lid,)).fetchone()
    conn.close()
    return dict(row) if row else None


def interview_stats() -> dict:
    """面试练习统计：次数 + 三维均值 + 各题型均值（弱的排前面）。"""
    conn = connect()
    _ensure_interview_seed(conn)
    row = conn.execute(
        "SELECT COUNT(*) n, AVG(content_score) c, AVG(logic_score) l,"
        " AVG(express_score) e FROM interview_logs").fetchone()
    by_cat = conn.execute(
        "SELECT category, COUNT(*) n,"
        " AVG((content_score+logic_score+express_score)/3.0) avg"
        " FROM interview_logs GROUP BY category ORDER BY avg").fetchall()
    conn.close()

    def _r(v):
        return round(v, 1) if v is not None else None
    return {
        "n": row["n"] or 0,
        "avg_content": _r(row["c"]),
        "avg_logic": _r(row["l"]),
        "avg_express": _r(row["e"]),
        "by_category": [{"category": r["category"], "n": r["n"], "avg": _r(r["avg"])}
                        for r in by_cat],
    }


def _ensure_interview_session_tables(conn: sqlite3.Connection) -> None:
    """EXAM-P2-001 v18：追问会话 / 轮次 / 年度配置版本（个人数据表）。"""
    conn.execute(
        """CREATE TABLE IF NOT EXISTS interview_sessions(
            sid TEXT PRIMARY KEY,
            scenario TEXT NOT NULL DEFAULT '',
            scenario_version INTEGER NOT NULL DEFAULT 1,
            target TEXT NOT NULL DEFAULT '',
            paper TEXT NOT NULL DEFAULT '',
            role TEXT NOT NULL DEFAULT '',
            category TEXT NOT NULL DEFAULT '',
            rounds_planned INTEGER NOT NULL DEFAULT 3,
            status TEXT NOT NULL DEFAULT 'active',
            started_at REAL DEFAULT 0,
            updated_at REAL DEFAULT 0,
            finished_at REAL DEFAULT 0,
            meta_json TEXT NOT NULL DEFAULT '{}')"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_iv_session_status"
        " ON interview_sessions(status, updated_at)"
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS interview_rounds(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sid TEXT NOT NULL,
            round_no INTEGER NOT NULL DEFAULT 0,
            kind TEXT NOT NULL DEFAULT 'answer',
            attempt INTEGER NOT NULL DEFAULT 1,
            question TEXT NOT NULL DEFAULT '',
            question_source TEXT NOT NULL DEFAULT 'fixed',
            branch_id TEXT NOT NULL DEFAULT '',
            trigger_reason TEXT NOT NULL DEFAULT '',
            focus_json TEXT NOT NULL DEFAULT '[]',
            disclosed_json TEXT NOT NULL DEFAULT '[]',
            answer TEXT NOT NULL DEFAULT '',
            submit_key TEXT NOT NULL DEFAULT '',
            content_score REAL,
            logic_score REAL,
            express_score REAL,
            total_score REAL,
            grade_status TEXT NOT NULL DEFAULT 'pending',
            comment TEXT NOT NULL DEFAULT '',
            retell_of INTEGER NOT NULL DEFAULT 0,
            change_json TEXT NOT NULL DEFAULT '{}',
            think_ms INTEGER NOT NULL DEFAULT 0,
            answer_ms INTEGER NOT NULL DEFAULT 0,
            created_at REAL DEFAULT 0,
            updated_at REAL DEFAULT 0,
            UNIQUE(sid, round_no, kind, attempt))"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_iv_round_sid"
        " ON interview_rounds(sid, round_no, attempt)"
    )
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(interview_rounds)")]
    if "think_ms" not in cols:
        conn.execute(
            "ALTER TABLE interview_rounds ADD COLUMN think_ms INTEGER DEFAULT 0")
    if "answer_ms" not in cols:
        conn.execute(
            "ALTER TABLE interview_rounds ADD COLUMN answer_ms INTEGER DEFAULT 0")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS exam_config_versions(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            note TEXT NOT NULL DEFAULT '',
            payload_json TEXT NOT NULL DEFAULT '{}',
            created_at REAL DEFAULT 0)"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS content_corrections(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            target_type TEXT NOT NULL DEFAULT '',
            target_id TEXT NOT NULL DEFAULT '',
            old_conclusion TEXT NOT NULL DEFAULT '',
            new_basis TEXT NOT NULL DEFAULT '',
            affected_json TEXT NOT NULL DEFAULT '[]',
            action_date TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            note TEXT NOT NULL DEFAULT '',
            created_at REAL DEFAULT 0,
            notified_at REAL DEFAULT 0)"""
    )


# ---------------- 面试追问会话（EXAM-P2-001） ----------------

def _iv_round_public(row: sqlite3.Row | dict) -> dict:
    it = dict(row)
    for key, default in (("focus_json", "[]"), ("disclosed_json", "[]"),
                         ("change_json", "{}")):
        raw = it.pop(key, default)
        try:
            it[key[:-5]] = json.loads(raw) if raw else json.loads(default)
        except (json.JSONDecodeError, TypeError, ValueError):
            it[key[:-5]] = json.loads(default)
    return it


def _iv_session_public(row: sqlite3.Row) -> dict:
    it = dict(row)
    try:
        it["meta"] = json.loads(it.pop("meta_json", "{}") or "{}")
    except (json.JSONDecodeError, TypeError, ValueError):
        it["meta"] = {}
    return it


def create_interview_session(sid: str, scenario: str, scenario_version: int,
                             target: str, paper: str, role: str, category: str,
                             rounds_planned: int, question: str,
                             facts: list) -> dict:
    """新建会话并落首问；同一 sid 重复创建返回已有会话（幂等）。"""
    conn = connect()
    _ensure_interview_seed(conn)          # 旧表兜底
    _ensure_interview_session_tables(conn)
    now = time.time()
    conn.execute(
        "INSERT OR IGNORE INTO interview_sessions(sid,scenario,scenario_version,"
        "target,paper,role,category,rounds_planned,status,started_at,updated_at,"
        "meta_json) VALUES(?,?,?,?,?,?,?,?,'active',?,?,?)",
        (sid, scenario, int(scenario_version or 1), target, paper, role, category,
         int(rounds_planned or 3), now, now, "{}"))
    conn.execute(
        "INSERT OR IGNORE INTO interview_rounds(sid,round_no,kind,attempt,question,"
        "question_source,branch_id,trigger_reason,disclosed_json,grade_status,"
        "created_at,updated_at) VALUES(?,0,'answer',1,?,'fixed','','',?,'pending',?,?)",
        (sid, question, json.dumps(list(facts or []), ensure_ascii=False), now, now))
    conn.commit()
    out = get_interview_session(sid, conn=conn)
    conn.close()
    return out


def get_interview_session(sid: str, conn: sqlite3.Connection | None = None) -> dict | None:
    own = conn is None
    if own:
        conn = connect()
        _ensure_interview_seed(conn)
        _ensure_interview_session_tables(conn)
    row = conn.execute("SELECT * FROM interview_sessions WHERE sid=?",
                       (sid,)).fetchone()
    if not row:
        if own:
            conn.close()
        return None
    rounds = conn.execute(
        "SELECT * FROM interview_rounds WHERE sid=? ORDER BY round_no, attempt, id",
        (sid,)).fetchall()
    out = _iv_session_public(row)
    out["rounds"] = [_iv_round_public(r) for r in rounds]
    if own:
        conn.close()
    return out


def list_interview_sessions(limit: int = 20) -> dict:
    conn = connect()
    _ensure_interview_seed(conn)
    _ensure_interview_session_tables(conn)
    rows = conn.execute(
        "SELECT * FROM interview_sessions ORDER BY updated_at DESC LIMIT ?",
        (max(1, min(100, limit)),)).fetchall()
    items = []
    for r in rows:
        it = _iv_session_public(r)
        agg = conn.execute(
            "SELECT COUNT(*) n, AVG(total_score) avg FROM interview_rounds"
            " WHERE sid=? AND kind='answer' AND grade_status='graded'",
            (r["sid"],)).fetchone()
        done = conn.execute(
            "SELECT COUNT(*) n FROM interview_rounds WHERE sid=? AND kind='answer'"
            " AND answer<>''", (r["sid"],)).fetchone()
        it["rounds_done"] = done["n"] if done else 0
        it["avg_score"] = round(agg["avg"], 1) if agg and agg["avg"] is not None else None
        items.append(it)
    conn.close()
    return {"items": items}


def save_interview_round(sid: str, round_no: int, question: str,
                         question_source: str = "fixed", branch_id: str = "",
                         trigger_reason: str = "", focus: list | None = None,
                         disclosed: list | None = None, answer: str = "",
                         submit_key: str = "", kind: str = "answer",
                         attempt: int = 1, retell_of: int = 0,
                         change: dict | None = None, think_ms: int = 0,
                         answer_ms: int = 0) -> dict:
    """写入一轮作答；同 (sid, round_no, kind, attempt) 或同 submit_key 只保留一次。"""
    conn = connect()
    _ensure_interview_seed(conn)
    _ensure_interview_session_tables(conn)
    now = time.time()
    if submit_key:
        old = conn.execute(
            "SELECT * FROM interview_rounds WHERE sid=? AND submit_key=?",
            (sid, submit_key)).fetchone()
        if old:
            conn.close()
            return {"ok": True, "created": False, "round": _iv_round_public(old)}
    existing = conn.execute(
        "SELECT * FROM interview_rounds WHERE sid=? AND round_no=? AND kind=?"
        " AND attempt=?", (sid, int(round_no), kind, int(attempt))).fetchone()
    if existing:
        # 追问问题可能已预写入（answer 为空）；此时只补回答，不重复建行
        if answer and not existing["answer"]:
            conn.execute(
                "UPDATE interview_rounds SET answer=?, submit_key=?, think_ms=?,"
                " answer_ms=?, updated_at=? WHERE id=?",
                (answer[:8000], submit_key, int(think_ms or 0),
                 int(answer_ms or 0), now, existing["id"]))
            conn.execute("UPDATE interview_sessions SET updated_at=? WHERE sid=?",
                         (now, sid))
            conn.commit()
            existing = conn.execute("SELECT * FROM interview_rounds WHERE id=?",
                                    (existing["id"],)).fetchone()
            conn.close()
            return {"ok": True, "created": True, "round": _iv_round_public(existing)}
        conn.close()
        return {"ok": True, "created": False, "round": _iv_round_public(existing)}
    conn.execute(
        "INSERT OR IGNORE INTO interview_rounds(sid,round_no,kind,attempt,question,"
        "question_source,branch_id,trigger_reason,focus_json,disclosed_json,answer,"
        "submit_key,grade_status,retell_of,change_json,think_ms,answer_ms,"
        "created_at,updated_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'pending',?,?,?,?,?,?)",
        (sid, int(round_no), kind, int(attempt), question[:1500],
         question_source, branch_id, trigger_reason,
         json.dumps(list(focus or []), ensure_ascii=False),
         json.dumps(list(disclosed or []), ensure_ascii=False),
         answer[:8000], submit_key, int(retell_of or 0),
         json.dumps(change or {}, ensure_ascii=False), int(think_ms or 0),
         int(answer_ms or 0), now, now))
    conn.execute("UPDATE interview_sessions SET updated_at=? WHERE sid=?",
                 (now, sid))
    conn.commit()
    row = conn.execute(
        "SELECT * FROM interview_rounds WHERE sid=? AND round_no=? AND kind=?"
        " AND attempt=?", (sid, int(round_no), kind, int(attempt))).fetchone()
    conn.close()
    return {"ok": True, "created": True, "round": _iv_round_public(row)}


def score_interview_round(sid: str, round_no: int, content: float, logic: float,
                          express: float, comment: str = "",
                          status: str = "graded", kind: str = "answer",
                          attempt: int = 1) -> dict | None:
    """记录一轮三维评分与加权分（重说按各自记录单独评分）。"""
    from .interview_session import round_total
    conn = connect()
    _ensure_interview_session_tables(conn)
    now = time.time()
    total = round_total(content, logic, express)
    conn.execute(
        "UPDATE interview_rounds SET content_score=?, logic_score=?, express_score=?,"
        " total_score=?, grade_status=?, comment=?, updated_at=?"
        " WHERE sid=? AND round_no=? AND kind=? AND attempt=?",
        (content, logic, express, total, status, comment[:4000], now,
         sid, int(round_no), kind, int(attempt)))
    conn.execute("UPDATE interview_sessions SET updated_at=? WHERE sid=?", (now, sid))
    conn.commit()
    row = conn.execute(
        "SELECT * FROM interview_rounds WHERE sid=? AND round_no=? AND kind=?"
        " AND attempt=?", (sid, int(round_no), kind, int(attempt))).fetchone()
    conn.close()
    return _iv_round_public(row) if row else None


def finish_interview_session(sid: str) -> dict | None:
    conn = connect()
    _ensure_interview_session_tables(conn)
    now = time.time()
    conn.execute(
        "UPDATE interview_sessions SET status='finished', finished_at=?, updated_at=?"
        " WHERE sid=?", (now, now, sid))
    conn.commit()
    out = get_interview_session(sid, conn=conn)
    conn.close()
    return out


def exam_config_version_save(payload: dict, note: str = "") -> dict:
    """保存一份年度/目标配置快照（恢复旧配置用）。"""
    conn = connect()
    _ensure_interview_session_tables(conn)
    cur = conn.execute(
        "INSERT INTO exam_config_versions(note,payload_json,created_at) VALUES(?,?,?)",
        (str(note or "")[:200], json.dumps(payload or {}, ensure_ascii=False),
         time.time()))
    conn.commit()
    vid = cur.lastrowid
    row = conn.execute("SELECT * FROM exam_config_versions WHERE id=?",
                       (vid,)).fetchone()
    conn.close()
    it = dict(row)
    it["payload"] = json.loads(it.pop("payload_json") or "{}")
    return it


def list_exam_config_versions(limit: int = 20) -> list[dict]:
    conn = connect()
    _ensure_interview_session_tables(conn)
    rows = conn.execute(
        "SELECT * FROM exam_config_versions ORDER BY id DESC LIMIT ?",
        (max(1, min(100, limit)),)).fetchall()
    conn.close()
    out = []
    for r in rows:
        it = dict(r)
        it["payload"] = json.loads(it.pop("payload_json") or "{}")
        out.append(it)
    return out


def get_exam_config_version(vid: int) -> dict | None:
    conn = connect()
    _ensure_interview_session_tables(conn)
    row = conn.execute("SELECT * FROM exam_config_versions WHERE id=?",
                       (vid,)).fetchone()
    conn.close()
    if not row:
        return None
    it = dict(row)
    it["payload"] = json.loads(it.pop("payload_json") or "{}")
    return it


# ---------------- 内容纠错记录（EXAM-P2-001 补全） ----------------

def _cc_public(row: sqlite3.Row | dict) -> dict:
    it = dict(row)
    try:
        it["affected"] = json.loads(it.pop("affected_json", "[]") or "[]")
    except (json.JSONDecodeError, TypeError, ValueError):
        it["affected"] = []
    return it


def add_content_correction(old_conclusion: str, new_basis: str,
                           affected: list | None = None, target_type: str = "",
                           target_id: str = "", action_date: str = "",
                           note: str = "") -> dict:
    """登记一条纠错：旧结论、新依据、影响题目/专题、处理日期；未提醒前计入待办。"""
    conn = connect()
    _ensure_interview_session_tables(conn)
    cur = conn.execute(
        "INSERT INTO content_corrections(target_type,target_id,old_conclusion,"
        "new_basis,affected_json,action_date,status,note,created_at,notified_at)"
        " VALUES(?,?,?,?,?,?,'pending',?,?,0)",
        (str(target_type or "")[:40], str(target_id or "")[:80],
         str(old_conclusion or "")[:1000], str(new_basis or "")[:1000],
         json.dumps(list(affected or []), ensure_ascii=False),
         str(action_date or "")[:20], str(note or "")[:500], time.time()))
    conn.commit()
    row = conn.execute("SELECT * FROM content_corrections WHERE id=?",
                       (cur.lastrowid,)).fetchone()
    conn.close()
    return _cc_public(row)


def list_content_corrections(limit: int = 50, pending_only: bool = False) -> dict:
    conn = connect()
    _ensure_interview_session_tables(conn)
    sql = "SELECT * FROM content_corrections"
    if pending_only:
        sql += " WHERE status='pending'"
    sql += " ORDER BY id DESC LIMIT ?"
    rows = conn.execute(sql, (max(1, min(200, limit)),)).fetchall()
    pending = conn.execute(
        "SELECT COUNT(*) n FROM content_corrections WHERE status='pending'"
    ).fetchone()
    conn.close()
    return {"items": [_cc_public(r) for r in rows],
            "pending": pending["n"] if pending else 0}


def ack_content_correction(cid: int) -> dict | None:
    conn = connect()
    _ensure_interview_session_tables(conn)
    now = time.time()
    conn.execute(
        "UPDATE content_corrections SET status='notified', notified_at=?"
        " WHERE id=?", (now, int(cid)))
    conn.commit()
    row = conn.execute("SELECT * FROM content_corrections WHERE id=?",
                       (int(cid),)).fetchone()
    conn.close()
    return _cc_public(row) if row else None


# ---------------- 真题套卷 ----------------

def _exam_key(exam: str) -> str:
    """抹掉「（网友回忆版）」这类后缀，用来识别同一份真题的两个卷名。

    老库里同一套卷有两个卷名：一个是截断/无后缀的旧名（`…（地市级`、`…《行测》题`），
    只收了一部分题；另一个是导入库里的完整卷名（`…（网友回忆版）`）。两者不是两套
    卷，只是同一份真题的残片，列表里只留完整的那一套，否则选到旧名必然「题目不全」。
    """
    return exam.replace("网友回忆版", "").rstrip("（）() ")


def _exam_list_base() -> list[dict]:
    """可用真题套卷的基础元数据（静态题库查询，按题库签名缓存）。

    卷目分组/题量/分类都只依赖题库，不依赖个人数据；原先每次请求
    `/api/exams` 都要对 6 万道真题回表 `GROUP BY exam`（实测 133ms），
    缓存后只做内存筛选与分页。
    """
    def compute() -> list[dict]:
        conn = connect()
        rows = conn.execute(
            """SELECT exam, COUNT(*) c FROM documents
               WHERE kind='真题' AND exam!='' AND module NOT IN ('申论','综合分析')
               GROUP BY exam HAVING c>=15""").fetchall()
        conn.close()

        # 同一份真题的残片旧卷名不列出来（题量不到完整卷一半的才算残片；
        # 联考各省卷、AB 卷这类真正不同的卷，卷名不同、key 也就不同）
        groups: dict[str, list] = {}
        for r in rows:
            groups.setdefault(_exam_key(r["exam"]), []).append(r)
        kept = []
        for group in groups.values():
            group.sort(key=lambda r: -r["c"])
            full = group[0]["c"]
            kept.append(group[0])
            kept.extend(r for r in group[1:] if r["c"] * 2 > full)

        items = []
        for r in kept:
            meta = exam_targets.classify_exam(r["exam"], count=r["c"])
            item = dict(meta)
            item["c"] = r["c"]
            items.append(item)
        return items

    return _static_cached(("exam_list_base",), compute)


def list_exams_filtered(limit: int = 600, target: str = "", year: str = "",
                        paper: str = "", subject: str = "", status: str = "",
                        q: str = "", offset: int = 0) -> dict:
    """可用真题套卷（带目标/年度/卷别筛选，截断前过滤）。

    - 同 exam 名 ≥15 题才算一套，先按 `_exam_key` 归并残片旧卷名；
    - 目标/年度/卷别/科目/状态/关键词筛选全部在 limit 截断**之前**完成；
    - 返回 `{items, total}`，total 为筛选后、截断前的总数。
    """
    items = [it for it in _exam_list_base()
             if exam_targets.matches_filters(
                 it, target=target, year=year, paper=paper,
                 subject=subject, status=status, q=q)]
    items.sort(key=lambda x: x["exam"], reverse=True)
    total = len(items)
    off = max(0, int(offset or 0))
    lim = max(0, int(limit or 0))
    page = items[off:off + lim] if lim else items[off:]
    return {"items": page, "total": total}


def list_exams(limit: int = 600) -> list[dict]:
    """可用真题套卷（兼容旧调用：返回列表）。"""
    return list_exams_filtered(limit=limit)["items"]


def _exam_rows_brief(exam: str) -> list[dict]:
    """某套卷的静态题目行（id/qid/material_fp/有效模块/考点），按题库签名缓存。

    documents 没有 exam 索引，`WHERE kind='真题' AND exam=?` 要扫 6 万道真题
    回表过滤（实测单次 200~450ms）。卷内题目只依赖题库，缓存后同一套卷的
    元数据、留卷预览、开卷快照都只查一次。
    """
    def compute() -> list[dict]:
        conn = connect()
        try:
            rows = conn.execute(
                f"SELECT id, qid, material_fp, {_eff_module_sql()} module, kaodian "
                "FROM documents WHERE kind='真题' AND exam=? ORDER BY id",
                (exam,)).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()
    return _static_cached(("exam_rows_brief", exam), compute)


def exam_paper_meta(exam: str) -> dict:
    """单套卷的元数据（年度/目标/卷别/状态/题量），供 /api/exam-paper 展示来源。"""
    count = len(_exam_rows_brief(exam))
    meta = exam_targets.classify_exam(exam, count=count)
    meta["c"] = count
    return meta


def exam_type_counts() -> dict:
    """可用套卷按考试类型拆分，供答疑回答「国考几套」这类问题。

    只按卷名做关键词归类，不新增字段也不改套卷本身；「选调、法检、上海
    行政执法类」这类非国考非省考的卷归入「选调及其他」，不硬塞进省考。
    """
    items = list_exams()
    by_type = {"国考": 0, "省考·联考": 0, "事业单位": 0,
               "选调及其他": 0, "AI模拟": 0}
    papers: dict[str, int] = {}
    for it in items:
        n = it["exam"]
        if n.startswith("AI模拟"):
            by_type["AI模拟"] += 1
        elif "国家公务员" in n or "国考" in n:
            by_type["国考"] += 1
            for p in ("副省级", "地市级", "行政执法"):
                if p in n:
                    papers[p] = papers.get(p, 0) + 1
        elif "事业单位" in n or "事业编" in n:
            by_type["事业单位"] += 1
        elif "联考" in n or "公务员" in n or "省考" in n:
            by_type["省考·联考"] += 1
        else:
            by_type["选调及其他"] += 1
    return {"total": len(items), "by_type": by_type, "guokao_papers": papers}


MODULE_ORDER = ["常识判断", "言语理解", "数量关系", "判断推理", "资料分析", "综合分析"]
# 展示/组卷排序用完整顺序：政治理论单列后排在常识判断之前（与真题卷题序一致）。
# MODULE_ORDER 保持原五模块，供既有速查/雷达按原口径引用。
MODULE_ORDER_FULL = ["政治理论"] + MODULE_ORDER

# 源库把一份真题卷按科目拆成多个文件，同一模块可能来自两个文件：
# 常识判断 = `01-政治理论` + `02-常识判断`，两个文件各自从「第 1 题」开始编号。
# 所以模块内排序要「先按来源文件、再按该文件的题号」；政治理论在真题卷里排在
# 常识判断之前（2025 年后国考新增的政治理论 20 题就是整卷第 1—20 题）。
# 没有来源科目的（人工整理的老笔记）按 0，与单文件模块的导入题同位次，靠题号归位。
SRC_RANK = {"01-政治理论": 0, "02-常识判断": 1}


def exam_paper_ids(exam: str) -> list[int]:
    """整卷题目 id，按真题卷的科目顺序 + 各科原题号排（没题号的退回入库顺序）。

    源库按科目分文件，题号是每科从 1 开始的，所以排序必须「先科目、再来源
    文件、最后题号」；早年只按 id 排，靠入库顺序碰巧对得上，一旦补录题就会插
    错位置。笔记带 `题号` / `来源科目` 字段后，同一科内严格按原卷顺序，缺题号
    的老题仍退回 id 顺序。政治理论按有效模块排在常识判断之前。

    整卷题序只依赖题库，按题库签名缓存（首次要读全卷 data 排序，之后 <1ms）。
    """
    def compute() -> list[int]:
        conn = connect()
        try:
            rows = conn.execute(
                f"SELECT id, {_eff_module_sql()} module, data FROM documents "
                "WHERE kind='真题' AND exam=?",
                (exam,)).fetchall()
        finally:
            conn.close()

        def sort_key(r) -> tuple:
            mod = r["module"]
            mi = (MODULE_ORDER_FULL.index(mod)
                  if mod in MODULE_ORDER_FULL else len(MODULE_ORDER_FULL))
            try:
                d = json.loads(r["data"] or "{}")
            except json.JSONDecodeError:
                d = {}
            try:
                no = int(d.get("no") or 0)
            except (TypeError, ValueError):
                no = 0
            sr = SRC_RANK.get(d.get("src") or "", 0)
            return (mi, sr, no if no > 0 else 10 ** 6, r["id"])

        return [r["id"] for r in sorted(rows, key=sort_key)]

    return _static_cached(("exam_paper_ids", exam), compute)


# ---------------- 学习时长统计 ----------------

def study_time_stats() -> dict:
    """按天统计学习分钟数：做题(ms) + 词填(ms) + 速算(题数×均耗时)。"""
    conn = connect()
    lt = time.localtime()
    day_start = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
    per_day: dict[str, int] = {}

    def add(ts, ms):
        key = time.strftime("%Y-%m-%d", time.localtime(ts))
        per_day[key] = per_day.get(key, 0) + int(ms or 0)

    for r in conn.execute("SELECT created_at, ms FROM answers"):
        add(r["created_at"], r["ms"])
    for r in conn.execute("SELECT created_at, ms FROM wordfill_answers"):
        add(r["created_at"], r["ms"])
    for r in conn.execute("SELECT created_at, total, avg_ms FROM speed_rounds"):
        add(r["created_at"], (r["total"] or 0) * (r["avg_ms"] or 0))
    total_ms = conn.execute("SELECT COALESCE(SUM(ms),0) s FROM answers").fetchone()["s"]
    total_ms += conn.execute("SELECT COALESCE(SUM(ms),0) s FROM wordfill_answers").fetchone()["s"]
    for r in conn.execute("SELECT total, avg_ms FROM speed_rounds"):
        total_ms += (r["total"] or 0) * (r["avg_ms"] or 0)
    conn.close()

    daily = []
    for i in range(13, -1, -1):
        ds = day_start - i * 86400
        key = time.strftime("%Y-%m-%d", time.localtime(ds))
        daily.append({
            "date": time.strftime("%m-%d", time.localtime(ds)),
            "minutes": round(per_day.get(key, 0) / 60000, 1),
        })
    today = daily[-1]["minutes"]
    return {
        "today_minutes": today,
        "total_minutes": round(total_ms / 60000),
        "daily": daily,
        "avg_daily": round(sum(d["minutes"] for d in daily) / 14, 1),
    }


# ---------------- 辨析卡学习进度 ----------------

def cards_progress() -> dict:
    """已学 = 有自评记录的卡；待复习 = 计划到期。"""
    conn = connect()
    total = conn.execute("SELECT COUNT(*) c FROM cards").fetchone()["c"]
    learned = conn.execute("SELECT COUNT(DISTINCT card_id) c FROM card_reviews").fetchone()["c"]
    due = conn.execute("SELECT COUNT(*) c FROM card_plan WHERE due_at<=?", (time.time(),)).fetchone()["c"]
    mastered = conn.execute(
        """SELECT COUNT(*) c FROM card_plan WHERE stage>=4""").fetchone()["c"]
    conn.close()
    return {"total": total, "learned": learned, "due": due, "mastered": mastered}


# ---------------- 题单分享与好友 PK（功能 3.3） ----------------
# 分享码本身自包含题目 id 列表（见 app/share.py），以下表仅用于本地留存与 PK 记录。

def save_shared_set(code: str, title: str, ids: list[int],
                    author: str = "", note: str = "") -> None:
    """写入题单分享码。

    `ids_json`（整数 id）**原样保留**，另存一份 `ids_qid_json`：分享码可能已经
    被别的设备用过，直接改语义会让旧码失效；读的时候 qid 优先、整数 id 兜底。
    """
    clean = _as_int_list(ids)
    conn = connect()
    try:
        qids = _qids_for_ids(conn, clean)
        conn.execute(
            """INSERT INTO shared_sets(code,title,ids_json,ids_qid_json,author,note,created_at)
               VALUES(?,?,?,?,?,?,?)
               ON CONFLICT(code) DO UPDATE SET
                 title=excluded.title, ids_json=excluded.ids_json,
                 ids_qid_json=excluded.ids_qid_json,
                 author=excluded.author, note=excluded.note""",
            (code, title, json.dumps(clean), json.dumps(qids), author, note,
             time.time()))
        conn.commit()
    finally:
        conn.close()


def list_shared_sets(limit: int = 50) -> list[dict]:
    conn = connect()
    rows = conn.execute(
        "SELECT * FROM shared_sets ORDER BY created_at DESC LIMIT ?",
        (int(limit),)).fetchall()
    conn.close()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["ids"] = json.loads(d.pop("ids_json") or "[]")
        except (json.JSONDecodeError, TypeError):
            d["ids"] = []
            d.pop("ids_json", None)
        out.append(d)
    return out


def get_shared_set(code: str) -> dict | None:
    """按分享码取题单。`ids` 优先用稳定题号解析，旧码按整数 id 兜底。

    `ids_json` 里的整数 id 换题库后可能指向别的题，而 qid 不会。部分失联时
    保留原 ids 并置 `invalid`，由界面提示「部分题目已不在题库中」。
    """
    conn = connect()
    try:
        r = conn.execute("SELECT * FROM shared_sets WHERE code=?", (code,)).fetchone()
        if not r:
            return None
        d = dict(r)
        try:
            raw = json.loads(d.pop("ids_json", "") or "[]")
        except (json.JSONDecodeError, TypeError):
            raw = []
        d["ids"] = _as_int_list(raw)
        ids, qids, invalid = _resolve_draft_ids(
            conn, d["ids"], d.pop("ids_qid_json", ""))
    finally:
        conn.close()
    d["ids"], d["qids"], d["invalid"] = ids, qids, invalid
    return d


def bump_shared_set_play(code: str) -> None:
    conn = connect()
    conn.execute("UPDATE shared_sets SET plays=plays+1 WHERE code=?", (code,))
    conn.commit()
    conn.close()


def save_pk_record(code: str, who: str, total: int, ok: int, ms: int) -> int:
    conn = connect()
    cur = conn.execute(
        """INSERT INTO pk_records(code,who,total,ok,ms,created_at)
           VALUES(?,?,?,?,?,?)""",
        (code, who, int(total), int(ok), int(ms), time.time()))
    rid = cur.lastrowid
    conn.commit()
    conn.close()
    return int(rid or 0)


def list_pk_records(code: str, limit: int = 50) -> list[dict]:
    """按正确率降序、用时升序返回该题单的 PK 榜。"""
    conn = connect()
    rows = conn.execute(
        """SELECT * FROM pk_records WHERE code=?
           ORDER BY (CAST(ok AS REAL)/MAX(total,1)) DESC, ms ASC
           LIMIT ?""",
        (code, int(limit))).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def pk_best(code: str) -> dict | None:
    rows = list_pk_records(code, limit=1)
    return rows[0] if rows else None


# ---------------- 练习草稿（N1 断点续做） ----------------

# 只允许这两个 scope：'normal' 普通练习 / 'exam' 考场模式。
# 用白名单而不是透传：前端传错时不会在表里堆出一串用不到的 scope 行。
DRAFT_SCOPES = ("normal", "exam")

# 草稿体积上限（防脏数据把表撑爆）
_DRAFT_MAX_IDS = 1000
_DRAFT_MAX_TITLE = 200


def normalize_draft_scope(scope) -> str:
    """把 scope 归一到白名单内的值；未知/空值一律当 'normal'。

    必须与前端 `draftScope()` 同口径：普通练习='normal'，考场='exam'。
    """
    s = str(scope or "").strip().lower()
    return s if s in DRAFT_SCOPES else DRAFT_SCOPES[0]


def _as_int_list(v) -> list[int]:
    """把 JSON 里的 id 列表安全转成 int 列表（脏元素直接丢弃，不抛异常）。"""
    out: list[int] = []
    if isinstance(v, list):
        for x in v[:_DRAFT_MAX_IDS]:
            try:
                out.append(int(x))
            except (TypeError, ValueError):
                continue
    return out


def _qids_for_ids(conn: sqlite3.Connection, ids: list[int]) -> list[str]:
    """`[doc_id] → 对齐的 [qid]`；查不到的题留空串，**保持下标对齐**。

    下标对齐是硬要求：草稿的 `state["answers"]` 是按位置存的，一旦中间某题
    解析失败就整段前移，会出现「第 3 题显示第 4 题的作答」。
    """
    if not ids:
        return []
    ph = ",".join("?" * len(ids))
    found = {int(r["id"]): (r["qid"] or "") for r in conn.execute(
        f"SELECT id,qid FROM documents WHERE id IN ({ph})", tuple(ids))}
    return [found.get(int(i), "") for i in ids]


def _ids_for_qids(conn: sqlite3.Connection,
                  qids: list[str]) -> tuple[list[int], list[str]]:
    """`[qid] → (对齐的 [doc_id], 查不到的 [qid])`；查不到的位置填 0。

    分批是因为 SQLite 的变量上限（老版本 999）：草稿最多 1000 题，
    一次性拼进去会超限。
    """
    if not qids:
        return [], []
    want = [str(q) for q in qids]
    found: dict[str, int] = {}
    for i in range(0, len(want), 400):
        chunk = want[i:i + 400]
        ph = ",".join("?" * len(chunk))
        for r in conn.execute(
                f"SELECT qid,id FROM documents WHERE qid IN ({ph})", tuple(chunk)):
            found[str(r["qid"])] = int(r["id"])
    missing = [q for q in want if q not in found]
    return [found.get(q, 0) for q in want], missing


def draft_progress(ids, state) -> dict:
    """纯函数：由草稿的 ids + state 算出「总题数 / 已答 / 还剩」。

    已答只认 `sel` 非空（跳过、未答都不算）——与首页文案
    「已答 8/15 · 还剩 7 题」的语义一致。任何脏数据按 0 计，绝不抛异常。
    """
    total = len(ids) if isinstance(ids, list) else 0
    answered = 0
    answers = state.get("answers") if isinstance(state, dict) else None
    if isinstance(answers, list):
        for a in answers:
            if isinstance(a, dict) and str(a.get("sel") or "").strip():
                answered += 1
    answered = min(answered, total)
    return {"total": total, "answered": answered, "left": max(0, total - answered)}


def save_paper_draft(scope: str, title: str, ids: list, state: dict) -> None:
    """写入/覆盖指定 scope 的草稿（每个 scope 只留最近一份）。

    覆盖靠 `scope` 上的 UNIQUE + INSERT OR REPLACE 实现，不需要先删再插。

    同时写 `ids_qid_json`（v14 影子列）：`ids_json` 里的整数 id 换题库源目录 /
    重建题库后就指向别的题，而 qid 不会。读的时候 qid 优先、旧 ids_json 兜底。
    """
    sc = normalize_draft_scope(scope)
    clean_ids = _as_int_list(ids)
    clean_state = state if isinstance(state, dict) else {}
    try:
        state_json = json.dumps(clean_state, ensure_ascii=False)
    except (TypeError, ValueError):
        state_json = "{}"
    conn = connect()
    try:
        qids = _qids_for_ids(conn, clean_ids)
        conn.execute(
            "INSERT OR REPLACE INTO paper_drafts"
            "(scope,title,ids_json,ids_qid_json,state_json,updated_at)"
            " VALUES(?,?,?,?,?,?)",
            (sc, str(title or "")[:_DRAFT_MAX_TITLE],
             json.dumps(clean_ids), json.dumps(qids), state_json, time.time()),
        )
        conn.commit()
    finally:
        conn.close()


def _resolve_draft_ids(conn: sqlite3.Connection, ids: list[int],
                       qid_json) -> tuple[list[int], list[str], bool]:
    """草稿题号解析：qid 优先，旧 `ids_json` 兜底。返回 `(ids, qids, invalid)`。

    部分失联时的处理是**关键决策**：
      - 不删条目（草稿的 `state["answers"]` 按位置存，删中间一题会让后面的
        作答整体错位，比指向错题更难排查）
      - 也不用原 ids 顶替（题号重排后原 ids 指向的是**别的题**，等于静默串题）
      - 而是把失联位填 0 并置 `invalid`：长度与位置都不变，前端遇到 0 就显示
        「该题已从题库移除」，用户能看懂发生了什么
    """
    try:
        qids = json.loads(qid_json or "[]")
    except (json.JSONDecodeError, TypeError, ValueError):
        qids = []
    if not isinstance(qids, list) or not qids or len(qids) != len(ids):
        return ids, [], False
    qids = [str(q or "") for q in qids]
    if not all(qids):
        return ids, qids, False        # 存的时候就有题查不到 → 无从比对，按旧 id 走
    mapped, missing = _ids_for_qids(conn, qids)
    return mapped, qids, bool(missing)


def load_paper_draft(scope: str = "") -> dict | None:
    """读取指定 scope 的完整草稿；不存在或 JSON 脏则返回 None。

    脏草稿（ids_json/state_json 解析失败、类型不对）会被**顺手删掉**，
    否则首页每次读到同一份坏数据、永远提示「继续上次」却打不开。

    返回里额外带 `qids`（稳定题号）与 `invalid`（题号失联标记）：
    调用方可以据此提示「部分题目已从题库移除」，而不是让用户点进去看到错题。
    """
    sc = normalize_draft_scope(scope)
    bad = False
    conn = connect()
    try:
        r = conn.execute(
            "SELECT scope,title,ids_json,ids_qid_json,state_json,updated_at "
            "FROM paper_drafts WHERE scope=?", (sc,)).fetchone()
        if not r:
            return None
        try:
            raw_ids = json.loads(r["ids_json"] or "[]")
            state = json.loads(r["state_json"] or "{}")
        except (json.JSONDecodeError, TypeError, ValueError):
            bad = True
        if not bad and (not isinstance(raw_ids, list) or not isinstance(state, dict)):
            bad = True
        if not bad:
            ids, qids, invalid = _resolve_draft_ids(
                conn, _as_int_list(raw_ids), r["ids_qid_json"])
            out = {"scope": r["scope"], "title": r["title"] or "",
                   "ids": ids, "qids": qids, "invalid": invalid, "state": state,
                   "updated": r["updated_at"] or 0}
    finally:
        conn.close()
    if bad:
        clear_paper_draft(sc)
        return None
    return out


def clear_paper_draft(scope: str) -> None:
    """删除指定 scope 的草稿；scope 为空串则清空全部（G7 数据清空会用到）。"""
    sc = str(scope or "").strip().lower()
    conn = connect()
    try:
        if sc:
            conn.execute("DELETE FROM paper_drafts WHERE scope=?", (sc,))
        else:
            conn.execute("DELETE FROM paper_drafts")
        conn.commit()
    finally:
        conn.close()


def list_unfinished_drafts() -> list[dict]:
    """首页/刷题页「继续上次」提示用：返回全部草稿的精简信息。

    只返回**有题目**的草稿（total>0，空卷没什么可续的）；按最近更新倒序。
    """
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT scope,title,ids_json,state_json,updated_at FROM paper_drafts "
            "ORDER BY updated_at DESC").fetchall()
    finally:
        conn.close()
    out: list[dict] = []
    for r in rows:
        try:
            ids = json.loads(r["ids_json"] or "[]")
            state = json.loads(r["state_json"] or "{}")
        except (json.JSONDecodeError, TypeError, ValueError):
            continue
        prog = draft_progress(ids, state)
        if prog["total"] <= 0:
            continue
        try:
            cur = int(state.get("cur") or 0)
        except (AttributeError, TypeError, ValueError):
            cur = 0
        cur = max(0, min(prog["total"] - 1, cur))
        out.append({"scope": r["scope"], "title": r["title"] or "",
                    "left": prog["left"], "total": prog["total"],
                    "answered": prog["answered"], "cur": cur,
                    "updated": r["updated_at"] or 0})
    return out


# ---------------------------------------------------------------------------
# G3 题目自由笔记
# 每题最多一条文本笔记：doc_id 上 UNIQUE，内容为空即删行。存于个人库。
# ---------------------------------------------------------------------------

_NOTE_MAX = 4000  # 单条笔记字符上限（防误粘贴超长文本撑爆库）


def _note_doc_id(doc_id) -> int:
    """把 doc_id 稳健转成 int；空/脏/非正数一律返回 0（调用方据此走"全部"分支）。"""
    try:
        return int(doc_id)
    except (TypeError, ValueError):
        return 0


def normalize_note_text(text) -> str:
    """归一笔记文本：None/非字符串 -> ""；去掉首尾空白；截断到 _NOTE_MAX。

    注意这里**不**做 markdown/HTML 处理，原样存原样取；前端渲染时才转义。
    """
    if text is None:
        return ""
    if not isinstance(text, str):
        try:
            text = str(text)
        except Exception:  # pragma: no cover - str() 几乎不会抛
            return ""
    # 统一换行，避免 \r\n 与 \n 混存导致前端比对失败
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    return text[:_NOTE_MAX]


def set_note(doc_id, content) -> dict:
    """写入/覆盖某题笔记。content 归一后为空 -> 删除该题笔记（等同清除）。

    返回 `{"doc_id", "content", "updated"}`，方便前端就地更新。
    """
    did = _note_doc_id(doc_id)
    if did <= 0:
        return {"doc_id": 0, "content": "", "updated": 0}
    text = normalize_note_text(content)
    conn = connect()
    try:
        if not text:
            conn.execute("DELETE FROM doc_notes WHERE doc_id=?", (did,))
            conn.commit()
            return {"doc_id": did, "content": "", "updated": 0}
        now = time.time()
        conn.execute(
            f"INSERT INTO doc_notes(doc_id,qid,content,updated_at) "
            f"VALUES(?,{_QID_OF_DOC},?,?) "
            "ON CONFLICT(doc_id) DO UPDATE SET qid=excluded.qid, "
            "content=excluded.content, updated_at=excluded.updated_at",
            (did, did, text, now),
        )
        conn.commit()
    finally:
        conn.close()
    return {"doc_id": did, "content": text, "updated": now}


def get_note(doc_id) -> dict:
    """读取某题笔记。无笔记返回 `{"doc_id", "content": "", "updated": 0}`。"""
    did = _note_doc_id(doc_id)
    if did <= 0:
        return {"doc_id": 0, "content": "", "updated": 0}
    conn = connect()
    try:
        r = conn.execute(
            "SELECT doc_id,content,updated_at FROM doc_notes WHERE doc_id=?",
            (did,)).fetchone()
    finally:
        conn.close()
    if not r:
        return {"doc_id": did, "content": "", "updated": 0}
    return {"doc_id": r["doc_id"], "content": r["content"] or "",
            "updated": r["updated_at"] or 0}


def clear_note(doc_id) -> None:
    """删除某题笔记；doc_id 为空/<=0 则清空全部（G7 数据清空会用到）。"""
    did = _note_doc_id(doc_id)
    conn = connect()
    try:
        if did > 0:
            conn.execute("DELETE FROM doc_notes WHERE doc_id=?", (did,))
        else:
            conn.execute("DELETE FROM doc_notes")
        conn.commit()
    finally:
        conn.close()


def note_counts() -> dict:
    """返回 `{"<doc_id>": updated_at}`，供列表页一次性标记「有笔记」。

    一次查全表（笔记量远小于题量），避免列表逐题发请求。
    """
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT doc_id,updated_at FROM doc_notes").fetchall()
    finally:
        conn.close()
    out: dict[str, float] = {}
    for r in rows:
        try:
            out[str(int(r["doc_id"]))] = r["updated_at"] or 0
        except (TypeError, ValueError):
            continue
    return out


def list_notes(limit: int = 500) -> list[dict]:
    """集中浏览用：全部笔记按最近更新倒序，LEFT JOIN 题目取标题/模块。

    已删除的题（documents 里查不到）也保留，title 回落为「题目已删除」，
    前端可提示用户清理，而不是凭空消失。
    """
    try:
        lim = max(1, min(2000, int(limit)))
    except (TypeError, ValueError):
        lim = 500
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT n.doc_id AS doc_id, n.qid AS qid, n.content AS content, "
            "       n.updated_at AS updated_at, "
            "       d.title AS title, d.module AS module, "
            "       d.kaodian AS kaodian, d.kind AS kind "
            "FROM doc_notes n LEFT JOIN documents d ON d.id=n.doc_id "
            "ORDER BY n.updated_at DESC LIMIT ?", (lim,)).fetchall()
    finally:
        conn.close()
    out: list[dict] = []
    for r in rows:
        out.append({
            "doc_id": int(r["doc_id"]),
            "qid": r["qid"] or "",
            "content": r["content"] or "",
            "updated": r["updated_at"] or 0,
            "title": r["title"] or "题目已删除",
            "module": r["module"] or "",
            "kaodian": r["kaodian"] or "",
            "kind": r["kind"] or "",
            "exists": bool(r["title"]),
        })
    return out


def note_doc_ids() -> set:
    """有笔记的 doc_id 集合（前端标记用，与 note_counts 二选一）。"""
    return {int(k) for k in note_counts().keys()}


# ---------------- G7 数据清空与重置 ----------------

# 严禁清理的表：题库（共享 documents/shizheng）、账号私有导入题（my_documents）、
# 卡库内容（cards）、AI 生成的题库内容（wordfill_questions/interview_questions）、
# schema 版本号（_meta）。这几张一旦被清，用户的题目与卡片就永久丢了。
# 清空接口只认下面的白名单，非白名单表名根本不会出现在 SQL 里；
# 这里再兜一层，防止有人误把上述表加进 RESET_SCOPES。
RESET_FORBIDDEN = frozenset({
    "documents", "docs_fts", "shizheng", "my_documents", "cards",
    "wordfill_questions", "interview_questions", "_meta",
})

# 分级清理范围 -> 允许删除的个人数据表（顺序即删除顺序，先删子表再删主表）。
# 表名全部来自本常量（非用户输入），故下方 f-string 拼 SQL 是安全的。
RESET_SCOPES: dict[str, tuple[str, ...]] = {
    # 1) 作答记录与由此派生的统计/成绩（不动错题标记与笔记）
    "answers": (
        "answers", "focus_log", "speed_best", "speed_rounds", "speed_items",
        "formula_rounds", "formula_items", "wordfill_answers", "shizheng_quiz",
        "card_reviews", "interview_logs", "shared_sets", "pk_records",
        "paper_drafts",
    ),
    # 2) 错题/标记/笔记/计划（不动作答记录）
    "marks": (
        "marks", "wrong_reasons", "wrong_dismissed", "review_plan", "card_plan",
        "doc_notes", "doubts", "explain_cache", "study_plan", "shizheng_seen",
        "doc_overrides",
    ),
    # 3) 掌握度（自适应推题的依据）
    "mastery": ("mastery",),
}

# 「恢复全部默认」= 上述三类之和（题库与导入题、卡库内容仍保留）
RESET_SCOPES["all"] = RESET_SCOPES["answers"] + RESET_SCOPES["marks"] + RESET_SCOPES["mastery"]

# 各表是否只存在于个人库：手机端共享库是只读 ATTACH，写不进去。
# 上面所有表都建在个人库（见 connect()/PERSONAL_SCHEMA/_migrate），
# 因此统一在个人库执行即可；这里保留常量用于文档与自检。
RESET_ALLOWED_SCOPES = tuple(RESET_SCOPES.keys())


def reset_data(scope: str) -> dict:
    """按白名单范围清空个人数据，返回各表删除行数。

    - `scope` 只接受 RESET_SCOPES 的键，非法值直接返回 ok=False（不执行任何 SQL）；
    - 只删当前连接里真实存在的表，缺失的表计 0（老库可能还没建某些表）；
    - 题库 / 导入题 / 卡库内容列在 RESET_FORBIDDEN，即使被写进范围也会跳过。
    """
    key = (scope or "").strip().lower()
    if key not in RESET_SCOPES:
        return {"ok": False, "scope": key, "error": f"未知清理范围：{scope!r}", "deleted": {}}

    conn = connect()
    try:
        existing = {
            r["name"] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")
        }
        deleted: dict[str, int] = {}
        skipped: list[str] = []
        for t in RESET_SCOPES[key]:
            if t in RESET_FORBIDDEN:
                skipped.append(t)          # 兜底：绝不动题库
                continue
            if t not in existing:
                continue                   # 老库没有这张表，跳过
            cur = conn.execute(f"DELETE FROM {t}")
            deleted[t] = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        conn.commit()
    finally:
        conn.close()
    return {
        "ok": True, "scope": key, "deleted": deleted,
        "total": sum(deleted.values()), "skipped": skipped,
    }


# ---------------------------------------------------------------- 速查回流（L-3）
def wrong_by_kaodian(limit: int = 500) -> list[tuple[str, str, int]]:
    """行测错题按 (module, kaodian) 聚合，供速查考点显示「错 N 次」。

    只读 answers 与 documents 两表，不改任何写入路径；题库未导入时返回空表。
    """
    try:
        conn = connect()
        rows = conn.execute(
            """SELECT d.module AS module, d.kaodian AS kaodian, COUNT(*) AS c
                 FROM answers a JOIN documents d ON d.id = a.doc_id
                WHERE a.correct = 0 AND d.kaodian != ''
                GROUP BY d.module, d.kaodian
                ORDER BY c DESC LIMIT ?""", (limit,)).fetchall()
        conn.close()
    except sqlite3.Error:
        return []
    return [(r["module"], r["kaodian"], r["c"]) for r in rows]


def essay_weak_by_point() -> list[tuple[str, str, int]]:
    """申论扣分点（essay_weak_points）的 miss_count 列表；表不存在时返回空。"""
    try:
        conn = connect()
        rows = conn.execute(
            "SELECT category, point_name, miss_count FROM essay_weak_points"
            " WHERE miss_count > 0 ORDER BY miss_count DESC").fetchall()
        conn.close()
    except sqlite3.Error:
        return []
    return [(r["category"], r["point_name"], r["miss_count"]) for r in rows]


# ================================================================
# EXAM-P0-002：个人留卷、跨卷避重、开卷快照与首答报告
# ================================================================

_GROUP_LABELS = {
    "first": "独立首答",
    "same_qid": "同题复做",
    "same_material": "仅同材料",
    "missing_id": "标识不全 / 历史记录有限",
}
_GROUP_ORDER = ["first", "same_qid", "same_material", "missing_id"]


def _jlist(text) -> list:
    try:
        v = json.loads(text or "[]")
        return v if isinstance(v, list) else []
    except (TypeError, ValueError, json.JSONDecodeError):
        return []


def _content_sig(conn) -> str:
    try:
        r = conn.execute(
            "SELECT COUNT(*) c, COALESCE(MAX(id),0) m FROM documents").fetchone()
        return f"{int(r['c'] or 0)}:{int(r['m'] or 0)}"
    except sqlite3.Error:
        return ""


def _paper_snapshot(conn, exam: str) -> tuple[list, list[str], list[str], list[int]]:
    rows = conn.execute(
        "SELECT id, qid, material_fp FROM documents WHERE kind='真题' AND exam=? "
        "ORDER BY id", (exam,)).fetchall()
    qids = sorted({str(r["qid"] or "").strip() for r in rows
                   if str(r["qid"] or "").strip()})
    fps = sorted({str(r["material_fp"] or "").strip() for r in rows
                  if str(r["material_fp"] or "").strip()})
    return rows, qids, fps, [int(r["id"]) for r in rows]


def _history_sets(conn) -> dict:
    qids = {str(r["qid"]) for r in conn.execute(
        "SELECT DISTINCT qid FROM answers WHERE qid IS NOT NULL AND qid<>''")}
    ids = {int(r["doc_id"]) for r in conn.execute(
        "SELECT DISTINCT doc_id FROM answers")}
    fps = {str(r["material_fp"]) for r in conn.execute(
        """SELECT DISTINCT d.material_fp FROM documents d
           WHERE d.material_fp IS NOT NULL AND d.material_fp<>''
             AND (d.id IN (SELECT doc_id FROM answers)
                  OR (d.qid IS NOT NULL AND d.qid<>''
                      AND d.qid IN (SELECT qid FROM answers
                                    WHERE qid IS NOT NULL AND qid<>'')))""")}
    return {"qids": qids, "ids": ids, "fps": fps}


def _classify_doc(row, hist: dict) -> str:
    qid = str(row["qid"] or "").strip()
    fp = str(row["material_fp"] or "").strip()
    did = int(row["id"])
    if qid and (qid in hist["qids"] or did in hist["ids"]):
        return "same_qid"
    if not qid:
        return "missing_id"
    if fp and fp in hist["fps"]:
        return "same_material"
    return "first"


def _reservation_resolve_exam(conn, row) -> tuple[str, str]:
    """返回 (当前可对应的卷名, 状态 ok/relinked/unlinked)。"""
    exam = str(row["exam"] or "")
    if _exam_rows_brief(exam):
        return exam, "ok"
    qids = [str(q) for q in _jlist(row["qids_json"]) if str(q or "").strip()]
    if not qids:
        return "", "unlinked"
    ph = ",".join("?" * len(qids))
    rows = conn.execute(
        f"""SELECT exam, COUNT(*) c FROM documents
            WHERE kind='真题' AND exam!='' AND qid IN ({ph})
            GROUP BY exam ORDER BY c DESC LIMIT 2""", tuple(qids)).fetchall()
    if not rows:
        return "", "unlinked"
    top = rows[0]
    if int(top["c"] or 0) < max(1, len(qids) // 2):
        return "", "unlinked"
    if len(rows) > 1 and int(rows[1]["c"] or 0) == int(top["c"] or 0):
        return "", "unlinked"      # 无法唯一对应 → 待重新关联
    return str(top["exam"]), "relinked"


def _reservation_item(conn, row) -> dict:
    qids = [str(q) for q in _jlist(row["qids_json"]) if str(q or "").strip()]
    fps = [str(f) for f in _jlist(row["fps_json"]) if str(f or "").strip()]
    doc_ids = [int(i) for i in _jlist(row["doc_ids_json"]) if str(i).isdigit()]
    cur_exam, status = _reservation_resolve_exam(conn, row)
    cur_qids: set[str] = set()
    cur_fps: set[str] = set()
    cur_count = 0
    if cur_exam:
        docs = _exam_rows_brief(cur_exam)
        cur_count = len(docs)
        cur_qids = {str(r["qid"] or "").strip() for r in docs
                    if str(r["qid"] or "").strip()}
        cur_fps = {str(r["material_fp"] or "").strip() for r in docs
                   if str(r["material_fp"] or "").strip()}
    missing_qids = [q for q in qids if q not in cur_qids] if cur_exam else list(qids)
    missing_fps = [f for f in fps if f not in cur_fps] if cur_exam else list(fps)
    status_label = {"ok": "有效", "relinked": "已重新关联",
                    "unlinked": "待重新关联"}[status]
    return {
        "id": int(row["id"]), "res_id": row["res_id"],
        "exam": row["exam"], "current_exam": cur_exam,
        "title": row["title"] or row["exam"],
        "version": int(row["version"] or 1),
        "active": bool(row["active"]),
        "created_at": float(row["created_at"] or 0),
        "updated_at": float(row["updated_at"] or 0),
        "released_at": float(row["released_at"] or 0),
        "status": status, "status_label": status_label,
        "qids_count": len(qids), "fps_count": len(fps),
        "doc_ids_count": len(doc_ids),
        "matched_qids": len(qids) - len(missing_qids),
        "missing_qids": missing_qids, "missing_fps": missing_fps,
        "current_count": cur_count,
        "exam_key": row["exam_key"] or _exam_key(row["exam"] or ""),
    }


def list_reservations(include_released: bool = False) -> dict:
    conn = connect()
    try:
        sql = ("SELECT * FROM exam_reservations" +
               ("" if include_released else " WHERE active=1") +
               " ORDER BY created_at DESC, id DESC")
        rows = conn.execute(sql).fetchall()
        items = [_reservation_item(conn, r) for r in rows]
        return {"items": items, "total": len(items)}
    except sqlite3.OperationalError:
        return {"items": [], "total": 0}
    finally:
        conn.close()


def reserve_exam(exam: str) -> dict:
    exam = str(exam or "").strip()
    if not exam:
        return {"ok": False, "error": "缺少卷名"}
    conn = connect()
    try:
        rows, qids, fps, doc_ids = _paper_snapshot(conn, exam)
        if not rows:
            return {"ok": False, "error": "未找到该套卷或卷内暂无题目"}
        conn.execute("BEGIN IMMEDIATE")
        active = conn.execute(
            "SELECT * FROM exam_reservations WHERE exam=? AND active=1",
            (exam,)).fetchone()
        if active:
            conn.commit()
            return {"ok": True, "created": False, "item": _reservation_item(conn, active)}
        mx = conn.execute(
            "SELECT COALESCE(MAX(version),0) v FROM exam_reservations WHERE exam=?",
            (exam,)).fetchone()
        version = int(mx["v"] or 0) + 1
        now = time.time()
        res_id = "res-" + uuid.uuid4().hex[:12]
        conn.execute(
            """INSERT INTO exam_reservations
               (res_id,exam,exam_key,title,version,active,created_at,updated_at,
                qids_json,fps_json,doc_ids_json,content_sig,meta_json)
               VALUES(?,?,?,?,?,1,?,?,?,?,?,?,?)""",
            (res_id, exam, _exam_key(exam), exam, version, now, now,
             json.dumps(qids, ensure_ascii=False),
             json.dumps(fps, ensure_ascii=False),
             json.dumps(doc_ids), _content_sig(conn),
             json.dumps(exam_paper_meta(exam), ensure_ascii=False)))
        conn.commit()
        row = conn.execute(
            "SELECT * FROM exam_reservations WHERE res_id=?", (res_id,)).fetchone()
        return {"ok": True, "created": True, "item": _reservation_item(conn, row)}
    except sqlite3.IntegrityError:
        conn.rollback()
        row = conn.execute(
            "SELECT * FROM exam_reservations WHERE exam=? AND active=1",
            (exam,)).fetchone()
        return {"ok": True, "created": False,
                "item": _reservation_item(conn, row) if row else None}
    finally:
        conn.close()


def release_exam(exam: str, version=None) -> dict:
    exam = str(exam or "").strip()
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM exam_reservations WHERE exam=? AND active=1",
            (exam,)).fetchone()
        if not row:
            conn.commit()
            return {"ok": True, "released": False, "already": True}
        if version is not None and str(version) != "" and int(version) != int(row["version"] or 1):
            conn.commit()
            return {
                "ok": False, "code": "stale",
                "error": "留卷版本已更新，请刷新后再解除",
                "item": _reservation_item(conn, row),
            }
        now = time.time()
        conn.execute(
            "UPDATE exam_reservations SET active=0, updated_at=?, released_at=? "
            "WHERE id=?", (now, now, row["id"]))
        conn.commit()
        row2 = conn.execute(
            "SELECT * FROM exam_reservations WHERE id=?", (row["id"],)).fetchone()
        return {"ok": True, "released": True, "item": _reservation_item(conn, row2)}
    finally:
        conn.close()


def _reservation_protected_clause(conn, alias: str = "") -> tuple[str, tuple]:
    """生成「命中有效留卷保护范围」的 OR 条件（不含 NOT）。"""
    try:
        rows = conn.execute(
            "SELECT * FROM exam_reservations WHERE active=1").fetchall()
    except sqlite3.OperationalError:
        return "", ()
    if not rows:
        return "", ()
    p = f"{alias}." if alias else ""
    cur_sig = _content_sig(conn)
    exams: set[str] = set()
    qids: set[str] = set()
    fps: set[str] = set()
    ids: set[int] = set()
    for r in rows:
        exams.add(str(r["exam"]))
        cur_exam, _ = _reservation_resolve_exam(conn, r)
        if cur_exam:
            exams.add(cur_exam)
        qids.update(str(q) for q in _jlist(r["qids_json"]) if str(q or "").strip())
        fps.update(str(f) for f in _jlist(r["fps_json"]) if str(f or "").strip())
        if cur_sig and r["content_sig"] and r["content_sig"] == cur_sig:
            ids.update(int(i) for i in _jlist(r["doc_ids_json"]) if str(i).isdigit())
    clauses: list[str] = []
    args: list = []
    if exams:
        ex = sorted(exams)
        clauses.append(f"{p}exam IN ({','.join('?' * len(ex))})")
        args.extend(ex)
    if qids:
        qs = sorted(qids)
        clauses.append(f"({p}qid IS NOT NULL AND {p}qid<>'' AND {p}qid IN ({','.join('?' * len(qs))}))")
        args.extend(qs)
    if fps:
        fs = sorted(fps)
        clauses.append(f"({p}material_fp IS NOT NULL AND {p}material_fp<>'' AND {p}material_fp IN ({','.join('?' * len(fs))}))")
        args.extend(fs)
    if ids:
        iids = sorted(ids)
        clauses.append(f"{p}id IN ({','.join('?' * len(iids))})")
        args.extend(iids)
    if not clauses:
        return "", ()
    return " OR ".join(clauses), tuple(args)


def reservation_protect_sql(conn, alias: str = "") -> tuple[str, tuple]:
    """生成「排除有效留卷保护范围」的 SQL 条件（空 qid/fp 不跨卷匹配）。

    保护来源：有效留卷卷名下的当前文档（含缺标识题）、快照里的非空 qid、
    快照里的非空 material_fp；数字 id 仅在题库指纹一致时兜底。
    """
    clause, args = _reservation_protected_clause(conn, alias)
    if not clause:
        return "", ()
    return " AND NOT (" + clause + ")", args


def reservation_protected_sql(conn, alias: str = "") -> tuple[str, tuple]:
    """生成「命中有效留卷保护范围」的 SQL 条件（用于搜题/详情提示）。"""
    clause, args = _reservation_protected_clause(conn, alias)
    if not clause:
        return "", ()
    return " AND (" + clause + ")", args


def active_reservation_count() -> int:
    try:
        conn = connect()
        try:
            return int(conn.execute(
                "SELECT COUNT(*) c FROM exam_reservations WHERE active=1"
            ).fetchone()["c"] or 0)
        finally:
            conn.close()
    except sqlite3.Error:
        return 0


def protected_doc_ids(conn) -> set[int]:
    sql, args = reservation_protected_sql(conn)
    if not sql:
        return set()
    rows = conn.execute(
        "SELECT id FROM documents WHERE 1=1" + sql, args).fetchall()
    return {int(r["id"]) for r in rows}


def doc_reservation_info(doc_id: int) -> dict:
    """某题是否落在留卷保护范围内，以及对应留卷卷名。"""
    conn = connect()
    try:
        sql, args = reservation_protected_sql(conn)
        if not sql:
            return {"reserved": False, "exams": []}
        row = conn.execute(
            "SELECT id FROM documents WHERE id=? AND 1=1" + sql,
            (int(doc_id),) + args).fetchone()
        if not row:
            return {"reserved": False, "exams": []}
        exams = []
        for r in conn.execute(
                "SELECT * FROM exam_reservations WHERE active=1").fetchall():
            cur_exam, _ = _reservation_resolve_exam(conn, r)
            exams.append(cur_exam or r["exam"])
        return {"reserved": True, "exams": sorted(set(exams))}
    except sqlite3.Error:
        return {"reserved": False, "exams": []}
    finally:
        conn.close()


def reservation_preview(exam: str, module: str = "", kaodian: str = "",
                        target: str = "", paper: str = "", year: str = "") -> dict:
    exam = str(exam or "").strip()
    rows = _exam_rows_brief(exam)
    if not rows:
        return {"ok": False, "error": "未找到该套卷", "exam": exam}
    conn = connect()
    try:
        hist = _history_sets(conn)
        counts = {"same_qid": 0, "missing_id": 0, "same_material": 0, "first": 0}
        for r in rows:
            counts[_classify_doc(r, hist)] += 1
        filtered = []
        for r in rows:
            if module and str(r["module"] or "") != module:
                continue
            if kaodian and not str(r["kaodian"] or "").startswith(kaodian):
                continue
            filtered.append(r)
        protected = protected_doc_ids(conn)
        reserved_excluded = sum(1 for r in filtered if int(r["id"]) in protected)
        # 与其它留卷卷的重合提示
        active_rows = conn.execute(
            "SELECT * FROM exam_reservations WHERE active=1").fetchall()
        self_row = next((r for r in active_rows if str(r["exam"]) == exam), None)
        overlaps = []
        for r in active_rows:
            if str(r["exam"]) == exam:
                continue
            other_exam, _ = _reservation_resolve_exam(conn, r)
            oq = {str(q) for q in _jlist(r["qids_json"]) if str(q or "").strip()}
            of = {str(f) for f in _jlist(r["fps_json"]) if str(f or "").strip()}
            if other_exam:
                od = _exam_rows_brief(other_exam)
                oq.update(str(x["qid"] or "").strip() for x in od if str(x["qid"] or "").strip())
                of.update(str(x["material_fp"] or "").strip() for x in od if str(x["material_fp"] or "").strip())
            same_q = same_m = 0
            for r0 in rows:
                q = str(r0["qid"] or "").strip()
                fp = str(r0["material_fp"] or "").strip()
                if q and q in oq:
                    same_q += 1
                elif fp and fp in of:
                    same_m += 1
            if same_q + same_m:
                overlaps.append({
                    "exam": r["exam"], "current_exam": other_exam,
                    "res_id": r["res_id"], "version": int(r["version"] or 1),
                    "same_qid": same_q, "same_material": same_m,
                    "total": same_q + same_m,
                })
        meta = exam_paper_meta(exam)
        out = {
            "ok": True, "exam": exam, "total": len(rows),
            "answered_same": counts["same_qid"],
            "only_material": counts["same_material"],
            "missing_identifier": counts["missing_id"],
            "no_record": counts["first"],
            "eligible": len(filtered),
            "reserved_excluded": reserved_excluded,
            "remaining_candidates": max(0, len(filtered) - reserved_excluded),
            "reserved_self": ({
                "res_id": self_row["res_id"],
                "version": int(self_row["version"] or 1),
                "exam": self_row["exam"],
            } if self_row else None),
            "overlaps": overlaps,
        }
        out.update({
            "year": meta.get("year", ""), "target": meta.get("target", ""),
            "paper": meta.get("paper", ""), "paper_name": meta.get("paper_name", ""),
            "status": meta.get("status", ""), "expected": meta.get("expected"),
            "c": meta.get("c", len(rows)),
            "rule_source": meta.get("rule_source", ""), "note": meta.get("note", ""),
        })
        return out
    finally:
        conn.close()


# ---------------- 开卷快照 / 交卷会话 ----------------

def _tri_bool(v):
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    if isinstance(v, str):
        s = v.strip().lower()
        if s in ("", "null", "none"):
            return None
        if s in ("true", "1", "yes"):
            return True
        if s in ("false", "0", "no"):
            return False
    return bool(v)


def open_exam_session(exam: str, ids: list, title: str = "",
                      reservation: dict | None = None, legacy: bool = False) -> dict:
    clean_ids = [int(i) for i in ids if str(i).isdigit()]
    conn = connect()
    try:
        if not clean_ids:
            return {"ok": False, "error": "题号为空，无法开卷"}
        hist = _history_sets(conn)
        rows = {}
        if clean_ids:
            ph = ",".join("?" * len(clean_ids))
            for r in conn.execute(
                    f"SELECT id, qid, material_fp FROM documents WHERE id IN ({ph})",
                    tuple(clean_ids)).fetchall():
                rows[int(r["id"])] = r
        cats = {}
        for did in clean_ids:
            if legacy or did not in rows:
                cats[str(did)] = "missing_id"
            else:
                cats[str(did)] = _classify_doc(rows[did], hist)
        now = time.time()
        sid = "s-" + uuid.uuid4().hex[:16]
        res = reservation if isinstance(reservation, dict) else {}
        conn.execute(
            """INSERT INTO exam_sessions
               (session_id,exam,title,opened_at,reservation_id,reservation_exam,
                reservation_version,legacy,categories_json,items_json,status,settled_at,result_json)
               VALUES(?,?,?,?,?,?,?,?,?,?, 'open', 0, '')""",
            (sid, str(exam or title or ""), str(title or exam or ""), now,
             str(res.get("res_id") or ""), str(res.get("exam") or exam or ""),
             int(res.get("version") or 0), 1 if legacy else 0,
             json.dumps(cats, ensure_ascii=False),
             json.dumps(clean_ids)))
        conn.commit()
        return {
            "ok": True, "session_id": sid, "exam": str(exam or title or ""),
            "title": str(title or exam or ""), "opened_at": now,
            "legacy": bool(legacy), "categories": cats, "items": clean_ids,
            "reservation_id": str(res.get("res_id") or ""),
            "reservation_exam": str(res.get("exam") or exam or ""),
            "reservation_version": int(res.get("version") or 0),
        }
    finally:
        conn.close()


def get_exam_session(session_id: str) -> dict | None:
    conn = connect()
    try:
        r = conn.execute(
            "SELECT * FROM exam_sessions WHERE session_id=?",
            (str(session_id or ""),)).fetchone()
        if not r:
            return None
        out = dict(r)
        out["categories"] = json.loads(r["categories_json"] or "{}")
        out["items"] = _jlist(r["items_json"])
        out["result"] = json.loads(r["result_json"] or "null") if r["result_json"] else None
        return out
    finally:
        conn.close()


def _empty_group(key: str) -> dict:
    return {"key": key, "label": _GROUP_LABELS.get(key, key),
            "ok": 0, "wrong": 0, "blank": 0, "ungraded": 0,
            "judged": 0, "rate": None}


def _finish_group(g: dict) -> dict:
    g["judged"] = g["ok"] + g["wrong"]
    g["rate"] = round(g["ok"] / g["judged"] * 100, 1) if g["judged"] else None
    return g


def _build_first_answer_report(session_row, submitted: dict,
                               existing: dict) -> dict:
    try:
        cats = json.loads(session_row["categories_json"] or "{}")
    except (TypeError, ValueError):
        cats = {}
    items = [int(i) for i in _jlist(session_row["items_json"]) if str(i).isdigit()]
    groups = {k: _empty_group(k) for k in _GROUP_ORDER}
    details = []
    for did in items:
        key = cats.get(str(did), "missing_id")
        if key not in groups:
            key = "missing_id"
        g = groups[key]
        sub = submitted.get(did)
        status = "blank"
        if sub is not None:
            sel = str(sub.get("selected") or "")
            if not sel:
                g["blank"] += 1
            else:
                correct = sub.get("correct")
                if correct is None:
                    g["ungraded"] += 1
                    status = "ungraded"
                elif correct:
                    g["ok"] += 1
                    status = "ok"
                else:
                    g["wrong"] += 1
                    status = "wrong"
        elif did in existing:
            correct = existing[did]
            if correct is None:
                g["ungraded"] += 1
                status = "ungraded"
            elif correct:
                g["ok"] += 1
                status = "ok"
            else:
                g["wrong"] += 1
                status = "wrong"
        else:
            g["blank"] += 1
        details.append({
            "doc_id": did, "group": key, "status": status,
            "selected": (str(sub.get("selected") or "") if sub else ""),
            "correct": (None if sub is None and did not in existing
                        else (sub.get("correct") if sub is not None
                              else existing.get(did))),
        })
    glist = [_finish_group(groups[k]) for k in _GROUP_ORDER]
    overall = _empty_group("all")
    overall["label"] = "全卷"
    for g in glist:
        for k in ("ok", "wrong", "blank", "ungraded", "judged"):
            overall[k] += g[k]
    _finish_group(overall)
    return {
        "groups": glist,
        "overall": overall,
        "details": details,
        "first_wrong_ids": [d["doc_id"] for d in details
                            if d["group"] == "first" and d["status"] == "wrong"],
        "legacy": bool(session_row["legacy"]),
        "note": ("旧草稿缺少可靠开卷快照，相关题位归「历史记录有限」"
                 if session_row["legacy"] else ""),
        "empty_text": "" if overall["judged"] else "暂无可判分记录",
        "generated_at": time.time(),
    }


def add_answers_batch(items: list, session_id: str = "") -> dict:
    """批量落库（三态保留）+ 开卷会话幂等重试 + 首答报告 + 自动解除留卷。"""
    clean = []
    for it in (items or []):
        if isinstance(it, dict):
            d = it
        else:
            d = {
                "doc_id": getattr(it, "doc_id", 0),
                "selected": getattr(it, "selected", ""),
                "correct": getattr(it, "correct", None),
                "ms": getattr(it, "ms", 0),
                "guessed": getattr(it, "guessed", False),
            }
        try:
            did = int(d.get("doc_id") or 0)
        except (TypeError, ValueError):
            continue
        if did <= 0:
            continue
        clean.append({
            "doc_id": did,
            "selected": str(d.get("selected") or ""),
            "correct": _tri_bool(d.get("correct")),
            "ms": int(d.get("ms") or 0),
            "guessed": bool(d.get("guessed")),
        })
    sid = str(session_id or "").strip()
    conn = connect()
    try:
        sess = None
        if sid:
            sess = conn.execute(
                "SELECT * FROM exam_sessions WHERE session_id=?", (sid,)).fetchone()
            if not sess:
                sid = ""
            elif sess["status"] == "settled" and sess["result_json"]:
                try:
                    saved = json.loads(sess["result_json"])
                except (TypeError, ValueError):
                    saved = None
                if isinstance(saved, dict):
                    return {
                        "ok": True, "n": 0, "total": len(clean),
                        "replayed": True, "annihilated": [],
                        "session_id": sid,
                        "report": saved.get("report"),
                        "reservation_released": bool(saved.get("reservation_released")),
                        "reservation_release_reason": saved.get("reservation_release_reason", ""),
                    }
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            pass
        now = time.time()
        annihilated: list[int] = []
        newly: list[tuple[int, bool]] = []
        inserted = 0
        existing: dict[int, bool | None] = {}
        if sid:
            for r in conn.execute(
                    "SELECT doc_id, correct FROM exam_session_results WHERE session_id=?",
                    (sid,)).fetchall():
                existing[int(r["doc_id"])] = (
                    None if r["correct"] is None else bool(r["correct"]))
        for it in clean:
            did = it["doc_id"]
            if sid and did in existing:
                continue        # 同会话重试：已落库题不重复写
            correct = it["correct"]
            graded = correct is not None
            prev = conn.execute(
                """SELECT MAX(CASE WHEN correct=0 THEN id END) lw,
                          MAX(CASE WHEN correct=1 THEN id END) lr
                   FROM answers WHERE doc_id=?""", (did,)).fetchone()
            cur = conn.execute(
                f"""INSERT INTO answers(doc_id,qid,selected,correct,ms,created_at,guessed)
                    VALUES(?,{_QID_OF_DOC},?,?,?,?,?)""",
                (did, did, it["selected"], int(correct) if graded else None,
                 it["ms"], now, int(it["guessed"])))
            ans_id = cur.lastrowid
            inserted += 1
            if graded and correct and (prev["lw"] or 0) > (prev["lr"] or 0):
                annihilated.append(did)
            if sid:
                conn.execute(
                    """INSERT OR REPLACE INTO exam_session_results
                       (session_id,doc_id,answer_id,correct,created_at)
                       VALUES(?,?,?,?,?)""",
                    (sid, did, ans_id, int(correct) if graded else None, now))
                existing[did] = correct
            if graded:
                newly.append((did, bool(correct) and not it["guessed"]))
        report = None
        released = False
        release_reason = ""
        if sid and sess is not None:
            submitted = {it["doc_id"]: it for it in clean}
            report = _build_first_answer_report(sess, submitted, existing)
            report["session_id"] = sid
            report["exam"] = sess["exam"]
            report["title"] = sess["title"]
            report["opened_at"] = float(sess["opened_at"] or 0)
            report["settled_at"] = now
            # 自动解除：只解除开卷时绑定的那次留卷版本
            rid = str(sess["reservation_id"] or "")
            rver = int(sess["reservation_version"] or 0)
            if rid and rver:
                row = conn.execute(
                    "SELECT * FROM exam_reservations WHERE res_id=?", (rid,)).fetchone()
                if row and int(row["active"] or 0) == 1 and int(row["version"] or 1) == rver:
                    conn.execute(
                        "UPDATE exam_reservations SET active=0, updated_at=?, released_at=? "
                        "WHERE id=?", (now, now, row["id"]))
                    released = True
                    release_reason = "交卷成功，自动解除对应留卷"
                elif row and int(row["active"] or 0) == 1:
                    release_reason = "留卷版本已更新，保留新留卷"
                else:
                    release_reason = "对应留卷已解除或版本已更新"
            payload = {"report": report, "reservation_released": released,
                       "reservation_release_reason": release_reason,
                       "annihilated": annihilated}
            conn.execute(
                "UPDATE exam_sessions SET status='settled', settled_at=?, result_json=? "
                "WHERE session_id=?",
                (now, json.dumps(payload, ensure_ascii=False), sid))
        conn.commit()
        # 复习排期 / 掌握度在事务提交后执行；重试不会重复写答案，也不会重复推进
        for did, is_ok in newly:
            try:
                _schedule_review(did, is_ok)
                update_mastery(did, is_ok)
            except Exception:  # noqa: BLE001
                log.debug("交卷后复习/掌握度更新失败 doc=%s", did, exc_info=True)
        return {
            "ok": True, "n": inserted,
            "total": len(clean), "replayed": False,
            "annihilated": annihilated, "session_id": sid,
            "report": report, "reservation_released": released,
            "reservation_release_reason": release_reason,
        }
    finally:
        conn.close()


# ================================================================
# EXAM-P1-001：地方专题草稿、作答版本与批改快照
# ================================================================

def _topic_draft_dict(row) -> dict:
    d = dict(row)
    try:
        d["scroll"] = json.loads(d.get("scroll_json") or "{}")
    except (TypeError, ValueError):
        d["scroll"] = {}
    return d


def save_topic_draft(task_id: str, topic_id: str = "", content: str = "",
                     cursor_pos: int = 0, selected_paragraph: str = "",
                     panel: str = "answer", scroll: dict | None = None) -> dict:
    tid = str(task_id or "").strip()
    if not tid:
        return {}
    now = time.time()
    scroll_json = json.dumps(scroll or {}, ensure_ascii=False)
    conn = connect()
    _ensure_grade_score(conn)
    conn.execute(
        """INSERT INTO topic_drafts
           (task_id,topic_id,content,cursor_pos,selected_paragraph,panel,
            scroll_json,updated_at) VALUES(?,?,?,?,?,?,?,?)
           ON CONFLICT(task_id) DO UPDATE SET
             topic_id=excluded.topic_id, content=excluded.content,
             cursor_pos=excluded.cursor_pos,
             selected_paragraph=excluded.selected_paragraph,
             panel=excluded.panel, scroll_json=excluded.scroll_json,
             updated_at=excluded.updated_at""",
        (tid, topic_id or "", content or "", max(0, int(cursor_pos or 0)),
         selected_paragraph or "", panel or "answer", scroll_json, now))
    conn.commit()
    row = conn.execute("SELECT * FROM topic_drafts WHERE task_id=?", (tid,)).fetchone()
    conn.close()
    return _topic_draft_dict(row) if row else {}


def get_topic_draft(task_id: str) -> dict | None:
    tid = str(task_id or "").strip()
    if not tid:
        return None
    conn = connect()
    _ensure_grade_score(conn)
    row = conn.execute("SELECT * FROM topic_drafts WHERE task_id=?", (tid,)).fetchone()
    conn.close()
    return _topic_draft_dict(row) if row else None


def list_topic_drafts(topic_id: str = "") -> list[dict]:
    conn = connect()
    _ensure_grade_score(conn)
    sql = "SELECT * FROM topic_drafts"
    args: list = []
    if topic_id:
        sql += " WHERE topic_id=?"
        args.append(topic_id)
    sql += " ORDER BY updated_at DESC"
    rows = conn.execute(sql, args).fetchall()
    conn.close()
    return [_topic_draft_dict(r) for r in rows]


def save_topic_submission(submission_id: str, task_id: str, topic_id: str = "",
                          material_id: str = "", material_version: int = 0,
                          checklist_version: int = 0, answer: str = "",
                          hint_used: bool = False, mode: str = "local",
                          parent_submission_id: str = "",
                          revised_item_id: str = "", version: int = 1,
                          grade_id: int = 0) -> int:
    conn = connect()
    _ensure_grade_score(conn)
    cur = conn.execute(
        """INSERT INTO topic_submissions
           (submission_id,task_id,topic_id,material_id,material_version,
            checklist_version,answer,hint_used,mode,parent_submission_id,
            revised_item_id,version,grade_id,created_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (str(submission_id), str(task_id), topic_id or "", material_id or "",
         int(material_version or 0), int(checklist_version or 0),
         (answer or "")[:8000], 1 if hint_used else 0, mode or "local",
         parent_submission_id or "", revised_item_id or "", int(version or 1),
         int(grade_id or 0), time.time()))
    conn.commit()
    sid = int(cur.lastrowid or 0)
    conn.close()
    return sid


def get_topic_submission(submission_id: str) -> dict | None:
    conn = connect()
    _ensure_grade_score(conn)
    row = conn.execute(
        "SELECT * FROM topic_submissions WHERE submission_id=?",
        (str(submission_id or ""),)).fetchone()
    conn.close()
    return dict(row) if row else None


def list_topic_submissions(task_id: str = "", topic_id: str = "",
                           limit: int = 50) -> list[dict]:
    conn = connect()
    _ensure_grade_score(conn)
    sql = "SELECT * FROM topic_submissions WHERE 1=1"
    args: list = []
    if task_id:
        sql += " AND task_id=?"
        args.append(task_id)
    if topic_id:
        sql += " AND topic_id=?"
        args.append(topic_id)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(max(1, min(200, int(limit))))
    rows = conn.execute(sql, args).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def update_topic_submission_grade(submission_id: str, grade_id: int) -> None:
    conn = connect()
    _ensure_grade_score(conn)
    conn.execute(
        "UPDATE topic_submissions SET grade_id=? WHERE submission_id=?",
        (int(grade_id or 0), str(submission_id or "")))
    conn.commit()
    conn.close()

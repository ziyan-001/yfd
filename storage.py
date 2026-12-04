# -*- coding: utf-8 -*-
"""storage：长期知识库的持久化层（SQLite，三层库物理隔离）。

对齐《整体骨架脉络》附录 A / D.3：三层库物理分离，不通过逻辑标记区分。
  - knowledge_shared.db    共享库：公开爬取 A 类 + 提炼发布的 A 类（全公司可见）
  - knowledge_team.db      团队库：C 类业务回顾 + 本域受限 A 类（仅本域可见）
  - knowledge_personal.db  个人库：B 类私密经历 + inbox 草稿（仅本人可见）
  - knowledge_meta.db      元数据库：dedup_index / cache / seeds / card_locations（全局共享）

为什么 meta 单独一库：去重与缓存必须跨三库比对（同一条知识不能因进不同库而重复入库），
所以这三张表放全局共享的 meta 库；cards 分三库物理隔离。

兼容性：
  - get_store(db_path=None) → 四库架构（默认）
  - get_store(db_path=":memory:") 或自定义路径 → 回退单库模式（供测试 / 自定义），
    单库内同时建 cards 与 meta 表，调用签名不变。
"""
from __future__ import annotations

import array
import json
import shutil
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

from models import CardRecord, DedupResult, TextItem

# 与 dedup / cache 共用同一套归一化 hash，保证三处口径一致
from mcp_tools.dedup import _exact_hash, _main_domain

# --------------------------------------------------------------- 库文件布局
_LIB_DIR = Path(__file__).resolve().parent
DB_SHARED = _LIB_DIR / "knowledge_shared.db"
DB_TEAM = _LIB_DIR / "knowledge_team.db"
DB_PERSONAL = _LIB_DIR / "knowledge_personal.db"
DB_META = _LIB_DIR / "knowledge_meta.db"
OLD_DB = _LIB_DIR / "knowledge.db"          # 旧单库（迁移源，迁移后重命名为 .bak）
_DEFAULT_DB = DB_SHARED                      # 兼容：默认指向共享库文件路径

LIBRARY_SHARED = "shared"
LIBRARY_TEAM = "team"
LIBRARY_PERSONAL = "personal"
_CARD_LIBRARIES = (LIBRARY_SHARED, LIBRARY_TEAM, LIBRARY_PERSONAL)
_LIB_DB = {LIBRARY_SHARED: DB_SHARED, LIBRARY_TEAM: DB_TEAM, LIBRARY_PERSONAL: DB_PERSONAL}

# --------------------------------------------------------------- schema
# cards 表：三库各自一份（物理隔离）。新列带默认值，旧数据迁移时自动填充。
_SCHEMA_CARDS = """
CREATE TABLE IF NOT EXISTS cards (
    card_id            TEXT PRIMARY KEY,
    doc_id             TEXT DEFAULT '',
    question           TEXT DEFAULT '',
    solution           TEXT DEFAULT '',
    key_points         TEXT DEFAULT '[]',
    key_points_source  TEXT DEFAULT '',   -- rule / llm / pending（要点来源与状态）
    key_points_model   TEXT DEFAULT '',   -- LLM 精炼所用模型名（规则提取为空）
    key_points_updated_at REAL DEFAULT 0,
    source_url         TEXT DEFAULT '',
    source_name        TEXT DEFAULT '',
    source_type        TEXT DEFAULT '',
    contributor_id     TEXT DEFAULT '',
    contributed_date   TEXT DEFAULT '',
    origin_report_id   TEXT DEFAULT '',
    project_id         TEXT DEFAULT '',   -- 所属项目（团队项目经验卡用；个人卡为空）
    assets             TEXT DEFAULT '[]',
    tags               TEXT DEFAULT '[]',
    accepted           INTEGER,
    answer_score       REAL,
    quality_score      REAL DEFAULT 0.0,
    problem_cluster_id TEXT DEFAULT '',
    solution_cluster_id TEXT DEFAULT '',
    normalized_hash    TEXT DEFAULT '',
    status             TEXT DEFAULT 'published',
    domain             TEXT DEFAULT 'it',
    category           TEXT DEFAULT '其他',
    category_method    TEXT DEFAULT 'default',
    classification     TEXT DEFAULT 'L1',
    authority_level    TEXT DEFAULT 'L3',
    confidence         REAL DEFAULT 0.0,
    posterior_mean     REAL DEFAULT 0.0,
    posterior_var      REAL DEFAULT 0.0,
    alpha              REAL DEFAULT 0.0,
    beta               REAL DEFAULT 0.0,
    solved             INTEGER DEFAULT 0,
    unsolved           INTEGER DEFAULT 0,
    verify_count       INTEGER DEFAULT 0,
    last_verified_at   REAL DEFAULT 0.0,
    visibility         TEXT DEFAULT 'public',
    disputed           INTEGER DEFAULT 0,
    corroboration_factor REAL DEFAULT 1.0,
    propagate_zone     TEXT DEFAULT '',
    decision_chain     TEXT DEFAULT '[]',
    critic_defects     TEXT DEFAULT '[]',
    mask_verified      TEXT DEFAULT '',
    mask_quality       REAL DEFAULT 0.0,
    created_at         REAL DEFAULT 0,
    updated_at         REAL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_cards_domain   ON cards(domain);
CREATE INDEX IF NOT EXISTS idx_cards_category ON cards(category);
CREATE INDEX IF NOT EXISTS idx_cards_dom_cat  ON cards(domain, category);
CREATE INDEX IF NOT EXISTS idx_cards_cluster  ON cards(problem_cluster_id);
CREATE INDEX IF NOT EXISTS idx_cards_hash     ON cards(normalized_hash);
"""

# meta 库：全局共享的去重 / 缓存 / 种子 / 卡片路由表
_SCHEMA_META = """
CREATE TABLE IF NOT EXISTS dedup_index (
    item_id             TEXT PRIMARY KEY,
    text                TEXT,
    normalized_hash     TEXT,
    problem_cluster_id  TEXT DEFAULT '',
    solution_cluster_id TEXT DEFAULT '',
    source_domain       TEXT DEFAULT '',
    source_url          TEXT DEFAULT '',
    decision            TEXT DEFAULT '',
    created_at          REAL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS cache (
    normalized_hash TEXT PRIMARY KEY,
    card_id         TEXT,
    created_at      REAL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS seeds (
    item_id    TEXT PRIMARY KEY,
    label      REAL,
    source     TEXT DEFAULT 'rule',
    created_at REAL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS card_locations (
    card_id  TEXT PRIMARY KEY,
    library  TEXT DEFAULT 'shared',
    created_at REAL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS embeddings (
    card_id    TEXT PRIMARY KEY,
    library    TEXT DEFAULT 'shared',
    domain     TEXT DEFAULT '',
    category   TEXT DEFAULT '',
    dim        INTEGER DEFAULT 1024,
    vec        BLOB,
    created_at REAL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_emb_library ON embeddings(library);
CREATE INDEX IF NOT EXISTS idx_emb_domain  ON embeddings(domain);
CREATE INDEX IF NOT EXISTS idx_emb_dom_cat ON embeddings(domain, category);
CREATE TABLE IF NOT EXISTS quality_events (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    card_id   TEXT,
    ftype     TEXT,          -- solved / unsolved
    scene     TEXT DEFAULT '',
    user_id   TEXT DEFAULT '',
    created_at REAL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_qe_card ON quality_events(card_id);
CREATE INDEX IF NOT EXISTS idx_qe_dedup ON quality_events(card_id, ftype, scene, user_id, created_at);
CREATE TABLE IF NOT EXISTS refined_clusters (
    problem_cluster_id TEXT PRIMARY KEY,
    status     TEXT DEFAULT 'done',   -- done / failed / skipped
    card_id    TEXT DEFAULT '',       -- 被 refine 回填的代表卡
    created_at REAL DEFAULT 0
);
"""

_COMBINED_SCHEMA = _SCHEMA_CARDS + _SCHEMA_META   # 单库兼容模式用

# cards 表后增列（存量库迁移用）。(列名, 列定义) 顺序与 _SCHEMA_CARDS 对齐。
_NEW_CARD_COLUMNS = [
    ("confidence", "REAL DEFAULT 0.0"),
    ("posterior_mean", "REAL DEFAULT 0.0"),
    ("posterior_var", "REAL DEFAULT 0.0"),
    ("alpha", "REAL DEFAULT 0.0"),
    ("beta", "REAL DEFAULT 0.0"),
    ("solved", "INTEGER DEFAULT 0"),
    ("unsolved", "INTEGER DEFAULT 0"),
    ("verify_count", "INTEGER DEFAULT 0"),
    ("last_verified_at", "REAL DEFAULT 0.0"),
    ("visibility", "TEXT DEFAULT 'public'"),
    ("disputed", "INTEGER DEFAULT 0"),
    ("corroboration_factor", "REAL DEFAULT 1.0"),
    ("propagate_zone", "TEXT DEFAULT ''"),
    ("final_score", "REAL DEFAULT 0.0"),
    ("decision_chain", "TEXT DEFAULT '[]'"),
    ("critic_defects", "TEXT DEFAULT '[]'"),
    ("mask_verified", "TEXT DEFAULT ''"),
    ("mask_quality", "REAL DEFAULT 0.0"),
    # 要点分层重建：来源 / 模型 / 更新时间（存量库补列，幂等）
    ("key_points_source", "TEXT DEFAULT ''"),
    ("key_points_model", "TEXT DEFAULT ''"),
    ("key_points_updated_at", "REAL DEFAULT 0"),
    # 团队项目经验：卡片归属项目（存量库补列，幂等）
    ("project_id", "TEXT DEFAULT ''"),
]


def _ensure_card_columns(conn: sqlite3.Connection) -> None:
    """存量库补齐后增列（幂等：列已存在则跳过）。零丢失，不改旧数据。"""
    existing = {r[1] for r in conn.execute("PRAGMA table_info(cards)").fetchall()}
    for col, ddl in _NEW_CARD_COLUMNS:
        if col in existing:
            continue
        try:
            conn.execute(f"ALTER TABLE cards ADD COLUMN {col} {ddl}")
        except sqlite3.OperationalError:
            pass  # 并发或已存在，忽略
    conn.commit()


# --------------------------------------------------------------- 迁移（一次性，幂等）
def _has_cards(db_path: Path) -> bool:
    if not db_path.exists():
        return False
    try:
        c = sqlite3.connect(str(db_path))
        n = c.execute("SELECT COUNT(*) FROM cards").fetchone()[0]
        c.close()
        return n > 0
    except sqlite3.Error:
        return False


def _migrate_if_needed() -> None:
    """旧单库 knowledge.db → 四库。已迁移（shared 有卡）则跳过。幂等。"""
    if _has_cards(DB_SHARED):
        return
    if not OLD_DB.exists():
        return
    old = sqlite3.connect(str(OLD_DB))
    old.row_factory = sqlite3.Row
    # 建 meta + shared
    meta = sqlite3.connect(str(DB_META))
    meta.executescript(_SCHEMA_META)
    shared = sqlite3.connect(str(DB_SHARED))
    shared.executescript(_SCHEMA_CARDS)
    # 拷贝 cards → shared（新列用默认值：domain=it, category=其他）
    cols = [r[1] for r in old.execute("PRAGMA table_info(cards)").fetchall()]
    col_list = ",".join(cols)
    placeholders = ",".join("?" for _ in cols)
    for row in old.execute(f"SELECT {col_list} FROM cards").fetchall():
        shared.execute(f"INSERT OR REPLACE INTO cards ({col_list}) VALUES ({placeholders})",
                       tuple(row[c] for c in cols))
    # 拷贝 dedup_index / cache / seeds → meta
    for tbl in ("dedup_index", "cache", "seeds"):
        try:
            tcols = [r[1] for r in old.execute(f"PRAGMA table_info({tbl})").fetchall()]
            if not tcols:
                continue
            cl = ",".join(tcols)
            ph = ",".join("?" for _ in tcols)
            for row in old.execute(f"SELECT {cl} FROM {tbl}").fetchall():
                meta.execute(f"INSERT OR REPLACE INTO {tbl} ({cl}) VALUES ({ph})",
                             tuple(row[c] for c in tcols))
        except sqlite3.Error:
            pass
    # 回填 card_locations（旧卡全在 shared）
    for (cid,) in shared.execute("SELECT card_id FROM cards").fetchall():
        meta.execute("INSERT OR REPLACE INTO card_locations (card_id, library, created_at) VALUES (?,?,?)",
                     (cid, LIBRARY_SHARED, time.time()))
    shared.commit()
    meta.commit()
    old.close()
    shared.close()
    meta.close()
    # 旧库备份（不删除，零丢失）
    bak = OLD_DB.with_suffix(".db.bak")
    if not bak.exists():
        shutil.move(str(OLD_DB), str(bak))


_migrated = False


def ensure_migrated() -> None:
    global _migrated
    if not _migrated:
        _migrate_if_needed()
        _migrated = True


def _touch_read_model() -> None:
    """写入后递增内存读模型版本（延迟导入避免循环依赖；失败不影响写入）。"""
    try:
        from mcp_tools import read_model
        read_model.bump_version()
    except Exception:
        pass


# --------------------------------------------------------------- KnowledgeStore
class KnowledgeStore:
    def __init__(self, db_path: str | Path | None = None):
        self._legacy = db_path is not None
        if self._legacy:
            # 单库兼容模式（测试 / 自定义路径）：cards 与 meta 同库
            self.db_path = Path(db_path)
            self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
            self.conn.row_factory = sqlite3.Row
            self.conn.executescript(_COMBINED_SCHEMA)
            self.conn.commit()
            _ensure_card_columns(self.conn)
            self._meta_conn = self.conn
            return
        # 四库模式
        ensure_migrated()
        self.lib_conns: dict[str, sqlite3.Connection] = {}
        for lib, path in _LIB_DB.items():
            c = sqlite3.connect(str(path), check_same_thread=False)
            c.row_factory = sqlite3.Row
            c.executescript(_SCHEMA_CARDS)
            c.commit()
            _ensure_card_columns(c)
            self.lib_conns[lib] = c
        self._meta_conn = sqlite3.connect(str(DB_META), check_same_thread=False)
        self._meta_conn.row_factory = sqlite3.Row
        self._meta_conn.executescript(_SCHEMA_META)
        self._meta_conn.commit()

    # -- 连接选择 --
    def _card_conn(self, library: str = LIBRARY_SHARED) -> sqlite3.Connection:
        if self._legacy:
            return self.conn
        return self.lib_conns.get(library, self.lib_conns[LIBRARY_SHARED])

    @property
    def meta(self) -> sqlite3.Connection:
        return self._meta_conn

    def close(self) -> None:
        if self._legacy:
            self.conn.close()
            return
        for c in self.lib_conns.values():
            c.close()
        self._meta_conn.close()

    @contextmanager
    def transaction(self, library: str = LIBRARY_SHARED):
        """对 card 库与 meta 库开启显式事务：块内写入成功一起提交，异常一起回滚。

        用法：with store.transaction(library="shared"):  store.add_card(..., commit=False); ...
        说明：四库模式下 card 与 meta 是两个物理文件，SQLite 无法做真正的跨库原子提交，
        但本管理器保证「每库内多写要么全成要么全回滚」，避免卡片已写而索引/种子/向量缺失的
        不一致态。块内调用写入方法须传 commit=False，由本管理器统一提交。
        """
        card = self._card_conn(library)
        meta = self.meta
        same_conn = card is meta   # legacy 单库模式下 card 与 meta 同一连接，只 BEGIN 一次
        saved = (card.isolation_level, meta.isolation_level)
        card.isolation_level = None   # 关闭隐式事务，手动控制 BEGIN/COMMIT/ROLLBACK
        if not same_conn:
            meta.isolation_level = None
        try:
            card.execute("BEGIN")
            if not same_conn:
                meta.execute("BEGIN")
            yield card, meta
            card.execute("COMMIT")
            if not same_conn:
                meta.execute("COMMIT")
        except Exception:
            try:
                card.execute("ROLLBACK")
                if not same_conn:
                    meta.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            card.isolation_level, meta.isolation_level = saved

    # -------------------------------------------------------------- cards
    def add_card(
        self,
        question: str = "",
        solution: str = "",
        key_points: Optional[list[str]] = None,
        source_url: str = "",
        source_name: str = "",
        source_type: str = "",
        contributor_id: str = "",
        contributed_date: str = "",
        origin_report_id: str = "",
        assets: Optional[list[str]] = None,
        tags: Optional[list[str]] = None,
        accepted: Optional[bool] = None,
        answer_score: Optional[float] = None,
        quality_score: float = 0.0,
        problem_cluster_id: str = "",
        solution_cluster_id: str = "",
        doc_id: str = "",
        status: str = "published",
        normalized_text: str = "",
        library: str = LIBRARY_SHARED,
        project_id: str = "",
        domain: str = "it",
        category: str = "其他",
        category_method: str = "default",
        classification: str = "L1",
        authority_level: str = "L3",
        confidence: float = 0.0,
        posterior_mean: float = 0.0,
        posterior_var: float = 0.0,
        alpha: float = 0.0,
        beta: float = 0.0,
        visibility: str = "public",
        disputed: bool = False,
        corroboration_factor: float = 1.0,
        propagate_zone: str = "",
        decision_chain: str = "[]",
        critic_defects: str = "[]",
        mask_verified: str = "",
        mask_quality: float = 0.0,
        commit: bool = True,
    ) -> str:
        """写入一张知识卡片到指定库，返回 card_id。normalized_text 用于计算缓存 hash。

        commit=False 时不自行提交，交由外层 transaction() 统一提交/回滚。
        """
        card_id = "c_" + uuid.uuid4().hex[:10]
        norm_hash = _exact_hash(normalized_text or question)
        now = time.time()
        conn = self._card_conn(library)
        conn.execute(
            """INSERT OR REPLACE INTO cards
               (card_id, doc_id, question, solution, key_points, source_url, source_name,
                source_type, contributor_id, contributed_date, origin_report_id, project_id, assets,
                tags, accepted, answer_score, quality_score, problem_cluster_id,
                solution_cluster_id, normalized_hash, status,
                domain, category, category_method, classification, authority_level,
                confidence, posterior_mean, posterior_var, alpha, beta,
                visibility, disputed, corroboration_factor, propagate_zone,
                decision_chain, critic_defects, mask_verified, mask_quality,
                created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (card_id, doc_id, question, solution, json.dumps(key_points or [], ensure_ascii=False),
             source_url, source_name,
             source_type, contributor_id, contributed_date, origin_report_id, project_id,
             json.dumps(assets or [], ensure_ascii=False),
             json.dumps(tags or [], ensure_ascii=False),
             int(accepted) if accepted is not None else None,
             answer_score, quality_score, problem_cluster_id, solution_cluster_id,
             norm_hash, status,
             domain, category, category_method, classification, authority_level,
             confidence, posterior_mean, posterior_var, alpha, beta,
             visibility, int(disputed), corroboration_factor, propagate_zone,
             decision_chain, critic_defects, mask_verified, mask_quality, now, now),
        )
        if commit:
            conn.commit()
        # 路由登记（meta，全局）+ 缓存
        self.meta.execute(
            "INSERT OR REPLACE INTO card_locations (card_id, library, created_at) VALUES (?,?,?)",
            (card_id, library, now),
        )
        if commit:
            self.meta.commit()
        self.cache_set(norm_hash, card_id, commit=commit)
        _touch_read_model()
        return card_id

    def card_library(self, card_id: str) -> Optional[str]:
        row = self.meta.execute(
            "SELECT library FROM card_locations WHERE card_id=?", (card_id,)
        ).fetchone()
        return row["library"] if row else None

    def get_card(self, card_id: str) -> Optional[CardRecord]:
        if self._legacy:
            row = self.conn.execute("SELECT * FROM cards WHERE card_id=?", (card_id,)).fetchone()
            return _row_to_card(row) if row else None
        lib = self.card_library(card_id)
        if lib and lib in self.lib_conns:
            row = self.lib_conns[lib].execute(
                "SELECT * FROM cards WHERE card_id=?", (card_id,)
            ).fetchone()
            if row:
                return _row_to_card(row)
        # 路由表缺失时兜底扫描
        for lib in _CARD_LIBRARIES:
            row = self.lib_conns[lib].execute(
                "SELECT * FROM cards WHERE card_id=?", (card_id,)
            ).fetchone()
            if row:
                return _row_to_card(row)
        return None

    def get_cards_by_ids(self, card_ids: list[str],
                         chunk_size: int = 500) -> dict[str, CardRecord]:
        """批量取卡（一次 IN 查询，按 SQLite 参数上限分块），消除检索阶段的 N+1。

        缺失 id 自动跳过；三库都扫，避免 card_locations 路由缺失时漏卡。
        返回 dict[card_id, CardRecord]。
        """
        ids = [c for c in dict.fromkeys(card_ids or []) if c]
        out: dict[str, CardRecord] = {}
        if not ids:
            return out
        chunk = max(1, int(chunk_size))
        if self._legacy:
            conns = [self.conn]
        else:
            conns = [self.lib_conns[lib] for lib in _CARD_LIBRARIES]
        for conn in conns:
            for i in range(0, len(ids), chunk):
                part = ids[i:i + chunk]
                ph = ",".join("?" for _ in part)
                for row in conn.execute(
                    f"SELECT * FROM cards WHERE card_id IN ({ph})", part
                ).fetchall():
                    card = _row_to_card(row)
                    out[card.card_id] = card
                if len(out) == len(ids):
                    return out
        return out

    def list_cards_by_contributor(
        self,
        contributor_id: str,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        library: Optional[str] = None,
        limit: int = 500,
    ) -> list[CardRecord]:
        """按贡献人 + 贡献日期反查卡片（经历回顾的贡献卡链路）。

        library=None 时跨三库合并；legacy 单库只查一次。按 contributed_date 降序、card_id 去重。
        """
        if not contributor_id:
            return []
        if self._legacy:
            libs = [LIBRARY_SHARED]
        else:
            libs = [library] if library else list(_CARD_LIBRARIES)
        sql = "SELECT * FROM cards WHERE contributor_id=?"
        params: list = [contributor_id]
        if date_from:
            sql += " AND contributed_date>=?"; params.append(date_from)
        if date_to:
            sql += " AND contributed_date<=?"; params.append(date_to)
        sql += " ORDER BY contributed_date DESC LIMIT ?"
        params.append(limit)
        seen: set[str] = set()
        results: list[CardRecord] = []
        for lib in libs:
            for row in self._card_conn(lib).execute(sql, params).fetchall():
                card = _row_to_card(row)
                if card.card_id in seen:
                    continue
                seen.add(card.card_id)
                results.append(card)
        results.sort(key=lambda c: c.contributed_date or "", reverse=True)
        return results[:limit]

    def list_cards_by_project(
        self,
        project_id: str,
        library: Optional[str] = None,
        limit: int = 500,
    ) -> list[CardRecord]:
        """按所属项目反查项目经验卡（团队项目经验链路）。"""
        if not project_id:
            return []
        if self._legacy:
            libs = [LIBRARY_SHARED]
        else:
            libs = [library] if library else list(_CARD_LIBRARIES)
        seen: set[str] = set()
        results: list[CardRecord] = []
        for lib in libs:
            rows = self._card_conn(lib).execute(
                "SELECT * FROM cards WHERE project_id=? ORDER BY created_at DESC LIMIT ?",
                (project_id, limit),
            ).fetchall()
            for row in rows:
                card = _row_to_card(row)
                if card.card_id in seen:
                    continue
                # 转公开产生的副本不是新的个人贡献，避免贡献卡重复计数
                if (getattr(card, "source_type", "") or "") == "promoted":
                    continue
                seen.add(card.card_id)
                results.append(card)
        results.sort(key=lambda c: c.created_at, reverse=True)
        return results[:limit]

    def list_cards(self, limit: int = 100, offset: int = 0,
                   library: Optional[str] = None,
                   domain: Optional[str] = None,
                   category: Optional[str] = None) -> list[CardRecord]:
        """列出卡片。library=None 跨三库合并；可按 domain / category 过滤。"""
        results: list[CardRecord] = []
        # legacy 单库模式：所有 library 指向同一 conn，只查一次，避免重复
        if self._legacy:
            libs = [library or LIBRARY_SHARED]
        else:
            libs = [library] if library else list(_CARD_LIBRARIES)
        for lib in libs:
            conn = self._card_conn(lib)
            sql = "SELECT * FROM cards WHERE 1=1"
            params: list = []
            if domain:
                sql += " AND domain=?"
                params.append(domain)
            if category:
                sql += " AND category=?"
                params.append(category)
            sql += " ORDER BY created_at DESC LIMIT ? OFFSET ?"
            params.extend([limit, offset])
            for row in conn.execute(sql, params).fetchall():
                results.append(_row_to_card(row))
        results.sort(key=lambda c: c.created_at, reverse=True)
        return results[:limit]

    def card_count(self, library: Optional[str] = None) -> int:
        if self._legacy or library:
            return self._card_conn(library or LIBRARY_SHARED).execute(
                "SELECT COUNT(*) FROM cards"
            ).fetchone()[0]
        total = 0
        for lib in _CARD_LIBRARIES:
            total += self.lib_conns[lib].execute("SELECT COUNT(*) FROM cards").fetchone()[0]
        return total

    # ---------------------------------------------------------- dedup_index (meta)
    def record_item(self, item: TextItem, result: DedupResult,
                    commit: bool = True) -> None:
        """登记一条处理过的条目及其聚类结果（meta 库，跨库共享）。"""
        self.meta.execute(
            """INSERT OR REPLACE INTO dedup_index
               (item_id, text, normalized_hash, problem_cluster_id, solution_cluster_id,
                source_domain, source_url, decision, created_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (item.item_id, item.text, _exact_hash(item.text),
             result.problem_cluster_id, result.solution_cluster_id,
             _main_domain(item.source_url), item.source_url, result.decision.value, time.time()),
        )
        if commit:
            self.meta.commit()

    def dedup_corpus(self) -> list[TextItem]:
        """返回全部历史条目（含聚类标签），供 dedup_resolve 跨批次比对。"""
        rows = self.meta.execute(
            "SELECT item_id, text, source_url FROM dedup_index ORDER BY created_at"
        ).fetchall()
        return [TextItem(item_id=r["item_id"], text=r["text"], source_url=r["source_url"]) for r in rows]

    def item_count(self) -> int:
        return self.meta.execute("SELECT COUNT(*) FROM dedup_index").fetchone()[0]

    # --------------------------------------------------------------- cache (meta)
    def cache_get(self, normalized_hash: str) -> Optional[str]:
        row = self.meta.execute(
            "SELECT card_id FROM cache WHERE normalized_hash=?", (normalized_hash,)
        ).fetchone()
        return row["card_id"] if row else None

    def cache_set(self, normalized_hash: str, card_id: str, commit: bool = True) -> None:
        self.meta.execute(
            "INSERT OR REPLACE INTO cache (normalized_hash, card_id, created_at) VALUES (?,?,?)",
            (normalized_hash, card_id, time.time()),
        )
        if commit:
            self.meta.commit()

    # ---------------------------------------------------------- embeddings (meta)
    def embedding_set(self, card_id: str, vec: list[float],
                      library: str = LIBRARY_SHARED,
                      domain: str = "", category: str = "",
                      commit: bool = True) -> None:
        """存储卡片语义向量（float32 BLOB，幂等覆盖）。向量应已归一化。"""
        if not vec:
            return
        blob = array.array("f", vec).tobytes()
        self.meta.execute(
            """INSERT OR REPLACE INTO embeddings
               (card_id, library, domain, category, dim, vec, created_at)
               VALUES (?,?,?,?,?,?,?)""",
            (card_id, library, domain, category, len(vec), blob, time.time()),
        )
        if commit:
            self.meta.commit()
        _touch_read_model()

    def embedding_get(self, card_id: str) -> Optional[list[float]]:
        row = self.meta.execute(
            "SELECT vec FROM embeddings WHERE card_id=?", (card_id,)
        ).fetchone()
        if not row or not row["vec"]:
            return None
        a = array.array("f")
        a.frombytes(row["vec"])
        return a.tolist()

    def embedding_knn(self, query_vec: list[float], k: int = 5,
                      library: Optional[str] = None,
                      domain: Optional[str] = None,
                      category: Optional[str] = None) -> list[tuple[str, float]]:
        """暴力余弦近邻（向量已归一化 → 点积即余弦）。返回 [(card_id, sim)] 降序 top-k。"""
        if not query_vec:
            return []
        sql = "SELECT card_id, vec FROM embeddings WHERE 1=1"
        params: list = []
        if library:
            sql += " AND library=?"; params.append(library)
        if domain:
            sql += " AND domain=?"; params.append(domain)
        if category:
            sql += " AND category=?"; params.append(category)
        qv = array.array("f", query_vec)
        scored: list[tuple[str, float]] = []
        for row in self.meta.execute(sql, params).fetchall():
            blob = row["vec"]
            if not blob:
                continue
            a = array.array("f")
            a.frombytes(blob)
            if len(a) != len(qv):
                continue
            sim = 0.0
            for i in range(len(qv)):
                sim += qv[i] * a[i]
            scored.append((row["card_id"], sim))
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored[:k]

    def embedding_count(self) -> int:
        return self.meta.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0]

    # ----------------------------------------------------------- 质量字段 / 反馈
    def _library_of(self, card_id: str) -> str:
        row = self.meta.execute(
            "SELECT library FROM card_locations WHERE card_id=?", (card_id,)).fetchone()
        return row["library"] if row else LIBRARY_SHARED

    def update_card_fields(self, card_id: str, fields: dict,
                           library: Optional[str] = None) -> None:
        """通用卡片字段更新（refine 回填 / 置信重算写回用）。fields={列:值}。"""
        if not fields:
            return
        lib = library or self._library_of(card_id)
        conn = self._card_conn(lib)
        sets = ", ".join(f"{k}=?" for k in fields)
        conn.execute(f"UPDATE cards SET {sets} WHERE card_id=?",
                     (*fields.values(), card_id))
        conn.commit()
        _touch_read_model()

    def update_card_quality(self, card_id: str, fields: dict,
                            library: Optional[str] = None) -> None:
        """质量字段批量更新（confidence 模块 apply_feedback 写回）。"""
        self.update_card_fields(card_id, fields, library)

    # -- 反馈事件流（meta，全局）--
    def record_feedback_event(self, card_id: str, ftype: str,
                              scene: str = "", user_id: str = "") -> None:
        self.meta.execute(
            "INSERT INTO quality_events (card_id, ftype, scene, user_id, created_at)"
            " VALUES (?,?,?,?,?)",
            (card_id, ftype, scene, user_id, time.time()),
        )
        self.meta.commit()

    def is_feedback_duplicate(self, card_id: str, ftype: str,
                              scene: str = "", user_id: str = "",
                              window_sec: int = 86400) -> bool:
        """防刷：同一 (card, ftype, scene, user) 在窗口期内已存在则视为重复。"""
        cutoff = time.time() - window_sec
        row = self.meta.execute(
            "SELECT 1 FROM quality_events WHERE card_id=? AND ftype=? AND scene=?"
            " AND user_id=? AND created_at>=? LIMIT 1",
            (card_id, ftype, scene, user_id, cutoff),
        ).fetchone()
        return row is not None

    # -- 同簇 refine 单次标记（meta，全局）：保证一个问题簇只调一次 LLM --
    def is_cluster_refined(self, problem_cluster_id: str) -> bool:
        """仅 status='done' 视为已回填；skipped/failed 允许配置 key 后重试。"""
        row = self.meta.execute(
            "SELECT 1 FROM refined_clusters WHERE problem_cluster_id=? AND status='done'",
            (problem_cluster_id,)).fetchone()
        return row is not None

    def mark_cluster_refined(self, problem_cluster_id: str, status: str = "done",
                             card_id: str = "") -> None:
        self.meta.execute(
            "INSERT OR REPLACE INTO refined_clusters"
            " (problem_cluster_id, status, card_id, created_at) VALUES (?,?,?,?)",
            (problem_cluster_id, status, card_id, time.time()),
        )
        self.meta.commit()

    def get_cluster_cards(self, problem_cluster_id: str,
                          library: str = LIBRARY_SHARED) -> list[CardRecord]:
        conn = self._card_conn(library)
        rows = conn.execute(
            "SELECT * FROM cards WHERE problem_cluster_id=?", (problem_cluster_id,)
        ).fetchall()
        return [_row_to_card(r) for r in rows]

    def count_problem_cluster(self, problem_cluster_id: str) -> int:
        """跨三库统计同题簇卡片数（含 pending/published），用于新卡佐证因子。"""
        if not problem_cluster_id:
            return 0
        total = 0
        for lib in (LIBRARY_PERSONAL, LIBRARY_SHARED, LIBRARY_TEAM):
            try:
                row = self._card_conn(lib).execute(
                    "SELECT COUNT(1) FROM cards WHERE problem_cluster_id=?",
                    (problem_cluster_id,),
                ).fetchone()
                total += int(row[0] or 0)
            except Exception:
                continue
        return total

    def count_category(self, category: str, domain: Optional[str] = None) -> int:
        """跨三库统计同域同类的卡片数，用于新卡「领域密度」弱佐证。"""
        if not category:
            return 0
        sql = "SELECT COUNT(1) FROM cards WHERE category=?"
        params: list = [category]
        if domain:
            sql += " AND domain=?"
            params.append(domain)
        total = 0
        for lib in (LIBRARY_PERSONAL, LIBRARY_SHARED, LIBRARY_TEAM):
            try:
                row = self._card_conn(lib).execute(sql, params).fetchone()
                total += int(row[0] or 0)
            except Exception:
                continue
        return total

    # --------------------------------------------------------------- seeds (meta)
    def seeds_all(self) -> dict[str, float]:
        rows = self.meta.execute("SELECT item_id, label FROM seeds").fetchall()
        return {r["item_id"]: r["label"] for r in rows}

    def seed_set(self, item_id: str, label: float, source: str = "rule",
                 commit: bool = True) -> None:
        self.meta.execute(
            "INSERT OR REPLACE INTO seeds (item_id, label, source, created_at) VALUES (?,?,?,?)",
            (item_id, label, source, time.time()),
        )
        if commit:
            self.meta.commit()

    def items_with_labels(self) -> list[TextItem]:
        """返回带种子标签的全部条目（供 graph_propagate 建图传播）。"""
        seeds = self.seeds_all()
        items = self.dedup_corpus()
        for it in items:
            it.label = seeds.get(it.item_id)
        return items


def _row_to_card(row: sqlite3.Row) -> CardRecord:
    cols = set(row.keys())

    def g(key: str, default=None):
        # 容错：旧库缺新列（迁移前）时回退默认值，避免 KeyError
        return row[key] if key in cols else default

    return CardRecord(
        card_id=g("card_id", ""),
        doc_id=g("doc_id") or "",
        question=g("question") or "",
        solution=g("solution") or "",
        key_points=json.loads(g("key_points") or "[]"),
        source_url=g("source_url") or "",
        source_name=g("source_name") or "",
        source_type=g("source_type") or "",
        contributor_id=g("contributor_id") or "",
        contributed_date=g("contributed_date") or "",
        origin_report_id=g("origin_report_id") or "",
        project_id=g("project_id") or "",
        assets=json.loads(g("assets") or "[]"),
        tags=json.loads(g("tags") or "[]"),
        accepted=bool(g("accepted")) if g("accepted") is not None else None,
        answer_score=g("answer_score"),
        quality_score=g("quality_score") or 0.0,
        problem_cluster_id=g("problem_cluster_id") or "",
        solution_cluster_id=g("solution_cluster_id") or "",
        normalized_hash=g("normalized_hash") or "",
        status=g("status") or "published",
        domain=g("domain") or "it",
        category=g("category") or "其他",
        category_method=g("category_method") or "default",
        classification=g("classification") or "L1",
        authority_level=g("authority_level") or "L3",
        confidence=g("confidence") or 0.0,
        posterior_mean=g("posterior_mean") or 0.0,
        posterior_var=g("posterior_var") or 0.0,
        alpha=g("alpha") or 0.0,
        beta=g("beta") or 0.0,
        solved=g("solved") or 0,
        unsolved=g("unsolved") or 0,
        verify_count=g("verify_count") or 0,
        last_verified_at=g("last_verified_at") or 0.0,
        visibility=g("visibility") or "public",
        disputed=bool(g("disputed")) if g("disputed") is not None else False,
        corroboration_factor=g("corroboration_factor") or 1.0,
        propagate_zone=g("propagate_zone") or "",
        decision_chain=g("decision_chain") or "[]",
        critic_defects=g("critic_defects") or "[]",
        mask_verified=g("mask_verified") or "",
        mask_quality=g("mask_quality") or 0.0,
        created_at=g("created_at") or 0.0,
        updated_at=g("updated_at") or 0.0,
    )


# ----------------------------------------------------------- 模块级单例访问
_store: Optional[KnowledgeStore] = None


def get_store(db_path: str | Path | None = None) -> KnowledgeStore:
    """获取默认存储单例（首次调用时初始化 / 触发迁移）。"""
    global _store
    if _store is None or db_path is not None:
        _store = KnowledgeStore(db_path)
    return _store

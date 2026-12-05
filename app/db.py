"""SQLite 连接与表结构。

设计要点：
- photos 保存照片明细（编号/路段/点位/两版预测/初审标签/现行标签）。
  其中 initial_label 始终是“现行初审版号”对应的初审值（补发受理后更新为
  最新版）；导入时保存的第 0 版初审值原样保存在 initial_label_values。
- batch_initial_versions / initial_label_values 记录每个导入批次的初审版号：
  原批为第 0 版，承包方每次补发受理后版号 +1，并留存该版全批照片的初审值。
- point_summary 是“按点归并”后的已提交快照：导入时全量重算涉及点，
  改标 / 补发初审时只重算被涉及的点；统计接口只读这张表，不重扫照片明细。
- 所有写操作在单个显式事务内完成，失败整体回滚，标签与统计保持照旧。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from .config import DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS app_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS batches (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_no    TEXT,                            -- 导入批号（可由导入请求指定；缺省 B000001 形式）
    name        TEXT NOT NULL,
    photo_count INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
-- 注意：ux_batches_batch_no 在 migrate_db() 中创建（旧库需先 ALTER 补列）

CREATE TABLE IF NOT EXISTS photos (
    photo_code     TEXT PRIMARY KEY,                 -- 照片编号
    batch_id       INTEGER NOT NULL REFERENCES batches(id),
    segment        TEXT NOT NULL,                    -- 路段
    point_id       TEXT NOT NULL,                     -- 巡检点位
    old_pred       TEXT NOT NULL CHECK (old_pred IN ('crack','no_crack','missing')),
    new_pred       TEXT NOT NULL CHECK (new_pred IN ('crack','no_crack','missing')),
    initial_label  TEXT NOT NULL CHECK (initial_label IN ('crack','no_crack','missing')),
    current_label  TEXT NOT NULL CHECK (current_label IN ('crack','no_crack','missing')),
    created_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_photos_segment_point
    ON photos(segment, point_id);

CREATE TABLE IF NOT EXISTS label_edit_batches (
    edit_batch_id TEXT PRIMARY KEY,
    action        TEXT NOT NULL CHECK (action IN ('correct','withdraw')),
    note          TEXT,
    item_count    INTEGER NOT NULL,
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS label_edits (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    edit_batch_id  TEXT NOT NULL REFERENCES label_edit_batches(edit_batch_id),
    photo_code     TEXT NOT NULL REFERENCES photos(photo_code),
    action         TEXT NOT NULL CHECK (action IN ('correct','withdraw')),
    new_label      TEXT CHECK (new_label IS NULL OR new_label IN ('crack','no_crack','missing')),
    label_before   TEXT NOT NULL,
    label_after    TEXT NOT NULL,
    created_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_label_edits_photo ON label_edits(photo_code);
CREATE INDEX IF NOT EXISTS idx_label_edits_batch ON label_edits(edit_batch_id);

-- 批次初审版号：原批导入记为 version=0；承包方每次补发（受理成功）+1。
-- 乐观并发：补发请求必须携带“所见版号” base_revision，与现行版号一致才受理。
CREATE TABLE IF NOT EXISTS batch_initial_versions (
    batch_id    INTEGER NOT NULL REFERENCES batches(id),
    version     INTEGER NOT NULL CHECK (version >= 0),  -- 0 = 导入初版
    source      TEXT NOT NULL CHECK (source IN ('import','reissue')),
    note        TEXT,
    item_count  INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (batch_id, version)
);

-- 每个初审版号下、该批全部照片的初审标签快照。
-- version=0 即“导入时保存的初审值”，补发后也原样留存，不被覆盖。
CREATE TABLE IF NOT EXISTS initial_label_values (
    batch_id   INTEGER NOT NULL REFERENCES batches(id),
    version    INTEGER NOT NULL,
    photo_code TEXT NOT NULL REFERENCES photos(photo_code),
    label      TEXT NOT NULL CHECK (label IN ('crack','no_crack','missing')),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (batch_id, version, photo_code)
);

CREATE INDEX IF NOT EXISTS idx_initial_values_photo
    ON initial_label_values(photo_code);

-- 点级归并快照：四项分别对应 旧预测/新预测/初审标签/现行标签
CREATE TABLE IF NOT EXISTS point_summary (
    segment         TEXT NOT NULL,
    point_id        TEXT NOT NULL,
    photo_count     INTEGER NOT NULL,
    old_merged      TEXT NOT NULL CHECK (old_merged IN ('crack','no_crack','unknown')),
    new_merged      TEXT NOT NULL CHECK (new_merged IN ('crack','no_crack','unknown')),
    initial_merged  TEXT NOT NULL CHECK (initial_merged IN ('crack','no_crack','unknown')),
    current_merged  TEXT NOT NULL CHECK (current_merged IN ('crack','no_crack','unknown')),
    rev             INTEGER NOT NULL DEFAULT 1,      -- 该点归并快照版本，每次重算 +1
    updated_at      TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (segment, point_id)
);

CREATE INDEX IF NOT EXISTS idx_point_summary_segment ON point_summary(segment);
"""


def db_path() -> Path:
    p = Path(DB_PATH)
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def connect() -> sqlite3.Connection:
    # isolation_level=None：交给我们显式管理 BEGIN/COMMIT/ROLLBACK
    # check_same_thread=False：FastAPI 在线程池里运行同步端点，依赖的创建与
    # 生成器 teardown（conn.close）可能落在 anyio 线程池的不同工作线程上；
    # 每个连接仅属于单个请求、请求结束后才关闭，不存在跨线程并发使用。
    conn = sqlite3.connect(
        str(db_path()), isolation_level=None, timeout=30, check_same_thread=False
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def migrate_db(conn: sqlite3.Connection) -> None:
    """对旧版本数据库做轻量迁移与第 0 版回填（幂等）。"""
    # 旧库的 batches 没有 batch_no 列：补上并按 id 生成默认导入批号
    if "batch_no" not in _table_columns(conn, "batches"):
        conn.execute("ALTER TABLE batches ADD COLUMN batch_no TEXT")
    conn.execute(
        "UPDATE batches SET batch_no = 'B' || printf('%06d', id) "
        "WHERE batch_no IS NULL OR trim(batch_no) = ''"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_batches_batch_no ON batches(batch_no)"
    )

    # 旧库（只有导入、没有补发功能）：为每个批次补记第 0 版初审版号与全量初审值
    conn.execute(
        """
        INSERT INTO batch_initial_versions(batch_id, version, source, note,
                                           item_count, created_at)
        SELECT b.id, 0, 'import', b.name, b.photo_count, b.created_at
          FROM batches b
         WHERE NOT EXISTS (
                   SELECT 1 FROM batch_initial_versions v
                    WHERE v.batch_id = b.id AND v.version = 0)
        """
    )
    conn.execute(
        """
        INSERT INTO initial_label_values(batch_id, version, photo_code, label, created_at)
        SELECT p.batch_id, 0, p.photo_code, p.initial_label, p.created_at
          FROM photos p
         WHERE NOT EXISTS (
                   SELECT 1 FROM initial_label_values v
                    WHERE v.batch_id = p.batch_id
                      AND v.version = 0
                      AND v.photo_code = p.photo_code)
        """
    )


def init_db(conn: sqlite3.Connection | None = None) -> None:
    own = conn is None
    conn = conn or connect()
    try:
        conn.executescript(SCHEMA)
        conn.execute(
            "INSERT INTO app_meta(key, value) VALUES('data_version','0') "
            "ON CONFLICT(key) DO NOTHING"
        )
        migrate_db(conn)
    finally:
        if own:
            conn.close()


def get_db():
    """FastAPI 依赖：每请求一个连接。"""
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()

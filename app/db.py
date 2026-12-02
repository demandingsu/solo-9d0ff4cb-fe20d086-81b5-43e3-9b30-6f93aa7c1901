"""SQLite 持久层：展厅、门（连着哪两个厅）、开关门记录、查空记录、补登单，
以及维修工单验收（批次 / 工单 / 轮次凭据）。

设计要点
--------
1. 每张事件表都有自增主键 ``id``（数据库内的行序），另有全局登记序号
   ``reg_seq``：开关门记录与查空记录共用一条单调序列，因此“同一实际时刻”
   的事件可以严格按登记顺序排列。
2. ``occurred_us`` 是事件的**实际发生时刻**（UTC 微秒），补登的历史事件
   即使刚刚才录入，也会回到它真实发生的时间位置参与回放。
3. 只有 ``door_events`` 中的行是“已生效的门记录”；``backfills`` 里
   ``pending`` 的补登单尚未写入门记录，不参与判定。
4. 验收只增不改：``work_orders`` / ``acceptance_rounds`` 在整批配齐时
   一次性写入（单事务），``acceptance_rounds`` 上
   ``open_event_id`` / ``close_event_id`` 的 UNIQUE 约束保证
   “每条记录只能用一次”；验收后不再回改，补登新记录不影响已存凭据。
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Optional

from .timeutil import iso_from_us, now_us

#: 数据库文件路径：容器内由 Compose 注入 ``MUSEUM_DB=/data/museum.db``；
#: 本地直接运行时默认落在当前目录的 ``museum_patrol.db``。
DB_PATH = os.environ.get("MUSEUM_DB", "museum_patrol.db")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS app_meta (
    key   TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS halls (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    code       TEXT NOT NULL UNIQUE,          -- 展厅业务编码，如 A / H1
    name       TEXT NOT NULL,                -- 展厅名称
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS doors (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    code       TEXT NOT NULL UNIQUE,         -- 门业务编码，如 D1
    name       TEXT,
    hall_a_id  INTEGER NOT NULL REFERENCES halls(id),
    hall_b_id  INTEGER NOT NULL REFERENCES halls(id),
    created_at TEXT NOT NULL,
    CHECK (hall_a_id <> hall_b_id)
);

-- 开关门记录（已生效的门记录）。action: open=开门 / close=关门。
CREATE TABLE IF NOT EXISTS door_events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    reg_seq       INTEGER NOT NULL UNIQUE,   -- 全局登记顺序（与查空记录共用）
    door_id       INTEGER NOT NULL REFERENCES doors(id),
    action        TEXT NOT NULL CHECK (action IN ('open', 'close')),
    occurred_at   TEXT NOT NULL,             -- 实际时刻 ISO-8601
    occurred_us   INTEGER NOT NULL,          -- 实际时刻排序键（UTC 微秒）
    source        TEXT NOT NULL DEFAULT 'live'
                  CHECK (source IN ('live', 'backfill')),
    backfill_id   INTEGER REFERENCES backfills(id),
    actor         TEXT,                      -- 上报人
    note          TEXT,
    created_at    TEXT NOT NULL
);

-- 查空记录（巡查员报“查空”）。
CREATE TABLE IF NOT EXISTS check_records (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    reg_seq       INTEGER NOT NULL UNIQUE,   -- 全局登记顺序
    hall_id       INTEGER NOT NULL REFERENCES halls(id),
    occurred_at   TEXT NOT NULL,
    occurred_us   INTEGER NOT NULL,
    inspector     TEXT,                       -- 巡查员
    note          TEXT,
    created_at    TEXT NOT NULL
);

-- 漏报开关门的补登单（两阶段：pending -> applied / rejected / cancelled）。
CREATE TABLE IF NOT EXISTS backfills (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    door_id           INTEGER NOT NULL REFERENCES doors(id),
    action            TEXT NOT NULL CHECK (action IN ('open', 'close')),
    occurred_at       TEXT NOT NULL,
    occurred_us       INTEGER NOT NULL,
    actor             TEXT,
    note              TEXT,
    status            TEXT NOT NULL DEFAULT 'pending'
                      CHECK (status IN ('pending', 'applied', 'rejected', 'cancelled')),
    reason            TEXT,                   -- 失败原因 / 处理说明
    applied_event_id  INTEGER REFERENCES door_events(id),
    created_at        TEXT NOT NULL,
    processed_at      TEXT
);

-- 维修工单验收批次（整批原子：要么整批验收，要么整批退回、一行不写）。
CREATE TABLE IF NOT EXISTS acceptance_batches (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    order_count INTEGER NOT NULL,
    actor       TEXT,                          -- 验收领班
    note        TEXT,
    created_at  TEXT NOT NULL
);

-- 已验收的维修工单。order_no 全库唯一；验收后以存单时配定的凭据为准，
-- 之后的补登不改单、不释放记录。
CREATE TABLE IF NOT EXISTS work_orders (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    order_no         TEXT NOT NULL UNIQUE,      -- 工单号
    door_id          INTEGER NOT NULL REFERENCES doors(id),
    window_start     TEXT NOT NULL,             -- 试门时段起（含）
    window_end       TEXT NOT NULL,             -- 试门时段止（含）
    window_start_us  INTEGER NOT NULL,
    window_end_us    INTEGER NOT NULL,
    rounds_required  INTEGER NOT NULL CHECK (rounds_required >= 1),
    rounds_assigned  INTEGER NOT NULL,          -- 验收时实际配到的轮数（=所需轮数）
    batch_id         INTEGER NOT NULL REFERENCES acceptance_batches(id),
    actor            TEXT,
    note             TEXT,
    created_at       TEXT NOT NULL
);

-- 验收凭据：每轮用到的开门/关门记录。两个 UNIQUE 约束在数据库层面
-- 落实“每条记录只能用一次”。
CREATE TABLE IF NOT EXISTS acceptance_rounds (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id       INTEGER NOT NULL REFERENCES work_orders(id),
    round_no       INTEGER NOT NULL,            -- 单内第几轮（1 起）
    open_event_id  INTEGER NOT NULL UNIQUE REFERENCES door_events(id),
    close_event_id INTEGER NOT NULL UNIQUE REFERENCES door_events(id),
    UNIQUE(order_id, round_no)
);

CREATE INDEX IF NOT EXISTS idx_door_events_door_time
    ON door_events(door_id, occurred_us, reg_seq);
CREATE INDEX IF NOT EXISTS idx_checks_hall_time
    ON check_records(hall_id, occurred_us, reg_seq);
CREATE INDEX IF NOT EXISTS idx_backfills_status ON backfills(status);
CREATE INDEX IF NOT EXISTS idx_acceptance_rounds_order
    ON acceptance_rounds(order_id);
"""

#: 演示用初始拓扑：一条 4 厅链 + 一个 2 厅连通块，共 6 厅 4 门。
SEED_HALLS = [
    ("A", "一号展厅 · 青铜馆"),
    ("B", "二号展厅 · 陶瓷馆"),
    ("C", "三号展厅 · 书画馆"),
    ("D", "四号展厅 · 玉器馆"),
    ("E", "五号展厅 · 临展一厅"),
    ("F", "六号展厅 · 临展二厅"),
]

#: (门编码, 门名称, 厅A编码, 厅B编码)
SEED_DOORS = [
    ("D1", "1号门（A-B）", "A", "B"),
    ("D2", "2号门（B-C）", "B", "C"),
    ("D3", "3号门（C-D）", "C", "D"),
    ("D4", "4号门（E-F）", "E", "F"),
]


def connect(db_path: Optional[str] = None) -> sqlite3.Connection:
    """打开一个 SQLite 连接（Row 工厂、外键开启、忙等待）。

    ``check_same_thread=False``：FastAPI 的依赖注入与同步端点可能运行在
    线程池的不同线程，连接按请求创建、随请求关闭，不跨请求共享，
    因此关闭线程检查是安全的（这也是并发下“门岗上报照常入账”的前提）。
    """
    path = db_path or DB_PATH
    # 内存库 / 相对路径 / 绝对路径都支持；确保父目录存在。
    if path != ":memory:":
        Path(path).resolve().parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_SQL)
    conn.execute(
        "INSERT INTO app_meta(key, value) VALUES ('reg_seq', 0) "
        "ON CONFLICT(key) DO NOTHING"
    )
    conn.commit()


def next_reg_seq(conn: sqlite3.Connection) -> int:
    """分配全局登记序号（开关门与查空记录共用）。"""
    conn.execute("UPDATE app_meta SET value = value + 1 WHERE key = 'reg_seq'")
    row = conn.execute("SELECT value FROM app_meta WHERE key = 'reg_seq'").fetchone()
    return int(row["value"])


def seed_demo(conn: sqlite3.Connection) -> None:
    """写入演示拓扑（仅在展厅表为空时）。初始没有任何开关门 / 查空记录：
    各厅待查、门全关。"""
    existing = conn.execute("SELECT COUNT(*) AS n FROM halls").fetchone()["n"]
    if existing:
        return
    ts = iso_from_us(now_us())
    hall_code_to_id: dict[str, int] = {}
    for code, name in SEED_HALLS:
        cur = conn.execute(
            "INSERT INTO halls(code, name, created_at) VALUES (?, ?, ?)",
            (code, name, ts),
        )
        hall_code_to_id[code] = int(cur.lastrowid)
    for code, name, a, b in SEED_DOORS:
        conn.execute(
            "INSERT INTO doors(code, name, hall_a_id, hall_b_id, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (code, name, hall_code_to_id[a], hall_code_to_id[b], ts),
        )
    conn.commit()


def init_db(db_path: Optional[str] = None, seed: bool = True) -> None:
    """建表并（可选）播种演示数据。幂等。"""
    conn = connect(db_path)
    try:
        create_schema(conn)
        if seed:
            seed_demo(conn)
    finally:
        conn.close()


def reset_all(conn: sqlite3.Connection, seed: bool = True) -> None:
    """清空全部业务数据并重建表（演示 / 反复实测用）。

    ``door_events.backfill_id`` 与 ``backfills.applied_event_id`` 构成循环
    外键：开启外键时 DROP 任一张都会因另一张的引用行而失败，因此先临时
    关闭外键检查再整批 DROP（SQLite 在开启外键时 DROP 父表会先隐式清空
    其行，子表引用行会触发约束）。DROP 顺序按外键依赖从子到父排列。
    """
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.executescript(
        """
        DROP TABLE IF EXISTS acceptance_rounds;
        DROP TABLE IF EXISTS work_orders;
        DROP TABLE IF EXISTS acceptance_batches;
        DROP TABLE IF EXISTS door_events;
        DROP TABLE IF EXISTS backfills;
        DROP TABLE IF EXISTS check_records;
        DROP TABLE IF EXISTS doors;
        DROP TABLE IF EXISTS halls;
        DROP TABLE IF EXISTS app_meta;
        """
    )
    conn.execute("PRAGMA foreign_keys = ON")
    create_schema(conn)
    if seed:
        seed_demo(conn)

"""SQLite 存储：坐标、库存、订单、权限、报告数据全放一个库。"""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS items(
  id TEXT PRIMARY KEY,
  zh TEXT NOT NULL,
  stack INTEGER NOT NULL DEFAULT 64
);

CREATE TABLE IF NOT EXISTS containers(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  dim TEXT NOT NULL DEFAULT 'overworld',
  x INTEGER NOT NULL, y INTEGER NOT NULL, z INTEGER NOT NULL,
  kind TEXT NOT NULL DEFAULT 'chest',
  status TEXT NOT NULL DEFAULT 'candidate',
  source TEXT NOT NULL DEFAULT 'auto',
  region TEXT NOT NULL DEFAULT '',
  label TEXT NOT NULL DEFAULT '',
  note TEXT NOT NULL DEFAULT '',
  signature TEXT NOT NULL DEFAULT '',
  top_item TEXT NOT NULL DEFAULT '',
  misc_count INTEGER NOT NULL DEFAULT 0,
  scanned_at REAL NOT NULL DEFAULT 0,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  UNIQUE(dim, x, y, z)
);

CREATE TABLE IF NOT EXISTS container_items(
  container_id INTEGER NOT NULL,
  slot INTEGER NOT NULL,
  item_id TEXT NOT NULL,
  count INTEGER NOT NULL,
  is_misc INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(container_id, slot)
);

CREATE TABLE IF NOT EXISTS daily_stats(
  day TEXT NOT NULL,
  item_id TEXT NOT NULL,
  qty INTEGER NOT NULL DEFAULT 0,
  containers INTEGER NOT NULL DEFAULT 0,
  full_containers INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(day, item_id)
);

CREATE TABLE IF NOT EXISTS usage_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  day TEXT NOT NULL,
  player TEXT NOT NULL,
  item_id TEXT NOT NULL,
  qty INTEGER NOT NULL,
  action TEXT NOT NULL DEFAULT 'take',
  order_id INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS orders(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  player TEXT NOT NULL,
  item_id TEXT NOT NULL,
  qty INTEGER NOT NULL,
  filled INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS sessions(
  player TEXT PRIMARY KEY,
  state TEXT NOT NULL,
  data TEXT NOT NULL,
  updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS users(
  name TEXT PRIMARY KEY,
  role TEXT NOT NULL,
  added_by TEXT NOT NULL DEFAULT '',
  added_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS limits(
  player TEXT NOT NULL,
  item_id TEXT NOT NULL,
  max_qty INTEGER NOT NULL,
  PRIMARY KEY(player, item_id)
);

CREATE TABLE IF NOT EXISTS notices(
  day TEXT NOT NULL,
  item_id TEXT NOT NULL,
  missing INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(day, item_id)
);

CREATE TABLE IF NOT EXISTS scan_runs(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  started REAL NOT NULL,
  finished REAL NOT NULL DEFAULT 0,
  trigger TEXT NOT NULL DEFAULT '',
  scanned INTEGER NOT NULL DEFAULT 0,
  changed INTEGER NOT NULL DEFAULT 0,
  note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS pending_items(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  item_id TEXT NOT NULL,
  qty INTEGER NOT NULL,
  reason TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_items_container ON container_items(container_id);
CREATE INDEX IF NOT EXISTS idx_items_item ON container_items(item_id);
CREATE INDEX IF NOT EXISTS idx_usage_day ON usage_log(day);
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);
"""


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with self.lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.executescript(SCHEMA)
            self.conn.commit()

    # --- 基础查询 -------------------------------------------------------
    def q(self, sql: str, *args):
        with self.lock:
            return self.conn.execute(sql, args).fetchall()

    def q1(self, sql: str, *args):
        rows = self.q(sql, *args)
        return rows[0] if rows else None

    def scalar(self, sql: str, *args):
        r = self.q1(sql, *args)
        return None if r is None else r[0]

    def x(self, sql: str, *args) -> int:
        with self.lock:
            cur = self.conn.execute(sql, args)
            self.conn.commit()
            return cur.lastrowid

    def many(self, sql: str, seq) -> None:
        with self.lock:
            self.conn.executemany(sql, seq)
            self.conn.commit()

    def xr(self, sql: str, *args) -> int:
        """执行写语句并返回受影响行数。"""
        with self.lock:
            cur = self.conn.execute(sql, args)
            self.conn.commit()
            return cur.rowcount

    # --- kv -------------------------------------------------------------
    def kv_get(self, key: str, default: str | None = None):
        r = self.q1("SELECT v FROM kv WHERE k=?", key)
        return default if r is None else r["v"]

    def kv_set(self, key: str, value: str) -> None:
        self.x("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", key, str(value))

    def close(self) -> None:
        with self.lock:
            self.conn.close()

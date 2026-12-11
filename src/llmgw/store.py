"""SQLite 读写（v2 §7 四张表）。

- ``calls``：每次 ``chat()`` 一行（汇总）。
- ``attempts``：每次真实请求一行（成本与故障的事实来源）。
- ``cooldowns``：冷却状态（跨进程共享，T1.6b 落地）。
- ``routing_events``：路由事件（fallback 跳转 / 冷却设置与解除，T1.7 落地）。

写入要求（§7）：``calls`` 与其 ``attempts`` 在同一事务里写。
"""

from __future__ import annotations

import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  trace_id TEXT NOT NULL,
  ts TEXT NOT NULL,
  task TEXT NOT NULL,
  stage TEXT NOT NULL DEFAULT 'main',
  start_group TEXT,
  final_group TEXT,
  final_deployment_id TEXT,
  ok INTEGER NOT NULL,
  error_kind TEXT,
  cost_usd REAL NOT NULL DEFAULT 0,
  latency_ms INTEGER,
  local_cache_hit INTEGER NOT NULL DEFAULT 0,
  saved_usd REAL NOT NULL DEFAULT 0,
  fallback_depth INTEGER NOT NULL DEFAULT 0,
  route_reason TEXT,
  metadata_json TEXT
);

CREATE TABLE IF NOT EXISTS attempts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  call_id INTEGER NOT NULL REFERENCES calls(id),
  ts TEXT NOT NULL,
  hop INTEGER NOT NULL,
  grp TEXT NOT NULL,
  deployment_id TEXT NOT NULL,
  retry_n INTEGER NOT NULL,
  stage TEXT NOT NULL DEFAULT 'main',
  ok INTEGER NOT NULL,
  error_kind TEXT, status_code INTEGER, retry_after_s REAL, wait_before_next_s REAL,
  latency_ms INTEGER,
  input_tokens INTEGER, output_tokens INTEGER,
  cache_read_tokens INTEGER, cache_write_tokens INTEGER,
  cost_usd REAL NOT NULL DEFAULT 0,
  cost_status TEXT NOT NULL DEFAULT 'ok',
  price_version TEXT
);

CREATE TABLE IF NOT EXISTS cooldowns (
  deployment_id TEXT PRIMARY KEY,
  state TEXT NOT NULL,
  until_ts REAL NOT NULL,
  level INTEGER NOT NULL DEFAULT 0,
  reason TEXT,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS routing_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  call_id INTEGER, ts TEXT NOT NULL,
  kind TEXT NOT NULL,
  src TEXT, dst TEXT, depth INTEGER, failure_kind TEXT, detail_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_attempts_call ON attempts(call_id);
CREATE INDEX IF NOT EXISTS idx_calls_ts ON calls(ts);
CREATE INDEX IF NOT EXISTS idx_events_ts ON routing_events(ts);
"""

_CALL_COLS = (
    "trace_id",
    "ts",
    "task",
    "stage",
    "start_group",
    "final_group",
    "final_deployment_id",
    "ok",
    "error_kind",
    "cost_usd",
    "latency_ms",
    "local_cache_hit",
    "saved_usd",
    "fallback_depth",
    "route_reason",
    "metadata_json",
)
_ATTEMPT_COLS = (
    "ts",
    "hop",
    "grp",
    "deployment_id",
    "retry_n",
    "stage",
    "ok",
    "error_kind",
    "status_code",
    "retry_after_s",
    "wait_before_next_s",
    "latency_ms",
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "cost_usd",
    "cost_status",
    "price_version",
)


# 建表之后按需补齐的列：(表, 列, 定义)。CREATE TABLE IF NOT EXISTS 不会改旧库。
_ADDED_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("calls", "saved_usd", "REAL NOT NULL DEFAULT 0"),
    ("attempts", "stage", "TEXT NOT NULL DEFAULT 'main'"),
)


def _migrate(conn: sqlite3.Connection) -> None:
    """幂等加列：老库升级后仍能直接用，不需要删库。"""
    for table, column, ddl in _ADDED_COLUMNS:
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if column not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def default_db_path() -> Path:
    """默认 ``~/.llmgw/llmgw.db``，可用环境变量 ``LLMGW_HOME`` 覆盖。"""
    home = os.environ.get("LLMGW_HOME")
    if home:
        return Path(home) / "llmgw.db"
    return Path.home() / ".llmgw" / "llmgw.db"


class Store:
    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path else default_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _init(self) -> None:
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
            _migrate(conn)
            conn.commit()
        finally:
            conn.close()

    def record(self, call: dict, attempts: list[dict], events: list[dict] | None = None) -> int:
        """在同一事务里写 1 行 call + N 行 attempt + M 行 routing_event，返回 call_id。"""
        conn = self._connect()
        try:
            conn.execute("BEGIN")
            call_sql = (
                f"INSERT INTO calls ({', '.join(_CALL_COLS)}) "
                f"VALUES ({', '.join(':' + c for c in _CALL_COLS)})"
            )
            cur = conn.execute(call_sql, call)
            call_id = cur.lastrowid
            attempt_sql = (
                f"INSERT INTO attempts (call_id, {', '.join(_ATTEMPT_COLS)}) "
                f"VALUES (:call_id, {', '.join(':' + c for c in _ATTEMPT_COLS)})"
            )
            for a in attempts:
                conn.execute(attempt_sql, {"call_id": call_id, **a})
            if events:
                for ev in events:
                    conn.execute(
                        "INSERT INTO routing_events"
                        " (call_id, ts, kind, src, dst, depth, failure_kind, detail_json)"
                        " VALUES (?,?,?,?,?,?,?,?)",
                        (
                            call_id,
                            ev.get("ts") or _now_iso(),
                            ev["kind"],
                            ev.get("src"),
                            ev.get("dst"),
                            ev.get("depth"),
                            ev.get("failure_kind"),
                            ev.get("detail_json"),
                        ),
                    )
            conn.commit()
            return int(call_id)
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

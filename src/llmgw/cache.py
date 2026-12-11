"""本地精确缓存（plan.md 阶段 B / spec §5.6）。

键：任务 + 组 + 归一化消息 + 关键参数。``metadata`` 是业务标签，**不参与**键。

存储与 ``calls``/``attempts`` 共用同一个 SQLite 文件（表 ``cache_entries``）：
一次部署只有一件持久化产物，看板与 ``doctor`` 都从同一处读。

两条不变式：

1. 只缓存"成功且计价完整"的结果。``missing_price`` / ``no_usage`` 不缓存——否则一次
   计价异常会被固化进后续所有命中，账永远对不上。
2. 命中不产生 ``attempts`` 行（``attempts`` 的定义是"每次真实请求"），只写一行
   ``calls``：``local_cache_hit=1``、``cost_usd=0``、``saved_usd=<原调用成本>``。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

from llmgw.models import ChatRequest, Usage
from llmgw.resilience import Clock, RealClock

SCHEMA = """
CREATE TABLE IF NOT EXISTS cache_entries (
  key TEXT PRIMARY KEY,
  ts REAL NOT NULL,
  task TEXT NOT NULL,
  grp TEXT NOT NULL,
  deployment_id TEXT NOT NULL,
  model TEXT NOT NULL,
  text TEXT NOT NULL,
  input_tokens INTEGER NOT NULL DEFAULT 0,
  output_tokens INTEGER NOT NULL DEFAULT 0,
  cache_read_tokens INTEGER NOT NULL DEFAULT 0,
  cache_write_tokens INTEGER NOT NULL DEFAULT 0,
  cost_usd REAL NOT NULL DEFAULT 0,
  hits INTEGER NOT NULL DEFAULT 0,
  last_hit_ts REAL
);
CREATE INDEX IF NOT EXISTS idx_cache_ts ON cache_entries(ts);
CREATE INDEX IF NOT EXISTS idx_cache_task ON cache_entries(task);
"""

# 这些计价状态说明"这笔账本身不完整"，缓存它会让错误一直延续下去
_UNCACHEABLE_STATUSES = frozenset({"missing_price", "no_usage"})

_KEY_VERSION = 1


def cache_key(
    task: str,
    group: str,
    req: ChatRequest,
) -> str:
    """稳定的缓存键：同一任务的同一组、同一消息、同一关键参数 → 同一个键。"""
    payload = {
        "v": _KEY_VERSION,
        "task": task,
        "group": group,
        "messages": [[m.role, m.content] for m in req.messages],
        "temperature": round(float(req.temperature), 6),
        "max_tokens": int(req.max_tokens),
        "response_format": req.response_format,
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class CachedResult:
    """一次命中的全部事实。``cost_usd`` 是**原本**那一刻花的钱（用于算节省）。"""

    key: str
    text: str
    model: str
    deployment_id: str
    usage: Usage
    cost_usd: float


class CacheStore:
    """SQLite 上的精确缓存。TTL 按写入时间算，过期即视为未命中并顺手删除。"""

    def __init__(
        self,
        db_path: str | Path,
        ttl_s: float,
        clock: Clock | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.ttl_s = float(ttl_s)
        self.clock = clock or RealClock()
        self._init()

    # ---- SQLite ----

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _init(self) -> None:
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
            conn.commit()
        finally:
            conn.close()

    # ---- 读写 ----

    def get(self, key: str) -> CachedResult | None:
        now = self.clock.wall()
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM cache_entries WHERE key = ?", (key,)).fetchone()
            if row is None:
                return None
            if self.ttl_s > 0 and now - float(row["ts"]) > self.ttl_s:
                conn.execute("DELETE FROM cache_entries WHERE key = ?", (key,))
                conn.commit()
                return None
            conn.execute(
                "UPDATE cache_entries SET hits = hits + 1, last_hit_ts = ? WHERE key = ?",
                (now, key),
            )
            conn.commit()
            return CachedResult(
                key=row["key"],
                text=row["text"],
                model=row["model"],
                deployment_id=row["deployment_id"],
                usage=Usage(
                    input_tokens=row["input_tokens"],
                    output_tokens=row["output_tokens"],
                    cache_read_tokens=row["cache_read_tokens"],
                    cache_write_tokens=row["cache_write_tokens"],
                ),
                cost_usd=float(row["cost_usd"]),
            )
        finally:
            conn.close()

    def put(
        self,
        key: str,
        *,
        task: str,
        group: str,
        deployment_id: str,
        model: str,
        text: str,
        usage: Usage,
        cost_usd: float,
        cost_status: str,
    ) -> bool:
        """写入一条结果；返回是否真的写入（计价不完整时不写）。"""
        if cost_status in _UNCACHEABLE_STATUSES:
            return False
        conn = self._connect()
        try:
            conn.execute(
                "INSERT INTO cache_entries"
                " (key, ts, task, grp, deployment_id, model, text,"
                "  input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,"
                "  cost_usd, hits, last_hit_ts)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,0,NULL)"
                " ON CONFLICT(key) DO UPDATE SET"
                "  ts=excluded.ts, deployment_id=excluded.deployment_id,"
                "  model=excluded.model, text=excluded.text,"
                "  input_tokens=excluded.input_tokens, output_tokens=excluded.output_tokens,"
                "  cache_read_tokens=excluded.cache_read_tokens,"
                "  cache_write_tokens=excluded.cache_write_tokens,"
                "  cost_usd=excluded.cost_usd",
                (
                    key,
                    self.clock.wall(),
                    task,
                    group,
                    deployment_id,
                    model,
                    text,
                    usage.input_tokens,
                    usage.output_tokens,
                    usage.cache_read_tokens,
                    usage.cache_write_tokens,
                    float(cost_usd),
                ),
            )
            conn.commit()
            return True
        finally:
            conn.close()

    # ---- 统计（看板与 doctor 用） ----

    def purge_expired(self) -> int:
        if self.ttl_s <= 0:
            return 0
        cutoff = self.clock.wall() - self.ttl_s
        conn = self._connect()
        try:
            cur = conn.execute("DELETE FROM cache_entries WHERE ts < ?", (cutoff,))
            conn.commit()
            return int(cur.rowcount or 0)
        finally:
            conn.close()

    def stats(self) -> dict:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT COUNT(*) AS entries,"
                "       COALESCE(SUM(hits), 0) AS hits,"
                "       COALESCE(SUM(cost_usd * hits), 0) AS saved_usd"
                " FROM cache_entries"
            ).fetchone()
            return {
                "entries": int(row["entries"]),
                "hits": int(row["hits"]),
                "saved_usd": float(row["saved_usd"]),
            }
        finally:
            conn.close()


def now_wall() -> float:
    return time.time()

"""store.py 测试（v2 §7：四张表 + 事务写）。"""

import sqlite3

from llmgw.store import Store, default_db_path


def _call(**over) -> dict:
    row = {
        "trace_id": "abc",
        "ts": "2026-12-06T00:00:00+00:00",
        "task": "t",
        "stage": "main",
        "start_group": "cheap",
        "final_group": "cheap",
        "final_deployment_id": "cheap-a",
        "ok": 1,
        "error_kind": None,
        "cost_usd": 0.0,
        "latency_ms": 10,
        "local_cache_hit": 0,
        "saved_usd": 0.0,
        "fallback_depth": 0,
        "route_reason": "single:cheap",
        "metadata_json": "{}",
    }
    row.update(over)
    return row


def _attempt(**over) -> dict:
    row = {
        "ts": "2026-12-06T00:00:00+00:00",
        "hop": 0,
        "grp": "cheap",
        "deployment_id": "cheap-a",
        "retry_n": 0,
        "stage": "main",
        "ok": 1,
        "error_kind": None,
        "status_code": None,
        "retry_after_s": None,
        "wait_before_next_s": 0.0,
        "latency_ms": 10,
        "input_tokens": 1,
        "output_tokens": 1,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "cost_usd": 0.0,
        "cost_status": "ok",
        "price_version": None,
    }
    row.update(over)
    return row


def _tables(db) -> set:
    conn = sqlite3.connect(str(db))
    try:
        names = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        return {n[0] for n in names}
    finally:
        conn.close()


def test_schema_has_four_tables(tmp_path) -> None:
    s = Store(tmp_path / "t.db")
    tables = _tables(s.db_path)
    assert {"calls", "attempts", "cooldowns", "routing_events"} <= tables


def test_record_writes_call_and_attempts_in_transaction(tmp_path) -> None:
    s = Store(tmp_path / "t.db")
    call_id = s.record(_call(), [_attempt(), _attempt(retry_n=1, ok=0, error_kind="server")])

    conn = sqlite3.connect(str(s.db_path))
    try:
        n_calls = conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0]
        n_attempts = conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0]
        linked = conn.execute(
            "SELECT COUNT(*) FROM attempts WHERE call_id = ?", (call_id,)
        ).fetchone()[0]
    finally:
        conn.close()

    assert n_calls == 1
    assert n_attempts == 2
    assert linked == 2


def test_record_rolls_back_on_error(tmp_path) -> None:
    s = Store(tmp_path / "t.db")
    # attempt 缺必填列 grp，第二行插入失败 → 整个事务回滚，call 也不该留下
    bad = _attempt()
    del bad["grp"]
    try:
        s.record(_call(), [_attempt(), bad])
    except Exception:
        pass

    conn = sqlite3.connect(str(s.db_path))
    try:
        assert conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0] == 0
    finally:
        conn.close()


def test_default_db_path_uses_env(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("LLMGW_HOME", str(tmp_path))
    assert default_db_path() == tmp_path / "llmgw.db"

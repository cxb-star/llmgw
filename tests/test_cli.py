"""CLI 冒烟与 doctor 退出码（plan.md 门 A）。

门 A 验收：
- ``llmgw --help`` 退 0
- ``llmgw chat`` 用 fake 厂商跑通一次调用并落库
- ``llmgw doctor`` 健康库退 0、构造的异常库退 3
"""

from __future__ import annotations

import json
import sqlite3

import yaml
from typer.testing import CliRunner

from llmgw.cli import EXIT_UNHEALTHY, app
from llmgw.store import SCHEMA

runner = CliRunner()

FAKE_CONFIG = {
    "providers": {"fake": {"kind": "fake"}},
    "groups": {
        "cheap": {
            "deployments": [
                {
                    "id": "cheap-a",
                    "provider": "fake",
                    "model": "fake-small",
                    "price": {"input": 10.0, "output": 50.0},
                }
            ]
        }
    },
    "router": {"timeout_s": 30, "deadline_s": 60},
    "tasks": {"_default": {"policy": "single", "primary": "cheap"}},
}


def _write_config(tmp_path, data: dict | None = None):
    p = tmp_path / "llmgw.yaml"
    p.write_text(yaml.safe_dump(data or FAKE_CONFIG), encoding="utf-8")
    return p


def _bad_db(tmp_path):
    """构造三种可确定的计价异常。"""
    path = tmp_path / "bad.db"
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT INTO calls (trace_id, ts, task, ok, cost_usd)"
        " VALUES ('t', '2026-12-11T00:00:00+00:00', '_default', 1, 0)"
    )
    for status in ("no_usage", "missing_price"):
        conn.execute(
            "INSERT INTO attempts (call_id, ts, hop, grp, deployment_id, retry_n, ok,"
            " cost_usd, cost_status, input_tokens, output_tokens)"
            " VALUES (1, '2026-12-11T00:00:01+00:00', 0, 'cheap', 'cheap-a', 0, 1,"
            " 0, ?, 100, 10)",
            (status,),
        )
    # ok + 有 token + 成本 0 → 静默零成本
    conn.execute(
        "INSERT INTO attempts (call_id, ts, hop, grp, deployment_id, retry_n, ok,"
        " cost_usd, cost_status, input_tokens, output_tokens)"
        " VALUES (1, '2026-12-11T00:00:02+00:00', 0, 'cheap', 'cheap-a', 0, 1,"
        " 0, 'ok', 100, 10)"
    )
    conn.commit()
    conn.close()
    return path


def test_help_exits_zero() -> None:
    r = runner.invoke(app, ["--help"])
    assert r.exit_code == 0
    for cmd in ("chat", "doctor", "config"):
        assert cmd in r.output


def test_no_args_shows_help_not_error() -> None:
    r = runner.invoke(app, [])
    assert r.exit_code == 0
    assert "chat" in r.output


def test_chat_with_fake_persists_call(tmp_path) -> None:
    cfg = _write_config(tmp_path)
    db = tmp_path / "calls.db"

    r = runner.invoke(app, ["chat", "你好", "--config", str(cfg), "--db", str(db)])

    assert r.exit_code == 0, r.output
    assert "fake response" in r.output
    conn = sqlite3.connect(db)
    try:
        calls = conn.execute("SELECT ok, final_group, cost_usd FROM calls").fetchall()
        attempts = conn.execute("SELECT ok, cost_status, cost_usd FROM attempts").fetchall()
    finally:
        conn.close()
    assert len(calls) == 1
    assert calls[0][0] == 1 and calls[0][1] == "cheap"
    assert calls[0][2] > 0
    assert len(attempts) == 1 and attempts[0][1] == "ok"


def test_chat_no_record_leaves_no_db(tmp_path) -> None:
    cfg = _write_config(tmp_path)
    db = tmp_path / "should_not_exist.db"

    r = runner.invoke(app, ["chat", "hi", "--config", str(cfg), "--db", str(db), "--no-record"])

    assert r.exit_code == 0, r.output
    assert not db.exists(), "--no-record 不应写业务库"


def test_chat_missing_config_is_exit_1(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)  # 当前目录没有 llmgw.yaml
    r = runner.invoke(app, ["chat", "hi"])
    assert r.exit_code == 1
    assert "llmgw.yaml" in r.output


def test_chat_unknown_task_falls_back_to_default_with_warning(tmp_path) -> None:
    """未配置的任务按既有约定走 _default，但 CLI 要提示，避免拼错任务名。"""
    cfg = _write_config(tmp_path)
    db = tmp_path / "calls.db"
    r = runner.invoke(app, ["chat", "hi", "--task", "nope", "--config", str(cfg), "--db", str(db)])
    assert r.exit_code == 0, r.output
    assert "nope" in r.output
    assert "_default" in r.output


def test_doctor_missing_db_is_healthy(tmp_path) -> None:
    r = runner.invoke(app, ["doctor", "--db", str(tmp_path / "absent.db")])
    assert r.exit_code == 0
    assert "健康" in r.output


def test_doctor_healthy_db_exits_zero(tmp_path) -> None:
    cfg = _write_config(tmp_path)
    db = tmp_path / "calls.db"
    assert runner.invoke(app, ["chat", "hi", "--config", str(cfg), "--db", str(db)]).exit_code == 0

    r = runner.invoke(app, ["doctor", "--db", str(db)])

    assert r.exit_code == 0, r.output
    assert "健康" in r.output


def test_doctor_unhealthy_db_exits_nonzero(tmp_path) -> None:
    bad = _bad_db(tmp_path)

    r = runner.invoke(app, ["doctor", "--db", str(bad)])

    assert r.exit_code == EXIT_UNHEALTHY, r.output
    assert "no_usage" in r.output
    assert "missing_price" in r.output


def test_doctor_json_output_is_parseable(tmp_path) -> None:
    bad = _bad_db(tmp_path)

    r = runner.invoke(app, ["doctor", "--db", str(bad), "--json"])

    assert r.exit_code == EXIT_UNHEALTHY
    payload = json.loads(r.output)
    assert payload["status"] == "unhealthy"
    assert len(payload["findings"]) == 3


def test_chat_reports_cache_hit_on_second_call(tmp_path) -> None:
    """CLI 必须让使用者看见"这次没花钱是因为缓存"。"""
    data = dict(FAKE_CONFIG)
    data["cache"] = {"enabled": True, "ttl_s": 3600}
    cfg = _write_config(tmp_path, data)
    db = tmp_path / "calls.db"

    first = runner.invoke(app, ["chat", "同一句", "--config", str(cfg), "--db", str(db)])
    second = runner.invoke(app, ["chat", "同一句", "--config", str(cfg), "--db", str(db)])

    assert first.exit_code == 0 and second.exit_code == 0
    assert "本地缓存命中" not in first.output
    assert "本地缓存命中" in second.output
    assert "$0.00000000" in second.output


def test_doctor_reports_cache_hit_rate(tmp_path) -> None:
    data = dict(FAKE_CONFIG)
    data["cache"] = {"enabled": True, "ttl_s": 3600}
    cfg = _write_config(tmp_path, data)
    db = tmp_path / "calls.db"
    for _ in range(2):
        runner.invoke(app, ["chat", "同一句", "--config", str(cfg), "--db", str(db)])

    r = runner.invoke(app, ["doctor", "--db", str(db)])

    assert r.exit_code == 0
    assert "本地缓存命中 1/2 次" in r.output


def test_chat_warns_on_prefix_pollution(tmp_path) -> None:
    cfg = _write_config(tmp_path)
    db = tmp_path / "calls.db"
    r = runner.invoke(
        app,
        [
            "chat",
            "hi",
            "--config",
            str(cfg),
            "--db",
            str(db),
            "--system",
            "今天是 2026-12-11，你是助手",
        ],
    )
    assert r.exit_code == 0
    assert "前缀缓存" in r.output


def test_config_command_validates(tmp_path) -> None:
    cfg = _write_config(tmp_path)
    r = runner.invoke(app, ["config", str(cfg)])
    assert r.exit_code == 0, r.output
    assert "deployments: 1" in r.output


def test_config_command_rejects_bad_config(tmp_path) -> None:
    bad = dict(FAKE_CONFIG)
    bad["groups"] = {
        "cheap": {
            "deployments": [
                {
                    "id": "x",
                    "provider": "fake",
                    "model": "m",
                    "price": {"input": 0, "output": 0},  # 0 价且未声明 free
                }
            ]
        }
    }
    cfg = _write_config(tmp_path, bad)
    r = runner.invoke(app, ["config", str(cfg)])
    assert r.exit_code == 1
    assert "free" in r.output

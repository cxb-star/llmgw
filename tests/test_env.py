"""`.env` 加载器测试（不依赖真实密钥文件）。"""

import pytest

from llmgw.env import load_dotenv


def test_loads_simple_pairs(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LLMGW_T_A", raising=False)
    monkeypatch.delenv("LLMGW_T_B", raising=False)
    p = tmp_path / ".env"
    p.write_text(
        "# 注释\n\nLLMGW_T_A=hello\nexport LLMGW_T_B=\"quoted value\"\n", encoding="utf-8"
    )
    loaded = load_dotenv(p)
    assert loaded == {"LLMGW_T_A": "hello", "LLMGW_T_B": "quoted value"}


def test_existing_env_wins(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLMGW_T_C", "from-env")
    p = tmp_path / ".env"
    p.write_text("LLMGW_T_C=from-file\n", encoding="utf-8")
    assert load_dotenv(p) == {}


def test_override_flag(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLMGW_T_D", "from-env")
    p = tmp_path / ".env"
    p.write_text("LLMGW_T_D=from-file\n", encoding="utf-8")
    assert load_dotenv(p, override=True) == {"LLMGW_T_D": "from-file"}


def test_missing_file_returns_empty(tmp_path) -> None:
    assert load_dotenv(tmp_path / "nope.env") == {}


def test_malformed_lines_skipped(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LLMGW_T_E", raising=False)
    p = tmp_path / ".env"
    p.write_text("no_equals_sign\n=novalue\nLLMGW_T_E=ok\n", encoding="utf-8")
    assert load_dotenv(p) == {"LLMGW_T_E": "ok"}
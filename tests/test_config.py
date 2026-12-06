"""T1.2 验收：坏配置必须报出可读错误；好配置必须加载成功。

校验规则与探针 probes/validate_config.py 对齐。
"""

from pathlib import Path

import pytest
import yaml

from llmgw import config as C
from llmgw.config import ConfigError, load_config

FIX = Path(__file__).parent / "fixtures"


def _load_dict(name: str) -> dict:
    return yaml.safe_load((FIX / name).read_text(encoding="utf-8")) or {}


def test_valid_config_loads() -> None:
    cfg = load_config(FIX / "config_valid.yaml")
    assert cfg.group_names() == {"cheap", "strong", "backup", "free_local"}
    assert "cheap-a" in cfg.groups["cheap"].deployment_ids
    # free 部署不报价格错
    assert cfg.groups["free_local"].deployments[0].price_map()["free"] is True
    # 价格换算
    p = cfg.groups["cheap"].deployments[0].price_map()
    assert p["input"] == 10.0 and p["output"] == 50.0


def test_fallback_to_unknown_group_rejected() -> None:
    d = _load_dict("config_valid.yaml")
    d["router"]["fallbacks"]["cheap"].append("ghost")
    errors = C.validate_dict(d)
    assert any("ghost" in e and "未在 groups 中定义" in e for e in errors)


def test_fallback_to_self_rejected() -> None:
    d = _load_dict("config_valid.yaml")
    d["router"]["fallbacks"]["cheap"].append("cheap")
    errors = C.validate_dict(d)
    assert any("不能 fallback 到自己" in e for e in errors)


def test_zero_price_without_free_rejected() -> None:
    d = _load_dict("config_valid.yaml")
    d["groups"]["cheap"]["deployments"][0]["price"] = {"input": 0.0, "output": 0.0}
    errors = C.validate_dict(d)
    assert any("价格为 0 且未声明 free: true" in e for e in errors)


def test_zero_price_with_free_ok() -> None:
    d = _load_dict("config_valid.yaml")
    d["groups"]["cheap"]["deployments"][0]["price"] = {"input": 0.0, "output": 0.0, "free": True}
    errors = C.validate_dict(d)
    assert not any("free" in e for e in errors)


def test_duplicate_deployment_ids_rejected() -> None:
    d = _load_dict("config_valid.yaml")
    d["groups"]["strong"]["deployments"][0]["id"] = "cheap-a"  # 与 cheap 组撞车
    errors = C.validate_dict(d)
    assert any("部署 id 重复" in e for e in errors)


def test_unknown_provider_rejected() -> None:
    d = _load_dict("config_valid.yaml")
    d["groups"]["backup"]["deployments"][0]["provider"] = "nope"
    errors = C.validate_dict(d)
    assert any("provider 'nope' 未定义" in e for e in errors)


def test_deadline_must_exceed_timeout() -> None:
    d = _load_dict("config_valid.yaml")
    d["router"]["timeout_s"] = 60
    d["router"]["deadline_s"] = 30
    errors = C.validate_dict(d)
    assert any("必须 > timeout_s" in e for e in errors)


def test_negative_max_fallbacks_rejected() -> None:
    d = _load_dict("config_valid.yaml")
    d["router"]["max_fallbacks"] = -1
    errors = C.validate_dict(d)
    assert any("max_fallbacks 不能为负" in e for e in errors)


def test_task_referencing_unknown_group_rejected() -> None:
    d = _load_dict("config_valid.yaml")
    d["tasks"]["jd_match"] = {"policy": "single", "primary": "ghost"}
    errors = C.validate_dict(d)
    assert any("组 'ghost' 未在 groups 中定义" in e for e in errors)


def test_fallback_target_with_overrides_accepted() -> None:
    d = _load_dict("config_valid.yaml")
    target = {"group": "strong", "temperature": 0, "max_tokens": 512}
    d["router"]["fallbacks"]["cheap"] = ["backup", target]
    errors = C.validate_dict(d)
    assert not errors, errors
    model = C._build_model(d)
    tgt = model.router.fallbacks["cheap"][1]
    assert tgt.group == "strong"
    assert tgt.overrides() == {"temperature": 0.0, "max_tokens": 512}


def test_load_config_raises_with_readable_message() -> None:
    d = _load_dict("config_valid.yaml")
    d["router"]["fallbacks"]["cheap"].append("ghost")
    bad = FIX / "config_bad.yaml"
    bad.write_text(yaml.safe_dump(d), encoding="utf-8")
    try:
        load_config(bad)
        raise AssertionError("应抛出 ConfigError")
    except ConfigError as e:
        assert "ghost" in str(e)
        assert "配置校验失败" in str(e)
    finally:
        bad.unlink(missing_ok=True)


def test_load_config_missing_file() -> None:
    with pytest.raises(FileNotFoundError):
        load_config(FIX / "does_not_exist.yaml")


def test_check_env_reports_missing_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PA_KEY", raising=False)
    d = _load_dict("config_valid.yaml")
    # 去掉 fake，让 pa 的 key 必须检查（pa 是 openai_compat）
    bad = FIX / "config_env.yaml"
    bad.write_text(yaml.safe_dump(d), encoding="utf-8")
    try:
        load_config(bad, check_env=True)
        raise AssertionError("应抛出 ConfigError")
    except ConfigError as e:
        assert any("PA_KEY" in err for err in e.errors)
    finally:
        bad.unlink(missing_ok=True)


def test_example_yaml_is_valid() -> None:
    ex = Path(__file__).parent.parent / "llmgw.example.yaml"
    errors = C.validate_dict(yaml.safe_load(ex.read_text(encoding="utf-8")) or {})
    assert not errors, errors

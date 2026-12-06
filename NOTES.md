# NOTES

- T1.1：本机默认 `python` 是 3.10.7，不满足 `requires-python >= 3.11`，已用 `C:\Users\bin\AppData\Local\Programs\Python\Python311\python.exe` 创建 `.venv`。后续 Makefile/命令需通过 `.venv/Scripts/python`（或激活 venv）执行。
- T1.2：探针 `probes/validate_config.py` 的 6 项校验已搬进 `config.py`（pydantic 模型 + `validate_dict`/`load_config`）。探针脚本本身未移入仓库（留在 `C:\Users\bin\Documents\ChatGPT\boss\llmgw\probes\`），如需要可再拷一份进 `tools/`。
- T1.2：`api_key_env` 环境变量检查默认不做（保守），`load_config(..., check_env=True)` 才检查，且 fake provider 跳过——v1 §1.4 要求"只对被用到的 provider 报错"，按用到的 provider 检查留待 T1.3（Gateway 知道本次路由用到哪些 provider）；T1.2 阶段没有 Gateway，保守起见默认不检查，避免加载配置就报一堆没用到的 key。
- T1.4：store 直接按 v2 §7 一次建齐四张表（calls/attempts/cooldowns/routing_events），cooldowns/routing_events 表虽提前建好但逻辑在 T1.6b/T1.7 落地；因此 v1 的 T1.8c「迁移到四张表」实际已顺带完成，届时只需补事务测试（已补）。
- T1.4：`Price` 模型已从 models.py 移除——配置里 price 走 `DeploymentCfg.price_map()` 返回的 dict，计价走 `pricing.py`（dict 化），避免两套换算并存。
- T1.4：异常类先落在 `resilience.py`（AllModelsFailed/DeadlineExceeded/AllCooledDown/GiveUp），T1.4 只用到 AllModelsFailed，其余 T1.5~T1.7 用。

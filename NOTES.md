# NOTES

- T1.1：本机默认 `python` 是 3.10.7，不满足 `requires-python >= 3.11`，已用 `C:\Users\bin\AppData\Local\Programs\Python\Python311\python.exe` 创建 `.venv`。后续 Makefile/命令需通过 `.venv/Scripts/python`（或激活 venv）执行。
- T1.2：探针 `probes/validate_config.py` 的 6 项校验已搬进 `config.py`（pydantic 模型 + `validate_dict`/`load_config`）。探针脚本本身未移入仓库（留在 `C:\Users\bin\Documents\ChatGPT\boss\llmgw\probes\`），如需要可再拷一份进 `tools/`。
- T1.2：`api_key_env` 环境变量检查默认不做（保守），`load_config(..., check_env=True)` 才检查，且 fake provider 跳过——v1 §1.4 要求"只对被用到的 provider 报错"，按用到的 provider 检查留待 T1.3（Gateway 知道本次路由用到哪些 provider）；T1.2 阶段没有 Gateway，保守起见默认不检查，避免加载配置就报一堆没用到的 key。
- T1.4：store 直接按 v2 §7 一次建齐四张表（calls/attempts/cooldowns/routing_events），cooldowns/routing_events 表虽提前建好但逻辑在 T1.6b/T1.7 落地；因此 v1 的 T1.8c「迁移到四张表」实际已顺带完成，届时只需补事务测试（已补）。
- T1.4：`Price` 模型已从 models.py 移除——配置里 price 走 `DeploymentCfg.price_map()` 返回的 dict，计价走 `pricing.py`（dict 化），避免两套换算并存。
- T1.4：异常类先落在 `resilience.py`（AllModelsFailed/DeadlineExceeded/AllCooledDown/GiveUp），T1.4 只用到 AllModelsFailed，其余 T1.5~T1.7 用。
- T1.5：**v2 内部有一处冲突，已按下述方式调和**。v2 §3.2 规则 6 写「`healthy_left == 0` → fallback」，但 §3.3 和 §10.1「单部署重试」又要求单部署 429 时守 `Retry-After` 再试一次。若照字面执行规则 6，单部署永远走不到重试，与测试清单直接矛盾。实现取法：规则 6 改为「`healthy_left == 0` **且当前部署已被冷却**」才 fallback；当前部署仍可试（没被冷却）时按 §3.3 等待后重试它。`decide()` 因此多一个参数 `can_retry_current`（默认 True）。
- T1.5：`run_group` 中 `tried` 只用于"优先换别的部署"；当所有未试过的都不可用时，回退到「在全部部署里选（排除冷却中的）」，否则单部署组无法重试。这两点合起来满足 §10.1 的「单部署重试」与「重试换部署」两条。
- T1.7：`AllCooledDown` 在组没有 fallback 时原样上抛（§5.5，带 `retry_after_s`）；有 fallback 时先试备用组，全失败才抛 `AllModelsFailed`。
- T1.7：`routing_events` 的 fallback 事件在**尝试目标之前**写入（§4.2 伪代码的写法），因此「跳转过但目标也失败」也会留记录，看板的 fallback 流向能反映真实尝试。
- T1.8：**Anthropic 的 3 份 usage 夹具是构造的，不是实跑抓包**——探针 1 的 Anthropic key 返回 401 invalid x-api-key。`tests/fixtures/usage_anthropic.json` 里有 `_note` 标注。字段口径（input_tokens 不含缓存读写）来自官方文档；拿到有效 key 后重跑 `probes/probe_usage.py` 并用真实响应覆盖该夹具即可。适配器的归一化**不做减法**（与 openai_compat 相反），若口径被实测推翻，只需改 `normalize_anthropic_usage`。
- T1.8：真实 key 跑通 Anthropic 的验收项**未完成**（没有有效 key，v1 允许砍 anthropic）。已实现的部分全部用 `httpx.MockTransport` 覆盖：system 提升到顶层、content 块拼接、429/401/超长/超时映射。
- T1.8：顺带补了 `providers/factory.py`（按配置建 provider 实例、key 只从环境变量读、`only=` 支持 v1 §1.4「只对被用到的 provider 报错」）。Gateway 暂未改成自动建 provider，仍由调用方注入。
- 验收（2026-12-07）：**本机没有 `make`**（git bash 与 PowerShell 均无），`make test` 的实际内容用 `.venv/Scripts/python -m pytest` 验过：139 passed。Makefile 已改成自动探测 `.venv` 解释器，装了 make 的机器可直接 `make test`。要装 make：`winget install ezwinports.make` 或走 MSYS2。
- 验收：`probes/validate_config.py` 对 `llmgw.example.yaml` 通过（5 组 / 6 部署）。
- 验收：真实 key（DeepSeek）跑通 `examples/basic.py`，打印 usage `input_tokens=8, output_tokens=34`。**key 只写在 `.env`（已 gitignore），未进任何源码、未提交。**
- 新增 `src/llmgw/env.py`（零依赖 .env 读取器）与 `tests/test_env.py`；`examples/basic.py` 与 `factory._api_key` 会自动读 `.env`，已存在的环境变量优先。
- 2026-12-07 补测 DeepSeek 长上下文（5206 token）：cached 4992 + miss 214 = prompt 5206，**独立第二次验证减法口径**，已加入 `usage_deepseek.json` 与 `test_normalize_usage.py`。全命中（cache_read==prompt_tokens）拿不到——DeepSeek 按 64 token 块对齐，动态尾部必然 miss。

# HANDOFF · llmgw

**生成时间**：2026-12-11
**工作区**：`C:\Users\bin\Desktop\llmgw`
**分支 / 版本**：`main` @ `eb53f60`（无远程仓库）
**工作区状态**：干净（`git status` 无修改、无未跟踪文件）

> 本文档记录**实际核实过**的状态。凡是未实测的，均标 `待确认`，不做补造。
> 事实来源：本轮现场执行的命令 + `git log` / `git ls-files`，Pytest 原始输出见 §9。注意：前 4 次提交（T1.1~T1.8）发生在本机 Python 侧；本轮未见任何业务操作重放。

---

## 1. 当前目标与约定

**项目目标**：`llmgw` 是 LLM 网关 + 成本看板，作为另两个项目的底座。业务层只说"做 X 任务"，网关负责选模型、处理故障（重试/fallback/冷却）、算清成本。

**硬约定（来自 `spec.md` §2，已在代码中体现）**：

1. 密钥只从环境变量读；配置文件只写变量名。`.env` 已在 `.gitignore`。
2. 网关是唯一的重试循环（SDK 自带重试必须为 0；`FakeProvider.call_count == len(attempts)` 有测试锁住）。
3. 价格为 0 必须显式 `free: true`，否则启动失败（`config.py::_validate_price`）。
4. 用量归一化不变式：`input + cache_read + cache_write == 总输入 token`。
5. 计价不完整必须留痕：`cost_status ∈ {ok, no_usage, missing_price, free_declared, provider_reported}`。
6. 故障分类先于重试：请求本身的问题（`bad_request`/`not_found`/`context_window`/`content_policy`）不重试。
7. deadline 优先于重试。
8. 单价一律"美元/每百万 token"手填，加载时换算（`pricing.per_token_from_million`）。

**规格与计划文档**（均已跟踪）：`spec.md`、`plan.md`、`NOTES.md`（含 5 条实现期决策与冲突调和记录）。

---

## 2. 已确认方案（实现层）

| 决策 | 落在哪 | 说明 |
|---|---|---|
| deployment / group 两概念 | `config.py` | 组 = 逻辑名，组内 1~N 个部署；选择策略 `simple-shuffle`（加权随机） |
| `decide()` 九条规则 | `resilience.py::decide` | 纯函数；**规则 6 已按 NOTES 调和**：`healthy_left == 0` **且当前部署已冷却**才 fallback，否则单部署仍可重试（否则与「单部署守 Retry-After」验收矛盾） |
| 等待时间 | `resilience.py::compute_wait` | 有别的健康部署→0；有 Retry-After→取之（封顶 60s）；否则 `0.5·2^n` + 抖动 |
| 冷却状态机 | `resilience.py::CooldownManager` | `cooling → probing（只放行 1 个）→ healthY`；探测失败 `×factor` 升级、封顶 300s。计数窗口在内存，状态落 SQLite（跨进程） |
| fallback 三类 | `config.fallback_targets` + `RetryRunner.run_with_fallbacks` | 专用（context_window / content_policy）→ 通用 → default；`visited` 防环、`max_fallbacks` 限深 |
| 四张表 | `store.py` | `calls` / `attempts` / `cooldowns` / `routing_events`，同事务写 |
| 用量归一化 | `providers/openai_compat.py`、`providers/anthropic.py` | OpenAI 类**做减法**（`prompt - cached`）；Anthropic **直接映射**（`input_tokens` 不含缓存） |
| 时钟可注入 | `resilience.py::Clock / RealClock / FakeClock` | 测试全部用 FakeClock，不真睡 |
| `.env` 零依赖加载 | `env.py` | 已存在的环境变量优先；`basic.py` 与 `factory._api_key` 自动读 |

---

## 3. 事实分级：代码 / 检查 / 验证 / 未完成

### 3.1 代码已编写（且有对应测试）

| 模块 | 行数 | 覆盖点 |
|---|---|---|
| `config.py` | 393 | 配置模型 + 六项校验 + fallback 目标解析 |
| `models.py` | 110 | Message / ChatRequest / Usage / FailureInfo / Attempt / ChatResponse / Decision |
| `resilience.py` | 596 | 异常、时钟、`compute_wait`、`decide`、`CooldownManager`、`RetryRunner` |
| `gateway.py` | 184 | `chat()`：路由 → 重试/fallback → 计价 → 事务落库 |
| `store.py` | 162 | 四表 schema + `record()`（同事务、失败回滚） |
| `pricing.py` | 49 | `price_per_token` / `per_token_from_million` / `compute_cost` |
| `env.py` | 36 | `.env` 读取 |
| `providers/base.py` | 124 | 协议、`ProviderError`、错误分类三函数 |
| `providers/openai_compat.py` | 93 | 归一化（减法）+ httpx 调用 |
| `providers/anthropic.py` | 125 | 归一化（映射）+ system 提升 + content 块拼接 |
| `providers/fake.py` | 55 | 可脚本化 + `call_count` |
| `providers/factory.py` | 57 | 按配置建实例，key 只读环境变量 |

### 3.2 检查已通过（本轮现场执行）

| 检查 | 结果 | 命令 |
|---|---|---|
| 单元测试 | ✅ **139 passed**（26.44s） | `.venv\Scripts\python.exe -m pytest` |
| Lint | ✅ `All checks passed` | `.venv\Scripts\python.exe -m ruff check .` |
| 配置探针 | ✅ 5 组 / 6 部署 | 见 §5 |
| 离线演示 | ✅ 退出 0，输出见 §9 | `examples\fake_demo.py` |

**注意**：`ruff format --check` 报 **22 个文件会被重排**（未执行重排，保持现状）。这是格式差异，不是错误。

### 3.3 完整行为已验证（真实外部调用，可溯源）

| 项 | 状态 | 证据 |
|---|---|---|
| DeepSeek 真实调用 | ✅ 已跑通 1 次 | `examples/basic.py` 打印 `input_tokens=8, output_tokens=34`，`cost_status=ok` |
| DeepSeek 缓存口径（第一组） | ✅ 实测 | `usage_deepseek.json`：1024 + 182 = 1206 |
| DeepSeek 缓存口径（第二组） | ✅ 实测 | 同日补测：4992 + 214 = 5206，独立验证减法口径 |
| 网关 3 组路由断言 | ✅ 已测（FakeProvider） | `tests/test_routing_demo.py`：A 重试换部署 / B 超长直跳 / C 全冷却抛 `AllCooledDown` |

### 3.4 仍未完成

| 项 | 状态 | 说明 |
|---|---|---|
| **`cli.py`** | ❌ 不存在 | `pyproject.toml` 声明了 `llmgw = "llmgw.cli:app"`，venv 已生成 `llmgw.exe`，但入口直接抛 `ModuleNotFoundError`。**验证结果：`llmgw --help` 报错。** |
| `doctor` | ❌ 不存在 | 无法对 `cost_status != ok` 的记录做非零退出检查 |
| `cache.py` / `prompt_builder` | ❌ 未创建 | 本地精确缓存、前缀缓存提升均无 |
| `gate` / `cascade` 策略 | ❌ 未实现 | `gateway.py:152` 对非 `single` 直接抛 `ConfigError` |
| `report.py`（看板） | ❌ 未创建 | 11 个面板均无 |
| `proxy.py` | ❌ 未创建 | 可选 |
| 真实 `llmgw.yaml` | ❌ 不存在 | 仓库只有 `llmgw.example.yaml`（示例值）；`README` 仍只有 2 行 |
| Anthropic 真实 key | ⚠️ 待确认 | 探针 key 返回 401；现有夹具 `usage_anthropic.json` **是构造的**，文件内有 `_note` 标注。**未验证真实 Anthropic 行为** |
| Anthropic 端到端 | ⚠️ 待确认 | 无有效 key，从未真实调用过 |
| 端到端业务调用 | ⚠️ 待确认 | 除 `examples/basic.py` 外，**未通过 `Gateway.chat` 生产过任何业务数据** |

---

## 4. 未提交修改与新文件

**本轮（2026-12-11）**：仅修改了 `artifacts/handoff/pytest.txt`（把原来只有进度点、无汇总行的残缺存档，换成带时间戳/HEAD/版本与 `139 passed` 汇总行的完整输出）。**尚未提交**。

其它文件均无修改。上一轮的提交 `eb53f60` 之后工作区干净。

---

## 5. 运行环境、启动与测试入口

| 项 | 值 |
|---|---|
| Python（venv） | `C:\Users\bin\Desktop\llmgw\.venv\Scripts\python.exe`，**Python 3.11.6** |
| 系统默认 python | 3.10.7，**不满足** `requires-python >= 3.11`，不要用 |
| 依赖版本（实测） | pydantic 2.14.4 / httpx 0.29.0 / typer 0.29.3 / PyYAML 6.0.4 / pytest 9.2.0 |
| Makefile | 已自动探测 `.venv`；但**本机无 `make`**（git bash / PowerShell 均查不到），`make test` 需先 `winget install ezwinports.make` |
| 数据库默认路径 | `~/.llmgw/llmgw.db`，可用 `LLMGW_HOME` 覆盖；**当前机器上 `~/.llmgw` 不存在** |

**入口命令**：

```powershell
cd C:\Users\bin\Desktop\llmgw

# 测试（make 缺失时用它）
.venv\Scripts\python.exe -m pytest
.venv\Scripts\python.exe -m ruff check .

# 离线演示（不花钱、不出网）
.venv\Scripts\python.exe examples\fake_demo.py

# 真实调用（读 .env）
.venv\Scripts\python.exe examples\basic.py

# 配置探针（仓库外脚本）
.venv\Scripts\python.exe "C:\Users\bin\Documents\ChatGPT\boss\llmgw\probes\validate_config.py" llmgw.example.yaml

# CLI —— 目前必然失败（模块缺失）
.venv\Scripts\llmgw.exe --help
```

---

## 6. 样例任务与数据（可查询标识与最后状态）

| 数据 | 标识 | 最后观察到的状态 |
|---|---|---|
| DeepSeek 短请求实测 | 请求模型 `deepseek-chat`，服务端返回 `deepseek-flash`；usage `input=8, output=34` | 2026-12-07 跑通；`cost_status=ok`；成本按示例价 $0.00003956 |
| DeepSeek 缓存夹具 1 | `tests/fixtures/usage_deepseek.json` → `no_cache` / `partial_hit` | 1024+182=1206，✅ |
| DeepSeek 缓存夹具 2 | 同文件 → `long_no_cache` / `long_cached` | 4992+214=5206，✅（2026-12-07） |
| Anthropic 夹具 | `tests/fixtures/usage_anthropic.json` | **构造数据**，`_note` 标注；待有效 key 覆盖 |
| 配置夹具 | `tests/fixtures/config_valid.yaml` | 校验通过 |
| 示例配置 | `llmgw.example.yaml` | 探针输出 5 组 / 6 部署 ✅ |
| 探针三组断言 | `tests/test_routing_demo.py` 的 `test_A_* / test_B_* / test_C_*` | ✅ 通过 |
| 业务调用数据 | **无** | `~/.llmgw/llmgw.db` 不存在；无 `calls`/`attempts` 记录可查 |

> 探测脚本本体未进入仓库，仍在 `C:\Users\bin\Documents\ChatGPT\boss\llmgw\probes\`（`validate_config.py`、`probe_usage.py`、`fake_routing_demo.py`）。本轮额外写过一次性补测脚本到会话 scratchpad（`probe_full_hit.py`），**不可依赖**，重启会清理。

---

## 7. 需要带到另一个工作区的内容

**必须带（源码与规格，均为已跟踪文件）**：

- `src/llmgw/` 全部（12 个模块）
- `tests/` 全部（18 个测试文件 + 3 个夹具）
- `llmgw.example.yaml`、`pyproject.toml`、`Makefile`
- `spec.md`、`plan.md`、`NOTES.md`、`HANDOFF.md`
- `examples/basic.py`、`examples/fake_demo.py`

**不要带 / 不要复制**：

- `.env`（含真实密钥；只在新环境重新设环境变量）
- `.venv/`（平台相关，新环境重建）
- `.pytest_cache/`、`.ruff_cache/`、`__pycache__/`
- `*.db`（本机也无）
- `C:\Users\bin\Documents\ChatGPT\boss\llmgw\probes\*`（仓库外，但需要的话单独拷）

**迁移步骤**：

```powershell
# 新工作区
git clone <此仓库>   # 或直接拷贝已跟踪文件
py -3.11 -m venv .venv
.venv\Scripts\python.exe -m pip install -e ".[dev]"
.venv\Scripts\python.exe -m pytest        # 期望 139 passed
```

---

## 8. 下一步（建议顺序）

1. **补 `cli.py`（最高优先）**：`llmgw chat` + `llmgw doctor`，修掉坏入口点。这是唯一"装了却不能用"的硬缺口。验收：`llmgw --help` 退 0；`doctor` 健康库退 0、异常库非零退。
2. **补 `README.md`**：配置 / 运行 / 已知局限三节。
3. **降级 22 个文件的格式差异**（可选）：`ruff format .`，纯粹为一致性。
4. 之后按 `plan.md`：缓存（B）→ gate/cascade（C）→ 看板（D）→ 收尾（E）。
5. Anthropic：拿到有效 key 后重跑 `probes/probe_usage.py`，用真实响应覆盖构造夹具。

---

## 9. 原始结果位置

| 结果 | 位置 |
|---|---|
| 本轮 pytest 完整输出 | `artifacts/handoff/pytest.txt`（含时间戳、HEAD、Python 版本、`139 passed`） |
| 实现期决策与冲突记录 | `NOTES.md`（8 条） |
| 规格 / 计划 | `spec.md`、`plan.md` |
| 探针脚本 | 仓库外：`C:\Users\bin\Documents\ChatGPT\boss\llmgw\probes\` |

**本轮实际观察到的输出（未经改写）**：

```
$ .venv/Scripts/python.exe -m pytest
........................................................................ [ 51%]
...................................................................      [100%]
139 passed in 26.44s

$ .venv/Scripts/python.exe -m ruff check .
All checks passed!

$ .venv/Scripts/python.exe examples/fake_demo.py
[成功] text='你好，我是假模型' usage={'input_tokens': 10, 'output_tokens': 5, 'cache_read_tokens': 0, 'cache_write_tokens': 0}
[分类] 429 -> rate_limit
[分类] 上下文超长 400 -> context_window
[第1次失败] server (500)
[第2次成功] text='fake response' 底层调用次数=2
OK: fake_demo 跑通

$ .venv/Scripts/llmgw.exe --help
ModuleNotFoundError: No module named 'llmgw.cli'
```

---

## 10. 待确认事项（无法核实，不做补造）

- [ ] `examples/basic.py` 在 DeepSeek 上的结果只在本会话中见过一次（2026-12-07 打印 `input=8/output=34`），**本轮未重跑**，无法确认 key 是否仍有效、余额是否充足。
- [ ] 本轮将 `.env` 中的 key 视为可用但未实际调用；key 是明文出现在对话中的，**建议吊销**。
- [ ] `~/.llmgw/llmgw.db` 从未创建，说明**没有任何一次 `Gateway.chat` 真实落库过**（`examples/basic.py` 直接调 provider，不走 Gateway）。
- [ ] 系统 `python` 是 3.10.7；`make`、`mingw32-make`、`gmake` 均不在 PATH（本轮已查）。
- [ ] `git remote` 为空，仓库无备份到远端。
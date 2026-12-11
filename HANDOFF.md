# HANDOFF · llmgw

**生成时间**：2026-12-11
**工作区**：`C:\Users\bin\Desktop\llmgw`
**分支 / 版本**：`main` @ `465f8a6`（无远程仓库）
**工作区状态**：本轮改动了 `README.md`、`pyproject.toml`、`HANDOFF.md`、`artifacts/handoff/pytest.txt`，新增 `src/llmgw/cli.py`、`src/llmgw/__main__.py`、`tests/test_cli.py`；**尚未提交**。

> 本文档记录**实际核实过**的状态。凡是未实测的，均标 `待确认`，不做补造。
> 事实来源：本轮现场执行的命令 + `git log` / `git ls-files`，Pytest 原始输出见 §9。
> 本轮（2026-12-11）核对了仓库现场与本文档一致后，执行了 plan.md 阶段 A：补 `cli.py` / `__main__.py` / `test_cli.py` 与 README，并逐条复核门 A。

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
| `.env` 零依赖加载 | `env.py` | 已存在的环境变量优先；`basic.py`、`factory._api_key`、`cli` 自动读 |
| CLI 三条命令 | `cli.py` | `chat`（默认子命令）/ `doctor`（退 3）/ `config`；退出码 0/1/3 |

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
| `cli.py` | 433 | `chat` / `doctor` / `config`；默认子命令为 chat；`_DefaultCommandGroup` 转发 |
| `__main__.py` | 10 | `python -m llmgw` 等价入口 |

### 3.2 检查已通过（本轮现场执行）

| 检查 | 结果 | 命令 |
|---|---|---|
| 单元测试 | ✅ **151 passed**（3.04s，本机热缓存） | `.venv\Scripts\python.exe -m pytest` |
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

### 3.5 CLI 门 A 已验证（本轮现场执行，2026-12-11）

| 验收项 | 结果 | 证据 |
|---|---|---|
| `llmgw --help` | ✅ 退 0 | 列出 `chat` / `doctor` / `config` |
| `llmgw`（无参数） | ✅ 退 0 | 显示帮助，不再抛 `ModuleNotFoundError` |
| `python -m llmgw` | ✅ 退 0 | 由 `__main__.py` 提供 |
| `chat` 用 fake 调用并落库 | ✅ 退 0 | 打印 `fake response`；`calls` 1 行（ok=1, cheap, $0.00006）、`attempts` 1 行（cost_status=ok） |
| `chat --no-record` | ✅ 退 0 | 业务库未被创建 |
| 缺配置 / 缺 key | ✅ 退 1 | 给出 `llmgw.yaml` 缺失或变量名的可定位提示 |
| `doctor` 健康库 | ✅ 退 0 | 输出 cost_status 分布、累计花费、冷却计数 |
| `doctor` 异常库 | ✅ **退 3** | 构造 `no_usage` / `missing_price` / 静默零成本三类，全部命中 |
| `doctor --json` | ✅ 退 3 | JSON 可被 `json.loads` 解析，`findings` 3 条 |
| `config` 校验示例配置 | ✅ 退 0 | providers 3 / groups 5 / deployments 6 |
| CLI 测试 | ✅ 12 条（198 行） | `tests/test_cli.py` |

**注意**：`doctor` 的 4 条检查是"能确定为问题"的（成功但无 usage / 成功但缺价 / 有 token 却成本 0 / 成功却没 token）。
用量不变式的强校验（`input + cache_read + cache_write == 总输入`）在 `normalize` 侧有测试，`doctor` 不做二次推断。

### 3.6 配置"假开关"已接线（本轮现场验证，2026-12-11）

改动前这些字段**只在配置里有、代码从不读取**，使用者会误以为能力已开。

| 字段 | 改动前 | 改动后 | 验证 |
|---|---|---|---|
| `cache.enabled` | 从未读取，默认还是 `true` | 默认 `false`；写 `true` 直接校验失败 | `test_cache_enabled_true_is_rejected` |
| `router.connect_timeout_s` | 从未读取，连接与读共用 `timeout_s` | 传给适配器，拆成 `httpx.Timeout(total, connect=...)` | `test_provider_passes_connect_timeout_to_httpx` |
| `tasks.*.timeout_s` | 从未读取，永远用 `router.timeout_s` | `task_timeout_s()` 解析并透传到 `run_group` | `test_task_timeout_overrides_at_call_site` |
| `tasks.*.fallbacks` | 解析了但不参与路由 | 任务级优先，与 router 三张表合并去重 | `test_task_fallbacks_are_used_when_group_fails` |
| `ProviderResult.provider_cost` → `provider_reported` | 字段存在但永远为 None，该状态产不出来 | OpenAI 兼容适配器读 `cost` 字段；`compute_cost` 优先用之 | `test_gateway_records_provider_reported_status` |

新增校验：`connect_timeout_s` 需 `>0` 且 `< timeout_s`；`tasks.*.timeout_s` 需 `< deadline_s`。
示例配置的 `cache.enabled` 已改为 `false`（原来写着 `true`，正是被新校验抓出来的）。

### 3.7 阶段 B 缓存已实现（本轮现场验证，2026-12-11）

新文件：`src/llmgw/cache.py`、`src/llmgw/prompt_builder.py`、`tests/test_cache.py`。

| 门 B 验收 | 结果 | 验证方式 |
|---|---|---|
| 同一提示词第二次命中且成本为 0 | ✅ | CLI 连跑 3 次：第 2、3 次打印 `[本地缓存命中]`、`$0.00000000` |
| 命中率可从数据库复算 | ✅ | `doctor` 输出 `本地缓存命中 2/3 次（66.7%）`；`test_hit_rate_recomputable_from_db` |
| 前缀污染检测可被触发 | ✅ | 4 类构造用例（ISO 日期 / UUID / 时钟措辞 / 长 hex）全部命中 |

实现取舍：

- 命中**不写 `attempts`**（该表定义为"每次真实请求"），只写一行 `calls`，
  带 `local_cache_hit=1` 与新列 `saved_usd`。
- `missing_price` / `no_usage` 的结果**不入缓存**，否则一次计价异常会被固化到后续所有命中。
- `calls` 表新增 `saved_usd` 列；`store._migrate()` 用 `ALTER TABLE` 幂等补列，老库可直接用。
- 缓存默认**关闭**（改变计费行为的能力不应默认开）。

### 3.8 阶段 C 路由策略已实现（本轮现场验证，2026-12-11）

新文件：`src/llmgw/routing.py`、`tests/test_routing.py`。

| 门 C 验收 | 结果 | 验证方式 |
|---|---|---|
| 三种策略各有端到端测试 | ✅ | `single` / `gate` / `cascade` 各有用例；CLI 实跑三条命令均退 0 |
| gate 判定与升级路径可断言 | ✅ | easy 留 cheap（`gate:easy->cheap`）、hard 升 strong（`gate:hard->strong`） |
| cascade 升级路径可断言 | ✅ | 校验失败升组（`cascade:cheap->strong`），升级后不再校验 |
| 同任务换策略只改配置 | ✅ | `test_switching_policy_is_config_only` |

实现要点：

- 策略层只决定"走哪一组、是否升级"，重试/fallback 仍由 `RetryRunner` 统一执行。
- gate 的判定是一次真实调用，`Attempt.stage="gate"`，`attempts` 表新增 `stage` 列
  （`_migrate()` 幂等补列）；看板可把判定成本与主调用分开。
- 判定失败（所有组都挂）时按 **hard** 保守处理。
- `gate_chars` 默认 800，判定只看用户内容前缀。
- `cascade` 校验器仅 `json_valid`（支持 ```json 围栏）；升级后不再校验。
- 策略事件写 `routing_events`：`gate_verdict` / `gate_failed` /
  `cascade_pass` / `cascade_escalate` / `cascade_fail`。

### 3.4 仍未完成

| 项 | 状态 | 说明 |
|---|---|---|
| ~~`cli.py`~~ | ✅ 已补（2026-12-11） | `llmgw --help` 退 0；`chat` 用 fake 跑通并落库；`doctor` 健康退 0、异常退 3。见 §3.5 |
| ~~`doctor`~~ | ✅ 已补 | 4 条计价异常检查 + cost_status 分布 + 冷却统计；`--json` 可解析 |
| ~~配置"假开关"~~ | ✅ 已接线（2026-12-11） | `cache.enabled` / `connect_timeout_s` / `task.timeout_s` / `task.fallbacks` / `provider_cost` 五处，见 §3.6 |
| ~~`cache.py` / `prompt_builder`~~ | ✅ 已实现（阶段 B） | 本地精确缓存 + 前缀排序 + 污染检测，见 §3.7 |
| ~~`gate` / `cascade` 策略~~ | ✅ 已实现（阶段 C） | 三种策略端到端可跑，见 §3.8 |
| `report.py`（看板） | ❌ 未创建 | 11 个面板均无 |
| `proxy.py` | ❌ 未创建 | 可选 |
| 缓存命中率的面板 | ⚠️ 仅 CLI | `doctor` 已输出命中率与节省；看板未做 |
| 真实 `llmgw.yaml` | ❌ 不存在 | 仓库只有 `llmgw.example.yaml`（示例值）；`README` 本轮已补配置/运行/局限三节 |
| Anthropic 真实 key | ⚠️ 待确认 | 探针 key 返回 401；现有夹具 `usage_anthropic.json` **是构造的**，文件内有 `_note` 标注。**未验证真实 Anthropic 行为** |
| Anthropic 端到端 | ⚠️ 待确认 | 无有效 key，从未真实调用过 |
| 端到端业务调用 | ⚠️ 待确认 | 除 `examples/basic.py` 外，**未通过 `Gateway.chat` 生产过任何业务数据** |

---

## 4. 未提交修改与新文件

**本轮（2026-12-11，阶段 A）**：

| 文件 | 变动 |
|---|---|
| `src/llmgw/cli.py` | 新增：`chat` / `doctor` / `config` |
| `src/llmgw/__main__.py` | 新增：`python -m llmgw` |
| `tests/test_cli.py` | 新增：12 条 CLI 测试 |
| `README.md` | 重写：安装 / 配置 / 运行 / 局限 / 目录 |
| `pyproject.toml` | `[tool.ruff.lint.flake8-bugbear] extend-immutable-calls` 豁免 typer |
| `artifacts/handoff/pytest.txt` | 重新生成：`151 passed` |
| `HANDOFF.md` | 本节与 §3.5 更新 |

**尚未提交**。上一轮提交 `465f8a6` 之后工作区干净过。

---

## 5. 运行环境、启动与测试入口

| 项 | 值 |
|---|---|
| Python（venv） | `C:\Users\bin\Desktop\llmgw\.venv\Scripts\python.exe`，**Python 3.11.6** |
| 系统默认 python | 3.10.7，**不满足** `requires-python >= 3.11`，不要用 |
| 依赖版本（实测） | pydantic 2.14.4 / httpx 0.29.0 / typer 0.29.3（内置 click，无独立 click 包）/ PyYAML 6.0.4 / pytest 9.2.0 |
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

# CLI（本轮已可用）
.venv\Scripts\llmgw.exe --help
.venv\Scripts\llmgw.exe config llmgw.example.yaml
.venv\Scripts\llmgw.exe chat "你好" --config llmgw.example.yaml --no-record
.venv\Scripts\llmgw.exe doctor                    # 健康退 0 / 有问题退 3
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
| 业务调用数据 | **仍无真实业务数据** | `~/.llmgw/llmgw.db` 仍不存在。本轮 `chat` 只写过 scratchpad 下的临时库（fake 厂商） |

> 探测脚本本体未进入仓库，仍在 `C:\Users\bin\Documents\ChatGPT\boss\llmgw\probes\`（`validate_config.py`、`probe_usage.py`、`fake_routing_demo.py`）。本轮额外写过一次性补测脚本到会话 scratchpad（`probe_full_hit.py`），**不可依赖**，重启会清理。

---

## 7. 需要带到另一个工作区的内容

**必须带（源码与规格，均为已跟踪文件）**：

- `src/llmgw/` 全部（15 个文件：12 个模块 + `providers/` 包文件 + `cli.py` + `__main__.py`）
- `tests/` 全部（19 个测试文件 + 3 个夹具）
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
.venv\Scripts\python.exe -m pytest        # 期望 151 passed
```

---

## 8. 下一步（建议顺序）

1. ~~补 `cli.py`~~ ✅ 已完成（本轮，见 §3.5）。
2. ~~补 `README.md`~~ ✅ 已完成（配置 / 运行 / 已知局限 / 目录）。
3. 提交本轮改动（`cli.py`、`__main__.py`、`test_cli.py`、`README.md`、`pyproject.toml`、`HANDOFF.md`）。
4. 用真实 `llmgw.yaml` 跑一次 `llmgw chat`，让 `~/.llmgw/llmgw.db` 第一次出现真实业务数据；
   再跑 `llmgw doctor` 确认真实数据下计价健康。
5. **降级 22 个文件的格式差异**（可选）：`ruff format src tests`，纯粹为一致性。本轮只格式化了新增文件。
6. 之后按 `plan.md`：缓存（B）→ gate/cascade（C）→ 看板（D）→ 收尾（E）。
7. Anthropic：拿到有效 key 后重跑 `probes/probe_usage.py`，用真实响应覆盖构造夹具。

---

## 9. 原始结果位置

| 结果 | 位置 |
|---|---|
| pytest 输出存档 | `artifacts/handoff/pytest.txt`（本轮已更新：HEAD `465f8a6` + 未提交改动，`151 passed`） |
| 实现期决策与冲突记录 | `NOTES.md`（8 条） |
| 规格 / 计划 | `spec.md`、`plan.md` |
| 探针脚本 | 仓库外：`C:\Users\bin\Documents\ChatGPT\boss\llmgw\probes\` |

**本轮实际观察到的输出（未经改写）**：

```
$ .venv/Scripts/python.exe -m pytest
........................................................................ [ 47%]
........................................................................ [ 95%]
.......                                                                  [100%]
151 passed in 3.04s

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
 Usage: llmgw [OPTIONS] COMMAND [ARGS]...
 Commands: chat / doctor / config
(退出码 0)

$ .venv/Scripts/llmgw.exe chat "你好" --config <scratchpad>/fake_cli.yaml --db <scratchpad>/cli_probe.db --verbose
fake response
--- task=_default group=cheap dep=cheap-b model=fake-small
用量: input=1 cache_read=0 cache_write=0 output=1
成本: $0.00006000 | fallback=False depth=0 | 16ms
落库: <scratchpad>/cli_probe.db
(退出码 0；calls 1 行、attempts 1 行)

$ .venv/Scripts/llmgw.exe doctor --db <scratchpad>/bad.db
发现 3 类问题（no_usage / missing_price / 静默零成本）
结论：不健康（退出码 3）
```

---

## 10. 待确认事项（无法核实，不做补造）

- [ ] `examples/basic.py` 在 DeepSeek 上的结果只在本会话中见过一次（2026-12-07 打印 `input=8/output=34`），**本轮未重跑**，无法确认 key 是否仍有效、余额是否充足。
- [ ] 本轮将 `.env` 中的 key 视为可用但未实际调用；key 是明文出现在对话中的，**建议吊销**。
- [ ] `~/.llmgw/llmgw.db` 从未创建，说明**没有任何一次 `Gateway.chat` 用真实厂商落库过**（本轮 fake 调用只写 scratchpad 临时库；`examples/basic.py` 直接调 provider，不走 Gateway）。
- [ ] 系统 `python` 是 3.10.7；`make`、`mingw32-make`、`gmake` 均不在 PATH（本轮已查）。
- [ ] `git remote` 为空，仓库无备份到远端。
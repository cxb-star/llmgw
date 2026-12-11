# 版本记录（按 hash）

仓库首次公开推送时的完整历史。每个提交都标注了**实际做了什么**与**验证结果**，
不写"预期"或"应当"。测试数字来自 `.venv\Scripts\python.exe -m pytest` 现场输出。

当前 `main` = `13ed8e8`，226 passed。

---

## 逐提交详情

### `ded8fe5` — T1.1–T1.4 基础骨架
模型、配置、provider、网关、存储、计价的第一版。

- `models.py`：Message / ChatRequest / Usage / FailureInfo / Attempt / ChatResponse / Decision
- `config.py`：pydantic 配置模型 + 六项启动校验 + fallback 目标解析
- `providers/`：`base`（协议与错误分类）、`openai_compat`、`anthropic`、`fake`
- `gateway.py`：最小 `chat()` 流程
- `store.py`：四表 schema（`calls` / `attempts` / `cooldowns` / `routing_events`），同事务写
- `pricing.py`：美元/百万 token → 每 token 换算，`compute_cost` 返回 `cost_status`
- 测试 111 条

### `6c61535` — T1.5–T1.7 重试 / 冷却 / fallback
- `decide()` 九条决策规则（纯函数，可单元测试）
- `compute_wait()`：能换部署就不睡；否则守 `Retry-After`（封顶）；再否则指数退避 + 抖动
- `CooldownManager`：`cooling → probing → healthy` 状态机，探测失败指数升级（封顶 300s）
- `RetryRunner`：组内重试 + 跨组 fallback，`visited` 防环、`max_fallbacks` 限深
- 探针三组断言：A 重试换部署 / B 超长直跳 / C 全冷却抛 `AllCooledDown`

**已调和的规格冲突**：规格规则 6 写"`healthy_left == 0` → fallback"，但单部署重试
要求守 `Retry-After` 再试一次。实现改为"`healthy_left == 0` **且当前部署已冷却**"才
fallback，否则仍重试。见 `NOTES.md`。

### `2b2ba79` — T1.8 Anthropic 适配器与工厂
- `anthropic.py`：`system` 提升到顶层参数、`content` 块拼接、`anthropic-version` 头
- usage **直接映射不做减法**（`input_tokens` 本身不含缓存读写），与 OpenAI 兼容类相反
- `factory.py`：按配置建 provider，key 只读环境变量，`only=` 支持"只对被用到的 provider 报错"
- usage 夹具 3 份

**未验证**：Anthropic 真实调用从未成功。探针 key 返回 401，`usage_anthropic.json`
是**构造数据**（文件内含 `_note`），适配器只有 `httpx.MockTransport` 覆盖。

### `eeb34cc` — 环境加载与首次真实调用
- `env.py`：零依赖 `.env` 读取器，已存在的环境变量优先
- `Makefile` 自动探测 `.venv`
- DeepSeek 真实调用跑通一次：`input_tokens=8, output_tokens=34`，`cost_status=ok`
- 缓存口径实测两次：1024+182=1206；4992+214=5206，独立验证"减法"归一化

### `eb53f60` — 规格与计划文档
`spec.md`（164 行）、`plan.md`（124 行）：硬规则、边界、验收口径、五阶段计划。

### `465f8a6` — HANDOFF 重写
按**实际核实过**的状态重写交接文档；未实测的一律标"待确认"，不补造。
同时把 `artifacts/handoff/pytest.txt` 换成带时间戳/HEAD/版本的完整输出。

### `b656aca` — CLI 入口（阶段 A，门 A）
修复"包声明了入口点但模块不存在"：`llmgw --help` 原本直接抛 `ModuleNotFoundError`。

- `cli.py`：`chat` / `doctor` / `config`；不带子命令时走 `chat`
- `__main__.py`：`python -m llmgw`
- `doctor`：4 条计价异常检查，健康退 0、有问题退 3，`--json` 供 CI
- 退出码约定：0 正常 / 1 配置或调用错误 / 3 体检查出问题
- 测试 151 条（+12）

**验证**：`llmgw --help` 退 0；`chat` 用 fake 跑通并落库；`doctor` 健康库退 0、
构造的异常库退 3。

### `c4b150a` — 接线 5 个"假开关"
这些字段**配置里写了、代码从不读取**，使用者会误以为能力已开。

| 字段 | 改动 |
|---|---|
| `cache.enabled` | 原先从未读取且默认 `true` → 默认 `false` |
| `router.connect_timeout_s` | 从未读取 → 传入适配器，拆成 `httpx.Timeout(total, connect=...)` |
| `tasks.*.timeout_s` | 从未读取 → `task_timeout_s()` 解析并透传 |
| `tasks.*.fallbacks` | 解析了但不参与路由 → 任务级优先，与 router 表合并去重 |
| `ProviderResult.provider_cost` | 永远为 None，`provider_reported` 产不出 → 读厂商 `cost` 字段，计价优先采用 |

示例配置的 `cache.enabled` 原为 `true`，正是被新校验抓出来的。测试 170 条（+19）。

### `8ad67b8` — 阶段 B 缓存（门 B）
- `cache.py`：本地精确缓存。键 = 任务 + 组 + 消息 + `temperature`/`max_tokens`/`response_format`；
  `metadata` 不参与
- 命中只写一行 `calls`（`local_cache_hit=1`、`cost_usd=0`、`saved_usd` 记省下的钱），
  **不写 `attempts`** —— 该表的定义是"每次真实请求"
- `missing_price` / `no_usage` 的结果**不入缓存**，否则一次计价异常会被固化到后续所有命中
- `prompt_builder.py`：固定内容在前、可变内容在后；检测日期 / UUID / 时间戳混入系统提示
- `calls` 新增 `saved_usd`，`store._migrate()` 用 `ALTER TABLE` 幂等补列，老库无需重建
- 测试 195 条（+25）

**验证**：CLI 连跑 3 次，第 2、3 次打印 `[本地缓存命中]`、成本 `$0.00000000`；
`doctor` 报 `本地缓存命中 2/3 次（66.7%）`。

### `c8470d3` — 阶段 C 路由策略（门 C）
- `routing.py`：`single` / `gate` / `cascade` 三策略
- `gate`：便宜模型先判难度，`easy` 留便宜组、`hard` 升强组；判定本身是一次真实调用，
  记 `stage=gate`，成本与主调用分开；判定失败按 **hard** 保守处理；`gate_chars` 限制判定输入
- `cascade`：便宜组先答，`json_valid` 校验（支持 ```json 围栏），不过再升级；升级后不再校验
- `Attempt.stage` 与 `attempts.stage` 列（幂等迁移）
- 策略层只决定走哪一组，重试/fallback 仍由 `RetryRunner` 统一执行
- 测试 226 条（+31）

**验证**：CLI 实跑三种策略，路由分别为 `single:cheap` / `gate:hard->strong` /
`cascade:cheap->strong`。

### `13ed8e8` — 公开前的隐私清理
`HANDOFF.md` / `NOTES.md` / `plan.md` 含本机绝对路径（用户名与私有目录名），
改为占位符。无功能改动，226 passed 不变。

---

## 尚未完成

| 项 | 状态 |
|---|---|
| `report.py` 成本看板 | ❌ 未创建，11 个面板均无 |
| `proxy.py` 本地代理 | ❌ 未创建（可选能力） |
| Anthropic 真实调用 | ❌ 从未成功，夹具是构造的 |
| 真实 `llmgw.yaml` | ❌ 只有示例配置，模型名是占位符 |
| 真实业务落库 | ❌ `~/.llmgw/llmgw.db` 不存在 |

## 已知局限

- 冷却的失败计数窗口在内存，重启清零；冷却**状态**落 SQLite（跨进程可见）
- 失败请求通常拿不到用量，该次成本会被低估为 0（`cost_status=no_usage` 标出）
- `gate` 的判定会多花一次调用；`gate_chars` 太小可能导致判定不准
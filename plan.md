# llmgw · 实施计划（PLAN）

版本：v1.0 ｜ 对应规格：`specs/llmgw/spec.md` ｜ 工期：6 个工作日
本文件只讲阶段、产出物与验收门，不含实现代码。

---

## 0. 起点（2026-12-08 核对结果，工作目录 `C:\Users\bin\Desktop\llmgw`）

| 已有 | 状态 |
|---|---|
| `config.py` | 配置模型 + 六项启动校验 + fallback 目标解析 |
| `models.py` | 请求/响应/用量/失败类型/成本状态等数据契约 |
| `resilience.py` | `AllModelsFailed` / `DeadlineExceeded` / `AllCooledDown` / `GiveUp` |
| `providers/` | `base`、`openai_compat`、`anthropic`、`fake`、`factory`（key 只读环境变量） |
| 决策与冷却 | 九条规则、等待计算、冷却状态机（半开探测、指数升级）均已实现并有测试 |
| `gateway.py` | `run_group` / `run_with_fallbacks` / `chat`；**`gateway.py:152` 对非 `single` 策略直接抛错** |
| `pricing.py` / `store.py` | 四类 token 计价与 `cost_status`；四表落库，默认 `~/.llmgw/llmgw.db` |
| 测试 | `pytest`：**139 passed**（Python 3.11.6） |
| 真实调用 | DeepSeek 已跑通（`examples/basic.py`），用量口径做过两次独立验证 |

**未创建**：`cache`、`prompt_builder`、`report`（看板）、`doctor`、`proxy`、**`cli`**。
**已知断点**：`pyproject.toml` 声明 `llmgw = "llmgw.cli:app"` 且 venv 已生成 `llmgw.exe`，但 `llmgw.cli` 模块不存在，`llmgw --help` 直接抛 `ModuleNotFoundError`。

**首要动作**：补 `cli.py`。当前"库能跑"只有测试能证明，使用者无法从命令行验证；CLI 缺失的优先级高于 gate/cascade。

---

## 1. 阶段划分

### 阶段 A：补齐命令行入口（Day 1，约 1 天）

当前最刺眼的缺口：包声明了入口点，模块却不存在。

- 写 `cli.py`，实现 `llmgw chat`（一次性调用，打印文本 + 用量 + 成本 + 最终组）。
- 实现 `llmgw doctor`：扫描 `cost_status` 异常、缺价格、价格与用量不匹配，输出问题清单并非零退出。
- 统一 CLI 的配置路径解析与错误输出（配置错误给出可定位信息，退出码 1）。
- 修 `README.md`：当前只有两行安装说明，需补配置、运行、看板三节。

**门 A**：`llmgw --help` 正常；`llmgw chat` 用 fake 厂商跑通一次调用并落库；`llmgw doctor` 在健康的库上退 0、在构造的异常库上非零退出。

### 阶段 B：缓存与前缀（Day 2，约 1 天）

- `cache.py`：本地精确缓存，键由任务、组、消息内容、关键参数共同决定；TTL。
- `prompt_builder`：固定内容（系统提示、画像）必须前置，保证前缀缓存可命中。
- 前缀污染检测：可变内容混进固定段时报警。
- 把本地缓存命中率与成本节省写入数据库，供看板读取。

**门 B**：命中率可从数据库复算；污染检测能被构造用例触发；同一提示词两次调用，第二次命中缓存且成本为 0。

### 阶段 C：路由策略（Day 3，约 1 天）

- 解除 `gateway.py:152` 对非 `single` 的限制。
- `gate`：便宜模型先判难易，按判定结果路由；记录 gate 自身的 token 与成本。
- `cascade`：便宜先答 → 校验器（如 JSON 合法性）→ 不通过升级；记录升级原因。
- 任务名 → 策略映射解析；未配置任务走默认策略。

**门 C**：三种策略各有端到端测试；`gate` 与 `cascade` 的升级路径可被 fake 厂商断言；同一任务切换策略只需改配置。

### 阶段 D：看板（Day 4，约 1 天）

- 单文件本地 HTML 看板（离线，图表库用本地副本）：11 个面板，至少含每日花费、按任务花费、fallback 流向、冷却时间线、计价健康度、缓存命中率、gate 效益。
- 只读 SQLite，不提供任何写入入口。

**门 D**：打开 HTML 即可看到真实数据库的数据；断网可用。

### 阶段 E：可选能力与收尾（Day 5，约定为 1 天，可裁）

- 可选：OpenAI 兼容本地代理（只绑 `127.0.0.1`）、价格快照同步。
- README：启动方式、配置说明、已知局限（失败请求成本低估、冷却计数窗口在内存）。
- 若拿不到有效 Anthropic key：重跑 `probes/probe_usage.py` 仍失败时，保留构造夹具并在 README 中明写"Anthropic 口径未实测"。

**门 E**：README 的已知局限与实际行为一致；可选能力若实现，代理确实只监听回环地址。

---

## 2. 依赖与顺序

```
A 命令行 ──> B 缓存 ──> C 路由 ──> D 看板 ──> E 收尾
```

- A 是硬前提：没有 CLI，后续任何能力都无法被使用者亲自验证。
- C 先于 D：看板的"gate 效益"面板需要策略落地后的数据。
- D 只读数据库，可与 E 并行，但必须在 C 的门通过后才算完成。

---

## 3. 交付物清单

| 类型 | 内容 |
|---|---|
| 代码 | `cli`、`doctor`、`cache`、`prompt_builder`、`gate`/`cascade` 策略、`report`（看板）；可选 `proxy` |
| 配置 | `llmgw.example.yaml` 与真实 `llmgw.yaml` 保持同构；只含环境变量名 |
| 测试 | 策略、缓存、doctor 退出码、CLI 冒烟 |
| 夹具 | 每厂商真实 usage 响应（Anthropic 待有效 key）；前缀缓存对照实验输出 |
| 文档 | README（启动/配置/局限）、看板使用说明 |

---

## 4. 明确不做（与规格 §3.2 一致）

流式、函数调用透传、多租户鉴权、分布式部署、语义缓存、预算路由。评审时若出现这些内容的实现，按超出范围处理。

---

## 5. 风险与对策

| 风险 | 对策 | 触发信号 |
|---|---|---|
| 入口点与模块不一致 | 阶段 A 以 `llmgw --help` 为门 | 装完后命令直接抛 ImportError |
| 用量口径混用 | 以夹具为准，归一化集中在一个地方 | 同一厂商两次调用 token 总数对不上 |
| 缓存"假命中" | 前缀污染检测 + 命中率面板 | 配了缓存但命中率长期为 0 |
| 计价静默为 0 | `free: true` 强制声明 + `doctor` | 看板出现价格为 0 的部署 |
| Anthropic 口径未实测 | 夹具内标注 + README 明写 | 只有构造数据却当作已验证 |

---

## 6. 人工准备（不可跳过）

1. 在 `llmgw.yaml` 填真实模型名与单价（美元/百万 token）。
2. 用真实 key 调一次，把响应原文存为 `tests/fixtures/usage_<provider>.json`（至少 3 份，覆盖有缓存命中与无命中两种）。DeepSeek 已完成；**Anthropic 尚无有效 key，现有夹具是构造的**。
3. 跑一次前缀缓存对照实验，把两次调用的用量与命中率记进夹具目录。
4. 确认 `LLMGW_HOME` 位置，并在 `.gitignore` 中排除数据库与缓存目录（`*.db` 已排除）。
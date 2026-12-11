# llmgw

LLM 模型网关 + 成本看板。业务层只说"做 X 任务"，网关负责选模型、处理故障（重试 / fallback / 冷却）、
算清成本。规格见 [`spec.md`](spec.md)，实施计划见 [`plan.md`](plan.md)，实现期决策见 [`NOTES.md`](NOTES.md)。

## 安装

要求 Python ≥ 3.11（本机系统 `python` 是 3.10.7，不要用；用 venv 里的）。

```powershell
py -3.11 -m venv .venv
.venv\Scripts\python.exe -m pip install -e ".[dev]"
.venv\Scripts\python.exe -m pytest        # 151 passed
```

本机没有 `make`；`make test` 可替换为上面的 pytest 命令。

## 配置

密钥只从环境变量读取，配置文件只写变量名。本地开发可在项目根放 `.env`（已 gitignore），
已存在的环境变量优先。

```powershell
copy llmgw.example.yaml llmgw.yaml       # 然后填真实模型名与单价（USD / 百万 token）
.venv\Scripts\llmgw.exe config llmgw.yaml            # 只读校验
.venv\Scripts\llmgw.exe config llmgw.yaml --check-env  # 顺带检查 key 已设置
```

价格为 0 必须显式写 `free: true`，否则加载直接失败。数据库默认在 `~/.llmgw/llmgw.db`，
可用环境变量 `LLMGW_HOME` 或 `--db` 覆盖。

## 运行

```powershell
# 一次调用（落库）
.venv\Scripts\llmgw.exe chat "你好" --task _default --attempts --verbose

# 指定配置 / 数据库
.venv\Scripts\llmgw.exe chat "hi" --config llmgw.yaml --db .\calls.db

# 只调用不落库（排障）
.venv\Scripts\llmgw.exe chat "hi" --no-record

# 体检：只读扫描计价异常；健康退 0，有问题退 3（可挂 CI）
.venv\Scripts\llmgw.exe doctor
.venv\Scripts\llmgw.exe doctor --json
```

`llmgw` 不带子命令时按 `chat` 处理（`llmgw "你好"`），`llmgw` 单独执行显示帮助。
也可以用 `python -m llmgw ...`。

退出码：`0` 正常 · `1` 配置或调用错误 · `3` `doctor` 发现问题。

## 离线验证（不花钱、不出网）

```powershell
.venv\Scripts\python.exe -m pytest
.venv\Scripts\python.exe examples\fake_demo.py
```

## 路由策略

任务在 `tasks` 里选策略，业务调用方不需要知道用的是哪种。

| 策略 | 行为 | 配置字段 |
|---|---|---|
| `single` | 固定一组 | `primary` |
| `gate` | 便宜模型先判 difficulty，简单留便宜组，困难升级 | `gate_model` / `easy_model` / `hard_model` |
| `cascade` | 便宜组先答，校验不过再升级 | `first` / `escalate_to` / `validator` |

- `gate` 的判定本身是一次真实调用，单独记 `stage=gate`，成本与主调用分开
- 判定失败时按"困难"保守处理——宁可多花钱，也不把难题交给便宜模型
- `gate_chars`（默认 800）限制判定只看用户内容的前 N 个字符，避免判定比正式调用还贵
- `cascade` 目前只支持 `validator: json_valid`；升级后不再校验，避免死循环
- 升级与判定都会写 `routing_events`，看板可据此算 gate 效益

## 缓存

`llmgw.yaml` 里 `cache.enabled: true` 打开本地精确缓存：键由任务、组、消息内容与
`temperature` / `max_tokens` / `response_format` 决定，`metadata` 不参与。

- 命中：返回同一结果，`cost_usd=0`，`calls.local_cache_hit=1`、`saved_usd` 记省下的钱
- 不写 `attempts`（那表的定义是"每次真实请求"）
- 失败与计价不完整的结果不缓存
- `llmgw doctor` 会打印命中率与累计节省
- 单次调用可传 `cache=False` 绕过

`prompt_builder` 负责前缀：固定内容（系统提示）排在前，可变内容排在后。系统提示里
混入日期、UUID、时间戳会破坏厂商前缀缓存，`llmgw chat --system ...` 会直接提示。

## 已知局限

- **Anthropic 口径未实测**：探针 key 返回 401，`tests/fixtures/usage_anthropic.json` 是构造数据
  （文件内有 `_note`），适配器只有 `httpx.MockTransport` 覆盖。拿到有效 key 后重跑 `probes/probe_usage.py`
  并用真实响应覆盖夹具。
- **本地缓存默认关闭**：`cache.enabled` 默认为 `false`。打开后命中即 0 成本、不写
  `attempts`（没有真实请求），只在 `calls` 记一行并写 `saved_usd`。计价不完整
  （`missing_price` / `no_usage`）的结果不进缓存。
- **无看板**：`report.py` 未创建；`doctor` 目前只做计价健康度检查。
- 失败请求的成本会被低估（失败调用通常没有 usage）。
- 冷却的计数窗口在内存，状态落 SQLite；跨进程可见的是冷却状态，不是失败计数。
- 仓库里没有真实 `llmgw.yaml`，只有 `llmgw.example.yaml`（示例值）。

## 目录

```
src/llmgw/            config / models / resilience / gateway / store / pricing / env / cli
src/llmgw/providers/  base / openai_compat / anthropic / fake / factory
tests/                19 个测试文件 + fixtures
examples/             basic.py（真实调用）、fake_demo.py（离线演示）
artifacts/handoff/    验收输出存档
```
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

## 已知局限

- **Anthropic 口径未实测**：探针 key 返回 401，`tests/fixtures/usage_anthropic.json` 是构造数据
  （文件内有 `_note`），适配器只有 `httpx.MockTransport` 覆盖。拿到有效 key 后重跑 `probes/probe_usage.py`
  并用真实响应覆盖夹具。
- **只支持 `single` 策略**：`gate` / `cascade` 尚未实现，`gateway.py` 对非 `single` 直接报错。
- **无本地缓存**：`cache.py` / `prompt_builder` 未创建。为免误解，`cache.enabled: true`
  现在会被配置校验直接拒绝（要么接线、要么明确写 `false`），不会假装已开启。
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
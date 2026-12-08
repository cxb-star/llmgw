# 操作码：llmgw · 下一步

> **本文件怎么用**：把它作为新会话的第一条消息整段粘贴。你是接续会话，不要重新设计，不要改规格。
> 先按 §2 跑两条验证命令，确认 §3 的现场事实仍然成立；不成立就停下来说明差异，不要继续。

---

## 1. 目标与边界

**本步目标**：让 `llmgw` 从"库可用"变成"命令行可用"——`llmgw --help` 能跑，`llmgw chat` 能用，`llmgw doctor` 能查出计价异常。

**不做什么**（本步明确排除，不要顺手做）：
- 不实现 `gate` / `cascade` 策略（那是下一步）
- 不做看板 HTML、不做本地代理
- 不动 `config.py` / `decision.py` / `cooldown.py` / `store.py` 的既有语义
- 不新增依赖；不改 `pyproject.toml` 的 `requires-python`

**规格依据**：同目录 `spec.md`（§4 权限、§5 能力、§6 配置）；阶段划分见 `plan.md` 阶段 A。

---

## 2. 环境（照抄，别猜）

| 项 | 值 |
|---|---|
| 项目目录 | `C:\Users\bin\Desktop\llmgw` |
| 解释器 | `C:\Users\bin\Desktop\llmgw\.venv\Scripts\python.exe`（**Python 3.11.6**） |
| 系统默认 python | 3.10.7，**不满足** `requires-python >= 3.11`，不要用它 |
| 分支 | `main`，工作区干净 |

**第一条命令（必跑）**：

```powershell
cd C:\Users\bin\Desktop\llmgw; .venv\Scripts\python.exe -m pytest -q
```

期望：`139 passed`。

**第二条命令（必跑，用来确认缺口还在）**：

```powershell
cd C:\Users\bin\Desktop\llmgw; .venv\Scripts\python.exe -c "import llmgw.cli"
```

期望（2026-12-08 实测）：`ModuleNotFoundError: No module named 'llmgw.cli'`。
如果这条**不再报错**，说明有人已经补过 CLI——停下来先读 `src/llmgw/cli.py`，不要覆盖。

---

## 3. 现场事实（2026-12-08 已核实）

**已实现且有测试**：配置加载与六项校验、故障分类、九条决策规则、重试与等待（含 Retry-After）、fallback 三类与防环、冷却状态机（半开探测 + 指数升级）、四类 token 计价与 `cost_status`、四表落库、provider 工厂（`providers/factory.py`）、`openai_compat` / `anthropic` / `fake` 三个适配器。

**四个硬事实**：
1. `pyproject.toml` 声明了 `llmgw = "llmgw.cli:app"`，venv 里也生成了 `llmgw.exe`，但**模块不存在**，入口点是坏的。
2. `src/llmgw/gateway.py:152` 对非 `single` 策略直接抛 `ConfigError`。
3. 没有 `cache.py`、`prompt_builder`、`report`（看板）、`doctor`、`proxy`。
4. `tests/fixtures/usage_anthropic.json` 是**构造的**，不是实跑抓包（探针 key 返回 401）；文件内有 `_note` 标注。DeepSeek 的夹具是真实的，且做过两次独立验证。

**环境事实**：`.env` 已存在且已 gitignore，只含 `DEEPSEEK_API_KEY` / `DEEPSEEK_MODEL` / `DEEPSEEK_BASE_URL`。**不要读取、打印、提交其中的值。** `~/.llmgw` 不存在，当前机器上没有通过默认路径产生的调用记录。

**测试输出存档**：`artifacts/handoff/pytest.txt`。

---

## 4. 本步要做的事（按顺序，做完一项再下一项）

### 4.1 新增 `src/llmgw/cli.py`

用 `typer`（已在依赖里）。至少两个命令：

| 命令 | 行为 |
|---|---|
| `llmgw chat` | 读配置 → 构造 `ChatRequest` → 调 `Gateway.chat` → 打印文本、最终组、用量、成本、`cost_status` |
| `llmgw doctor` | 只读扫描数据库，列出 `cost_status != ok` 的记录与缺价格的部署；有异常时非零退出 |

要求：
- 配置路径用 `--config` 指定，默认当前目录 `llmgw.yaml`；不存在时给可定位报错，退出码 1。
- 配置错误（含"价格为 0 但没写 `free: true`"）沿用 `config.py` 既有校验，不要另写一套。
- `doctor` **只读**，不得写入数据库。
- 退出码约定：成功 0；配置/工具错误 1；`doctor` 发现计价异常用非零（建议 2，与 1 区分）。

### 4.2 修 `README.md`

当前只有两行安装说明。补三节：配置（`llmgw.yaml` 每段一句话）、运行（`chat` / `doctor` 示例）、已知局限（失败请求成本低估为 0；冷却计数窗口在内存、状态在 SQLite）。

### 4.3 补测试

- CLI 冒烟：`--help` 退出 0；`chat` 用 `FakeProvider` 跑通一次并落库；配置缺失时退出 1。
- `doctor`：健康库退 0；构造一条 `cost_status=missing_price` 的记录后非零退出。

---

## 5. 完成标准（逐条跑，别口头声明）

```powershell
cd C:\Users\bin\Desktop\llmgw
.venv\Scripts\python.exe -m pytest -q
.venv\Scripts\llmgw.exe --help
.venv\Scripts\llmgw.exe doctor
```

1. `pytest` 全绿，且总数 **大于 139**（新增了 CLI 测试）。
2. `llmgw --help` 正常列出命令，退出 0。
3. `llmgw doctor` 在健康库上退出 0。
4. 在"价格为 0 未声明 `free: true`"的配置上，`chat` 启动即失败并指出具体位置。

---

## 6. 卡住时怎么办

| 现象 | 处理 |
|---|---|
| `llmgw.exe` 仍报 `No module named llmgw.cli` | 检查文件名与函数名必须是 `cli.py` + `app`；`pyproject.toml` 的入口点不要改 |
| `typer` 版本行为不一致 | 以 `pyproject.toml` 里已锁的 `typer>=0.12` 为准，不要升级 |
| 想连真实厂商验证 | 只有在用户明确同意后才跑；否则一律用 `FakeProvider`，不花钱、不出网 |
| 想顺手做 gate/cascade | 停。那是下一步，本步验收不含它 |

---

## 7. 结束时必须更新

1. 把本轮 `pytest` 输出覆盖到 `artifacts/handoff/pytest.txt`。
2. 更新本文件 §3（现场事实）与 §5（完成标准），把已完成的项移出待办。
3. 在 `NOTES.md` 追加一段：本轮做了什么、有什么与预期不符的发现。
4. 提交前确认：没有密钥进入任何被跟踪文件；`.db`、`report.html` 仍被 gitignore。
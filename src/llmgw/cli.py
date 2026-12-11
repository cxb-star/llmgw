"""命令行入口（plan.md 阶段 A）。

- ``llmgw chat``：一次调用。路由 → 重试/fallback → 计价 → 落库，打印文本/用量/成本/最终组。
- ``llmgw doctor``：只读扫描数据库里的计价异常与冷却残留（spec §3.1），有问题非零退出。
- ``llmgw config``：只读校验配置文件。

退出码：0 正常；1 配置/运行错误；3 ``doctor`` 发现问题（可挂 CI）。
"""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import typer
from pydantic import ValidationError
from typer.core import TyperGroup

from llmgw.config import ConfigError, LLMGWConfig, load_config
from llmgw.env import load_dotenv
from llmgw.gateway import Gateway
from llmgw.models import ChatRequest, Message
from llmgw.prompt_builder import check_prefix_pollution
from llmgw.providers.base import ProviderError
from llmgw.providers.factory import build_providers, used_providers
from llmgw.resilience import AllCooledDown, AllModelsFailed, DeadlineExceeded
from llmgw.store import Store, default_db_path

DEFAULT_CONFIG = "llmgw.yaml"
EXAMPLE_CONFIG = "llmgw.example.yaml"

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_UNHEALTHY = 3


class _DefaultCommandGroup(TyperGroup):
    """``llmgw "你好"`` / ``llmgw --task x "你好"`` 都走 ``chat``；``llmgw`` 单独执行显示帮助。"""

    def parse_args(self, ctx, args):  # noqa: ANN001, ANN201 - typer 内部协议
        if not args:
            return super().parse_args(ctx, ["--help"])
        known = {"--help", "-h", "--version"} | set(self.list_commands(ctx))
        if args[0] not in known:
            args = ["chat", *args]
        return super().parse_args(ctx, args)


app = typer.Typer(
    cls=_DefaultCommandGroup,
    add_completion=False,
    no_args_is_help=False,
    help="LLM 网关：选模型、处理故障、算清成本。",
)


# --------------------------------------------------------------------------
# 公共：路径、错误输出
# --------------------------------------------------------------------------


def _fail(message: str, code: int = EXIT_ERROR) -> None:
    typer.echo(message, err=True)
    raise typer.Exit(code=code)


def _resolve_config(path: Path | None) -> Path:
    """显式路径优先；否则当前目录的 ``llmgw.yaml``；都没有就给出可操作提示。"""
    if path is not None:
        if not path.exists():
            raise ConfigError([f"找不到配置文件: {path}"])
        return path
    candidate = Path.cwd() / DEFAULT_CONFIG
    if candidate.exists():
        return candidate
    raise ConfigError(
        [
            f"当前目录没有 {DEFAULT_CONFIG}，也没有用 --config 指定",
            f"可从示例复制后填真实模型名与单价: copy {EXAMPLE_CONFIG} {DEFAULT_CONFIG}",
        ]
    )


def _db_path(path: Path | None) -> Path:
    return Path(path) if path else default_db_path()


def _load(path: Path | None, *, check_env: bool = True) -> tuple[LLMGWConfig, Path]:
    """读 .env → 加载校验配置 → （可选）构建 provider，只对被用到的 provider 检查 key。"""
    load_dotenv()  # 已存在的环境变量优先
    try:
        resolved = _resolve_config(path)
        cfg = load_config(resolved)
        if check_env:
            build_providers(cfg, only=used_providers(cfg))
    except FileNotFoundError as e:
        _fail(str(e))
    except ConfigError as e:
        _fail(str(e))
    return cfg, resolved


# --------------------------------------------------------------------------
# chat
# --------------------------------------------------------------------------


@app.command()
def chat(
    message: str = typer.Argument("", help="用户消息；用 --messages-file 时可省略"),
    task: str = typer.Option("_default", "--task", "-t", help="任务名，决定路由与统计"),
    system: str | None = typer.Option(None, "--system", "-s", help="系统提示"),
    temperature: float = typer.Option(0.0, "--temperature", help="采样温度"),
    max_tokens: int = typer.Option(1024, "--max-tokens", help="输出上限"),
    json_mode: bool = typer.Option(False, "--json", help="要求 JSON 输出"),
    messages_file: Path | None = typer.Option(
        None, "--messages-file", help="从 JSON 文件读 messages 数组，覆盖 MESSAGE"
    ),
    config: Path | None = typer.Option(
        None, "--config", "-c", help=f"配置文件（默认 ./{DEFAULT_CONFIG}）"
    ),
    db: Path | None = typer.Option(None, "--db", help="SQLite 路径（默认 ~/.llmgw/llmgw.db）"),
    show_attempts: bool = typer.Option(False, "--attempts", help="逐条打印每次尝试"),
    no_record: bool = typer.Option(False, "--no-record", help="只调用不落库（排障用）"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="额外输出配置与落库位置"),
) -> None:
    """一次调用：路由 → 重试/fallback → 计价 → 落库。"""
    cfg, cfg_path = _load(config)
    try:
        req = _build_request(
            task=task,
            message=message,
            system=system,
            temperature=temperature,
            max_tokens=max_tokens,
            json_mode=json_mode,
            messages_file=messages_file,
        )
    except ConfigError as e:
        _fail(str(e))

    db_path = _db_path(db)
    if task not in cfg.tasks and "_default" in cfg.tasks:
        # 路由行为不变（未列出的任务走 _default），但拼错任务名会污染统计，提示一下
        typer.echo(f"注意: 任务 '{task}' 未在配置中，按 _default 路由", err=True)
    if verbose:
        typer.echo(f"配置: {cfg_path} | 任务: {task}", err=True)

    if no_record:
        # 落库关闭时给一个临时库：Gateway 需要 Store，但用完即弃
        scratch = Path(tempfile.mkdtemp(prefix="llmgw-")) / "ephemeral.db"
        store = Store(scratch)
    else:
        store = Store(db_path)

    gw = Gateway(cfg, providers=build_providers(cfg, only=used_providers(cfg)), store=store)
    try:
        resp = gw.chat(req)
    except (AllModelsFailed, AllCooledDown, DeadlineExceeded, ProviderError, ConfigError) as e:
        _fail(f"调用失败: {_explain(e)}")

    typer.echo(resp.text)
    u = resp.usage
    cache_tag = " [本地缓存命中]" if resp.local_cache_hit else ""
    typer.echo(
        f"\n--- task={req.task} group={resp.final_group} dep={resp.final_deployment_id}"
        f" model={resp.model}{cache_tag}",
        err=True,
    )
    typer.echo(
        f"用量: input={u.input_tokens} cache_read={u.cache_read_tokens}"
        f" cache_write={u.cache_write_tokens} output={u.output_tokens}",
        err=True,
    )
    typer.echo(
        f"成本: ${resp.cost_usd:.8f}"
        f" | fallback={resp.fallback_used} depth={resp.fallback_depth}"
        f" | {resp.latency_ms}ms",
        err=True,
    )
    if show_attempts:
        for i, a in enumerate(resp.attempts, 1):
            tag = "ok" if a.ok else f"fail:{a.failure.kind if a.failure else '?'}"
            where = a.group if a.stage == "main" else f"[{a.stage}] {a.group}"
            typer.echo(
                f"  #{i} {where}/{a.deployment_id} retry={a.retry_n} {tag}"
                f" ${a.cost_usd:.8f} {a.latency_ms}ms",
                err=True,
            )
        typer.echo(f"  路由: {resp.route_reason}", err=True)
    if verbose:
        typer.echo(f"落库: {'(未落库)' if no_record else db_path}", err=True)


def _build_request(
    *,
    task: str,
    message: str,
    system: str | None,
    temperature: float,
    max_tokens: int,
    json_mode: bool,
    messages_file: Path | None,
) -> ChatRequest:
    messages: list[Message] = []
    if system:
        messages.append(Message(role="system", content=system))
        for w in check_prefix_pollution(messages):
            typer.echo(f"注意: 系统提示可能破坏前缀缓存 —— {w.reason}", err=True)

    if messages_file is not None:
        try:
            raw = json.loads(messages_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            raise ConfigError([f"读不了 messages 文件 {messages_file}: {e}"]) from e
        if not isinstance(raw, list):
            raise ConfigError([f"{messages_file} 顶层必须是 messages 数组"])
        try:
            messages.extend(Message.model_validate(m) for m in raw)
        except ValidationError as e:
            raise ConfigError([f"{messages_file} 里的 message 不合法: {e}"]) from e
    elif message:
        messages.append(Message(role="user", content=message))
    else:
        raise ConfigError(["给一条消息，或用 --messages-file 指定 messages 文件"])

    return ChatRequest(
        task=task,
        messages=messages,
        temperature=temperature,
        max_tokens=max_tokens,
        response_format="json" if json_mode else "text",
    )


def _explain(e: BaseException) -> str:
    if isinstance(e, AllModelsFailed):
        kinds = [a.failure.kind for a in e.attempts if a.failure]
        return f"所有组都失败（{len(e.attempts)} 次尝试，故障: {', '.join(kinds) or '未知'}）"
    if isinstance(e, AllCooledDown):
        return f"{e}；稍后重试"
    if isinstance(e, DeadlineExceeded):
        return "超过 deadline_s 预算"
    if isinstance(e, ProviderError):
        return f"{e.failure.kind}" + (f" ({e.failure.status})" if e.failure.status else "")
    return str(e)


# --------------------------------------------------------------------------
# doctor（只读）
# --------------------------------------------------------------------------

# 每条都是"能确定是问题"的查询，全部可被构造数据触发。
# (说明, SQL, 取参数的方式)
_DOCTOR_CHECKS: tuple[tuple[str, str], ...] = (
    (
        "成功调用但没有用量（cost_status=no_usage）：厂商没回 usage，成本被记成 0",
        "SELECT COUNT(*) FROM attempts WHERE ok = 1 AND cost_status = 'no_usage' AND ts >= ?",
    ),
    (
        "成功调用但缺少某项价格（cost_status=missing_price）：该价格未配置，成本漏算",
        "SELECT COUNT(*) FROM attempts WHERE ok = 1 AND cost_status = 'missing_price' AND ts >= ?",
    ),
    (
        "成功调用有 token 却成本为 0 且状态为 ok（计价静默为 0）",
        "SELECT COUNT(*) FROM attempts"
        " WHERE ok = 1 AND cost_status = 'ok' AND cost_usd = 0"
        " AND COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0) > 0 AND ts >= ?",
    ),
    (
        "成功调用没有记录 token（input/output 均为空）：账对不上",
        "SELECT COUNT(*) FROM attempts"
        " WHERE ok = 1 AND input_tokens IS NULL AND output_tokens IS NULL AND ts >= ?",
    ),
)


def _iso_days_ago(days: int) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).isoformat()


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return row is not None


def _scan(db_path: Path, window_days: int) -> dict:
    """只读扫描；返回 {findings, notes, totals}。"""
    cutoff = _iso_days_ago(window_days)
    findings: list[dict] = []
    notes: list[str] = []

    try:
        conn = _connect_ro(db_path)
    except sqlite3.Error as e:
        raise ConfigError([f"打不开数据库 {db_path}: {e}"]) from e

    try:
        missing = [t for t in ("calls", "attempts", "cooldowns") if not _table_exists(conn, t)]
        if missing:
            raise ConfigError([f"数据库缺表 {missing}，不像 llmgw 的库: {db_path}"])

        for desc, sql in _DOCTOR_CHECKS:
            n = int(conn.execute(sql, (cutoff,)).fetchone()[0])
            if n:
                findings.append({"check": desc, "count": n})

        status_rows = conn.execute(
            "SELECT cost_status, COUNT(*) AS n FROM attempts"
            " WHERE ok = 1 AND ts >= ? GROUP BY cost_status ORDER BY n DESC",
            (cutoff,),
        ).fetchall()
        if status_rows:
            dist = ", ".join(f"{r['cost_status']}={r['n']}" for r in status_rows)
            notes.append(f"成功尝试的 cost_status 分布: {dist}")

        now = time.time()
        total_calls = int(conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0])
        total_cost = float(
            conn.execute("SELECT COALESCE(SUM(cost_usd), 0) FROM calls").fetchone()[0]
        )
        saved = float(conn.execute("SELECT COALESCE(SUM(saved_usd), 0) FROM calls").fetchone()[0])
        hits = int(
            conn.execute("SELECT COALESCE(SUM(local_cache_hit), 0) FROM calls").fetchone()[0]
        )
        if total_calls:
            notes.append(
                f"本地缓存命中 {hits}/{total_calls} 次"
                f"（{hits / total_calls:.1%}），累计节省 ${saved:.6f}"
            )
        if _table_exists(conn, "cache_entries"):
            entries = int(conn.execute("SELECT COUNT(*) FROM cache_entries").fetchone()[0])
            notes.append(f"缓存条目 {entries} 条")
        active = int(
            conn.execute(
                "SELECT COUNT(*) FROM cooldowns WHERE state = 'cooling' AND until_ts > ?",
                (now,),
            ).fetchone()[0]
        )
        stale = int(
            conn.execute(
                "SELECT COUNT(*) FROM cooldowns WHERE state = 'cooling' AND until_ts <= ?",
                (now,),
            ).fetchone()[0]
        )
        notes.append(f"共 {total_calls} 次调用，累计 ${total_cost:.6f}")
        notes.append(f"冷却中部署 {active} 个；过期残留 {stale} 行（仅提示，不影响正确性）")
    finally:
        conn.close()

    return {"findings": findings, "notes": notes}


@app.command()
def doctor(
    db: Path | None = typer.Option(None, "--db", help="SQLite 路径（默认 ~/.llmgw/llmgw.db）"),
    window_days: int = typer.Option(30, "--window-days", help="只检查最近 N 天的数据"),
    json_out: bool = typer.Option(False, "--json", help="以 JSON 输出，便于 CI 解析"),
) -> None:
    """只读体检：计价异常 / 缺失价格 / 静默零成本。有问题退 3。"""
    db_path = _db_path(db)
    findings: list[dict] = []
    notes: list[str] = []

    if not db_path.exists():
        notes.append("数据库不存在：还没调用过，视为健康")
    else:
        try:
            scanned = _scan(db_path, window_days)
        except ConfigError as e:
            _fail(str(e))
        findings, notes = scanned["findings"], scanned["notes"]

    status = "unhealthy" if findings else "healthy"
    if json_out:
        typer.echo(
            json.dumps(
                {"db": str(db_path), "status": status, "findings": findings, "notes": notes},
                ensure_ascii=False,
            )
        )
    else:
        typer.echo(f"llmgw doctor · {db_path}")
        for n in notes:
            typer.echo(f"  · {n}")
        if findings:
            typer.echo(f"\n发现 {len(findings)} 类问题：")
            for f in findings:
                typer.echo(f"  x {f['check']}  共 {f['count']} 条")
            typer.echo(f"\n结论：不健康（退出码 {EXIT_UNHEALTHY}）")
        else:
            typer.echo(f"结论：健康（退出码 {EXIT_OK}）")

    raise typer.Exit(EXIT_UNHEALTHY if findings else EXIT_OK)


# --------------------------------------------------------------------------
# config（只读校验）
# --------------------------------------------------------------------------


@app.command("config")
def config_cmd(
    path: Path | None = typer.Argument(None, help=f"配置文件（默认 ./{DEFAULT_CONFIG}）"),
    check_env: bool = typer.Option(
        False, "--check-env", help="同时检查被引用 provider 的 key 已设置"
    ),
) -> None:
    """只读校验配置：组数 / 部署数 / 任务。不联网、不落库。"""
    load_dotenv()
    try:
        resolved = _resolve_config(path)
        cfg = load_config(resolved, check_env=check_env)
    except FileNotFoundError as e:
        _fail(str(e))
    except ConfigError as e:
        _fail(str(e))

    typer.echo(f"OK: {resolved}")
    typer.echo(
        f"  providers: {len(cfg.providers)}  groups: {len(cfg.groups)}"
        f"  deployments: {len(cfg.all_deployments())}"
    )
    typer.echo(f"  tasks: {', '.join(sorted(cfg.tasks)) or '(无)'}")
    if check_env:
        typer.echo("  环境变量检查: 通过")


def main(argv: list[str] | None = None) -> int:
    """``llmgw`` 脚本与 ``python -m llmgw`` 的入口。"""
    return app(args=argv, prog_name="llmgw") or EXIT_OK


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())

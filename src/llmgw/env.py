"""读取项目根目录的 .env 并注入环境变量（不引入第三方依赖）。

约定（v1 §0.2）：密钥只从环境变量读取；.env 仅作本地来源，已在 .gitignore。
已存在的环境变量优先（便于 CI 注入或命令行临时覆盖）。
"""

from __future__ import annotations

import os
from pathlib import Path


def load_dotenv(path: str | Path | None = None, *, override: bool = False) -> dict[str, str]:
    """把 .env 里的 KEY=VALUE 注入 os.environ，返回实际注入的键值。

    支持 ``#`` 注释、空行、可选的 ``export`` 前缀与成对引号。
    """
    p = Path(path) if path else Path.cwd() / ".env"
    if not p.is_file():
        return {}

    loaded: dict[str, str] = {}
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if not key or (key in os.environ and not override):
            continue
        os.environ[key] = value
        loaded[key] = value
    return loaded
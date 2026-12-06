"""真实 key 调用演示（默认 DeepSeek，可用 OpenAI 兼容的任何 base_url）。

跑法（PowerShell）：
    $env:DEEPSEEK_API_KEY = "sk-..."
    python examples/basic.py

可用环境变量：DEEPSEEK_API_KEY / DEEPSEEK_BASE_URL / DEEPSEEK_MODEL
"""

import os

from llmgw.config import DeploymentCfg
from llmgw.models import ChatRequest, Message
from llmgw.providers.openai_compat import OpenAICompatProvider


def main() -> None:
    key = os.getenv("DEEPSEEK_API_KEY", "")
    if not key:
        print("未设置 DEEPSEEK_API_KEY，跳过真实调用。示例：")
        print("  $env:DEEPSEEK_API_KEY='sk-...'; python examples/basic.py")
        return

    base = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1")
    model = os.getenv("DEEPSEEK_MODEL", "deepseek-chat")
    provider = OpenAICompatProvider(base_url=base, api_key=key)
    dep = DeploymentCfg(id="deepseek-1", provider="openai_compat", model=model)
    req = ChatRequest(
        task="basic",
        messages=[Message(role="user", content="用一句话介绍你自己")],
    )
    r = provider.call(dep, req, timeout_s=30)
    print("文本:", r.text)
    print("usage:", r.usage.model_dump())


if __name__ == "__main__":
    main()

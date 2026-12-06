"""真实 key 调用演示（默认 DeepSeek，可用 OpenAI 兼容的任何 base_url）。

跑法：
    python examples/basic.py            # 自动读项目根目录 .env（已 gitignore）
    $env:DEEPSEEK_API_KEY = "sk-..."    # 或显式设环境变量（优先级更高）

可用环境变量：DEEPSEEK_API_KEY / DEEPSEEK_BASE_URL / DEEPSEEK_MODEL
"""

import os

from llmgw.config import DeploymentCfg
from llmgw.env import load_dotenv
from llmgw.models import ChatRequest, Message
from llmgw.pricing import compute_cost, per_token_from_million
from llmgw.providers.openai_compat import OpenAICompatProvider


def main() -> None:
    load_dotenv()  # 已存在的环境变量优先
    key = os.getenv("DEEPSEEK_API_KEY", "")
    if not key:
        print("未设置 DEEPSEEK_API_KEY（环境变量或项目根目录 .env），跳过真实调用。")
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
    print("模型:", r.model)
    print("文本:", r.text)
    print("usage:", r.usage.model_dump())
    print("总输入 token:", r.usage.total_input_tokens)

    # 用 §8 示例价（仅为演示换算链路，不代表 DeepSeek 实际价格）
    cost, status = compute_cost(
        r.usage, per_token_from_million({"input": 0.27, "output": 1.1, "cache_read": 0.07})
    )
    print(f"成本(按示例价): ${cost:.8f}  cost_status={status}")


if __name__ == "__main__":
    main()
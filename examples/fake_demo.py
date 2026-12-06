"""FakeProvider 离线演示：不联网、不花钱，展示 provider 调用 + 错误分类。

跑法（在项目根目录，已 pip install -e .）：
    python examples/fake_demo.py
"""

from llmgw.config import DeploymentCfg
from llmgw.models import ChatRequest, FailureInfo, Message, Usage
from llmgw.providers.base import ProviderError, classify_error
from llmgw.providers.fake import FakeProvider


def main() -> None:
    req = ChatRequest(task="demo", messages=[Message(role="user", content="hi")])

    # 1. 普通成功
    fake = FakeProvider(text="你好，我是假模型", usage=Usage(input_tokens=10, output_tokens=5))
    dep = DeploymentCfg(id="demo-a", provider="fake", model="demo")
    r = fake.call(dep, req, timeout_s=5)
    print(f"[成功] text={r.text!r} usage={r.usage.model_dump()}")

    # 2. 错误分类（v2 §3.1）
    print(f"[分类] 429 -> {classify_error(429).kind}")
    print(f"[分类] 上下文超长 400 -> {classify_error(400, 'maximum context length exceeded').kind}")

    # 3. 脚本化：第 1 次失败，之后成功（重试换部署的底层能力）
    fake2 = FakeProvider()
    fake2.script("cheap-a", first=FailureInfo(kind="server", status=500))
    dep_a = DeploymentCfg(id="cheap-a", provider="fake", model="m")
    try:
        fake2.call(dep_a, req, timeout_s=5)
    except ProviderError as e:
        print(f"[第1次失败] {e.failure.kind} ({e.failure.status})")
    r2 = fake2.call(dep_a, req, timeout_s=5)
    print(f"[第2次成功] text={r2.text!r} 底层调用次数={fake2.call_count}")

    print("OK: fake_demo 跑通")


if __name__ == "__main__":
    main()

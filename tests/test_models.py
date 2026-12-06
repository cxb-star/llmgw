from llmgw.models import Attempt, ChatRequest, ChatResponse, FailureInfo, Message, Usage


def test_usage_invariant_property() -> None:
    u = Usage(input_tokens=10, output_tokens=5, cache_read_tokens=3, cache_write_tokens=1)
    assert u.total_input_tokens == 14


def test_chat_request_defaults() -> None:
    req = ChatRequest(task="t", messages=[Message(role="user", content="hi")])
    assert req.temperature == 0.0
    assert req.max_tokens == 1024
    assert req.cache is None
    assert req.response_format == "text"
    assert req.metadata == {}


def test_failure_info_kinds() -> None:
    f = FailureInfo(kind="rate_limit", status=429, retry_after_s=5.0)
    assert f.kind == "rate_limit"
    assert f.status == 429
    assert f.retry_after_s == 5.0


def test_attempt_defaults() -> None:
    a = Attempt(hop=0, group="cheap", deployment_id="cheap-a", retry_n=0, ok=True, latency_ms=12)
    assert a.wait_before_next_s == 0.0
    assert a.usage is None
    assert a.cost_usd == 0.0
    assert a.cost_status == "ok"


def test_chat_response_v2_fields() -> None:
    r = ChatResponse(
        text="ok",
        model="m1",
        usage=Usage(),
        cost_usd=0.0,
        latency_ms=1,
        local_cache_hit=False,
        fallback_used=False,
        attempts=[],
        route_reason="single:cheap",
        final_group="cheap",
        final_deployment_id="cheap-a",
    )
    assert r.final_group == "cheap"


def test_attempt_carrying_failure() -> None:
    a = Attempt(
        hop=0,
        group="cheap",
        deployment_id="cheap-a",
        retry_n=0,
        ok=False,
        failure=FailureInfo(kind="server", status=500),
        latency_ms=100,
    )
    assert a.failure is not None and a.failure.status == 500

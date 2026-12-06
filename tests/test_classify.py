"""错误分类测试（v2 §3.1 映射表）。"""

import httpx
import pytest

from llmgw.models import FailureInfo
from llmgw.providers.base import (
    ProviderError,
    classify_error,
    classify_http_status,
    classify_httpx_exception,
)


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (429, "rate_limit"),
        (408, "timeout"),
        (409, "server"),
        (401, "auth"),
        (403, "auth"),
        (404, "not_found"),
        (500, "server"),
        (503, "server"),
        (400, "bad_request"),
        (422, "bad_request"),
    ],
)
def test_classify_http_status(status: int, kind: str) -> None:
    assert classify_http_status(status) == kind


def test_classify_context_window_from_body() -> None:
    f = classify_error(400, "maximum context length exceeded")
    assert f.kind == "context_window"
    assert f.status == 400


def test_classify_content_policy_from_body() -> None:
    f = classify_error(400, "content_policy_violation triggered")
    assert f.kind == "content_policy"
    assert f.status == 400


def test_classify_unknown_status() -> None:
    f = classify_error(None, "")
    assert f.kind == "unknown"


def test_classify_retry_after_passthrough() -> None:
    f = classify_error(429, "", retry_after_s=5.0)
    assert f.kind == "rate_limit"
    assert f.retry_after_s == 5.0


def test_classify_httpx_timeout() -> None:
    f = classify_httpx_exception(httpx.ReadTimeout("read timeout"))
    assert f.kind == "timeout"


def test_classify_httpx_connect_error() -> None:
    f = classify_httpx_exception(httpx.ConnectError("refused"))
    assert f.kind == "server"


def test_provider_error_carries_failure() -> None:
    e = ProviderError(FailureInfo(kind="server", status=500))
    assert e.failure.kind == "server"
    assert e.failure.status == 500

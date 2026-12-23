from __future__ import annotations

from dataclasses import dataclass

import httpx


@dataclass(frozen=True)
class RetryPolicy:
    backoff: float = 0.5
    max_backoff: float = 30.0
    read_attempts: int | None = None
    heartbeat_attempts: int = 3
    heartbeat_request_timeout: float = 15.0
    heartbeat_failure_grace: float | None = None
    result_window: float | None = None
    result_max_attempts: int | None = None

    def __post_init__(self) -> None:
        if self.backoff < 0 or self.max_backoff < 0:
            raise ValueError("backoff values must not be negative")
        if self.read_attempts is not None and self.read_attempts < 1:
            raise ValueError("read_attempts must be at least 1")
        if self.heartbeat_attempts < 1:
            raise ValueError("heartbeat_attempts must be at least 1")
        if self.heartbeat_request_timeout <= 0:
            raise ValueError("heartbeat_request_timeout must be positive")
        if self.heartbeat_failure_grace is not None and self.heartbeat_failure_grace < 0:
            raise ValueError("heartbeat_failure_grace must not be negative")
        if self.result_window is not None and self.result_window < 0:
            raise ValueError("result_window must not be negative")
        if self.result_max_attempts is not None and self.result_max_attempts < 1:
            raise ValueError("result_max_attempts must be at least 1")


def answered_by_larex(response: httpx.Response) -> bool:
    try:
        body = response.json()
    except ValueError:
        return False
    return isinstance(body, dict) and body.get("status") == response.status_code and "path" in body


def is_retryable(response: httpx.Response) -> bool:
    if response.status_code in {401, 403, 404}:
        return not answered_by_larex(response)
    return response.status_code in {408, 429, 502, 503, 504}


def is_permanent_rejection(response: httpx.Response) -> bool:
    return response.is_client_error and not is_retryable(response) and answered_by_larex(response)

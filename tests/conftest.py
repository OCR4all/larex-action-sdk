from __future__ import annotations

from typing import Any

import httpx

PROCESSOR_ID = "mock-image-copy"


def dispatch_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "protocolVersion": 1,
        "runId": "run-1",
        "processorId": PROCESSOR_ID,
        "workspaceId": "workspace-1",
        "projectId": "project-1",
        "pageIds": ["page-1"],
        "parameters": {"threshold": 0.5},
        "secret": "run-secret",
        "pullUrl": "https://larex.example/public/actions/runs/run-1/input",
        "heartbeatUrl": "https://larex.example/public/actions/runs/run-1/heartbeat",
        "resultUrl": "https://larex.example/public/actions/runs/run-1/results",
    }
    payload.update(overrides)
    return payload


def larex_error(status_code: int) -> httpx.Response:
    return httpx.Response(
        status_code,
        json={"status": status_code, "error": "Refused", "path": "/api/v1/public/actions"},
    )

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable, Coroutine
from importlib.metadata import version
from pathlib import Path
from typing import Any

import httpx
import pytest

from larex_actions import ActionContext, Processor
from larex_actions.connections import Connection, ConnectionStore
from larex_actions.processor import ActionHandler
from larex_actions.run import ClaimedRun
from larex_actions.worker import Worker

from .conftest import PROCESSOR_ID, dispatch_payload, larex_error

CONNECTION = Connection("https://larex.example", "Test", "worker-token")
DEFINITION = f"version: 2\nid: {PROCESSOR_ID}\nname: Test\n"


def make_processor(tmp_path: Path, handler: ActionHandler) -> Processor:
    definition = tmp_path / "process.yml"
    definition.write_text(DEFINITION, encoding="utf-8")
    processor = Processor("Test", package="larex-action-sdk")
    processor.action(definition, handler)
    return processor


def mock_network(
    monkeypatch: pytest.MonkeyPatch,
    handle: Callable[[httpx.Request], Coroutine[None, None, httpx.Response]],
) -> None:
    client = httpx.AsyncClient

    def create_client(**kwargs: Any) -> httpx.AsyncClient:
        return client(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", create_client)

    def no_delay(failures: int) -> float:
        return 0.0

    monkeypatch.setattr("larex_actions.worker._retry_delay", no_delay)


@pytest.mark.parametrize("code", [408, 429])
@pytest.mark.parametrize("status", ["running", "failed", "cancelled"])
async def test_transient_heartbeat_errors_retry_before_start_and_on_exit(
    monkeypatch: pytest.MonkeyPatch, code: int, status: str
) -> None:
    attempts: list[str] = []

    async def handle(request: httpx.Request) -> httpx.Response:
        attempts.append(json.loads(request.content)["status"])
        if len(attempts) == 1:
            return larex_error(code)
        return httpx.Response(200, json={"cancelRequested": False})

    mock_network(monkeypatch, handle)
    run = ClaimedRun(CONNECTION, dispatch_payload())
    try:
        if status == "running":
            assert await run.begin() is False
        else:
            await run.report(status, "Stopped", patience=10)
        assert attempts == [status, status]
    finally:
        await run.aclose()


async def test_permanent_rejection_stops_heartbeats(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts: list[httpx.Request] = []

    async def handle(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        return larex_error(401)

    mock_network(monkeypatch, handle)
    run = ClaimedRun(CONNECTION, dispatch_payload())
    try:
        assert await asyncio.wait_for(run.begin(), 1) is None
        assert len(attempts) == 1
    finally:
        await run.aclose()


def run_payload(run_id: str) -> dict[str, Any]:
    base = f"/public/actions/runs/{run_id}"
    return dispatch_payload(
        runId=run_id,
        pullUrl=base + "/input",
        heartbeatUrl=base + "/heartbeat",
        resultUrl=base + "/results",
    )


@pytest.mark.parametrize(
    "broken",
    [{}, {"run": {}}, {"run": ["runId", "secret"]}, {"run": {"runId": "one", "secret": ""}}, 503],
)
async def test_worker_recovers_claim_and_finishes_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, broken: dict[str, Any] | int
) -> None:
    store = ConnectionStore(tmp_path)
    store.save(CONNECTION)
    stop = asyncio.Event()
    claims: list[str] = []
    runs: list[str] = []
    requests: list[httpx.Request] = []
    choices = asyncio.Event()
    completed = asyncio.Event()
    loop = asyncio.get_running_loop()

    async def process(ctx: ActionContext) -> None:
        runs.append(ctx.run_id)
        await ctx.complete(message="Done")
        loop.call_soon_threadsafe(completed.set)

    async def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        requests.append(request)
        if path.endswith("/hello"):
            return httpx.Response(
                200,
                json={
                    "connectionName": "Test",
                    "protocolVersion": 2,
                    "actions": [{"id": PROCESSOR_ID, "state": "ACTIVE"}],
                },
            )
        if path.endswith("/choices"):
            choices.set()
            return httpx.Response(204)
        if path.endswith("/wait"):
            if claims:
                await stop.wait()
            return httpx.Response(200, json={"runAvailable": True, "requests": []})
        if path.endswith("/claims"):
            claims.append(json.loads(request.content)["claimId"])
            if len(claims) == 1:
                if isinstance(broken, int):
                    return larex_error(broken)
                return httpx.Response(200, json=broken)
            if len(claims) == 2:
                return httpx.Response(200, json={"run": run_payload("one")})
            return httpx.Response(200, json={"run": None})
        if path.endswith("/heartbeat"):
            return httpx.Response(200, json={"cancelRequested": False})
        if path.endswith("/results"):
            return httpx.Response(200, json={"status": "COMPLETED"})
        raise AssertionError(path)

    mock_network(monkeypatch, handle)
    processor = make_processor(tmp_path, process)
    processor.choices("models", lambda: ["test"])
    worker = Worker(processor, store, name="worker")
    task = asyncio.create_task(worker.run(stop))
    try:
        async with asyncio.timeout(5):
            await choices.wait()
            await completed.wait()
            while not worker.free_capacity:
                await asyncio.sleep(0.01)
    finally:
        stop.set()
        await asyncio.wait_for(task, 5)
    assert not store.status_path.exists()
    assert claims[0] == claims[1]
    assert runs == ["one"]
    hello = json.loads(requests[0].content)
    assert hello["sdkVersion"] == version("larex-action-sdk")
    assert hello["actions"] == [
        {
            "definition": DEFINITION,
            "id": PROCESSOR_ID,
            "digest": "sha256:" + hashlib.sha256(DEFINITION.encode()).hexdigest(),
        }
    ]
    sent = next(r for r in requests if r.url.path.endswith("/choices"))
    assert json.loads(sent.content) == {
        "provider": "models",
        "choices": [{"value": "test", "label": "test"}],
    }
    results = [r for r in requests if r.url.path.endswith("/results")]
    assert len(results) == 1
    assert str(results[0].url) == CONNECTION.api_url + "/runs/one/results"
    for request in requests:
        token = "run-secret" if "/runs/" in request.url.path else "worker-token"
        assert request.headers["Authorization"] == f"Bearer {token}"


@pytest.mark.parametrize("started", [False, True])
async def test_shutdown_returns_pending_claims_and_stops_running_handlers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, started: bool
) -> None:
    store = ConnectionStore(tmp_path)
    store.save(CONNECTION)
    stop = asyncio.Event()
    ready = asyncio.Event()
    cleanup = asyncio.Event()
    loop = asyncio.get_running_loop()
    events: list[str] = []
    capacity: list[int] = []

    async def work(ctx: ActionContext) -> None:
        loop.call_soon_threadsafe(ready.set)
        try:
            await asyncio.Event().wait()
        finally:
            loop.call_soon_threadsafe(cleanup.set)

    async def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/hello"):
            return httpx.Response(200, json={"connectionName": "Test", "actions": []})
        if path.endswith("/wait"):
            free = json.loads(request.content)["freeCapacity"]
            capacity.append(free)
            if not free:
                await asyncio.Event().wait()
            return httpx.Response(200, json={"runAvailable": True})
        if path.endswith("/claims"):
            return httpx.Response(200, json={"run": run_payload("one")})
        if path.endswith("/release"):
            events.append("release")
            return httpx.Response(204)
        if path.endswith("/heartbeat"):
            events.append(json.loads(request.content)["status"])
            if not started:
                ready.set()
                await asyncio.Event().wait()
            return httpx.Response(200, json={"cancelRequested": False})
        raise AssertionError(path)

    mock_network(monkeypatch, handle)
    worker = Worker(make_processor(tmp_path, work), store, name="test")
    task = asyncio.create_task(worker.run(stop))
    try:
        async with asyncio.timeout(5):
            await ready.wait()
            while 0 not in capacity:
                await asyncio.sleep(0.01)
            assert worker.free_capacity == 0
    finally:
        stop.set()
        await asyncio.wait_for(task, 5)
    assert events == ["running", "failed" if started else "release"]
    assert cleanup.is_set() == started
    assert worker.free_capacity == 1


async def test_active_run_acknowledges_cancellation_before_entering_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from larex_actions import ActionDispatchPayload
    from larex_actions.run import ActiveRun

    statuses: list[str] = []

    async def work(ctx: ActionContext) -> None:
        pytest.fail("A cancelled claim must not run the handler")

    async def handle(request: httpx.Request) -> httpx.Response:
        statuses.append(json.loads(request.content)["status"])
        return httpx.Response(200, json={"cancelRequested": True})

    mock_network(monkeypatch, handle)
    raw = run_payload("one")
    run = ActiveRun(CONNECTION, raw, ActionDispatchPayload.model_validate(raw), work)
    try:
        await run.execute()
    finally:
        await run.aclose()
    assert statuses == ["running", "cancelled"]

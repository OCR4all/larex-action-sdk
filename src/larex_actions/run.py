from __future__ import annotations

import asyncio
import logging
import random
import tempfile
import threading
import time
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any

import httpx

from .client import ActionClient, ActionContext
from .connections import Connection
from .exceptions import ActionCancelled
from .models import ActionDispatchPayload
from .processor import ActionHandler
from .retry import RetryPolicy, answered_by_larex

HEARTBEAT_SECONDS = 15.0
START_WINDOW_SECONDS = 90.0
CANCEL_CHECK_SECONDS = 5.0
OUTAGE_GRACE_SECONDS = 3600.0
LOST_RUN_STATUS_CODES = {401, 403, 404}
MAX_ERROR_LENGTH = 10_000
FINISH_SECONDS = 5.0

logger = logging.getLogger(__name__)


class ClaimedRun:
    def __init__(self, connection: Connection, run: Mapping[str, Any]) -> None:
        self.id = str(run["runId"])
        self.connection = connection
        self._url = f"{connection.api_url}/runs/{self.id}"
        self._http = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {run['secret']}"},
            timeout=httpx.Timeout(15.0, connect=5.0),
        )

    async def begin(self) -> bool | None:
        try:
            return await self._beat_until(time.monotonic() + START_WINDOW_SECONDS, status="running")
        except (httpx.HTTPError, ValueError) as error:
            logger.warning("LAREX took back run %s before it started (%r)", self.id, error)
            return None

    async def release(self) -> bool:
        try:
            return (await self._http.post(f"{self._url}/release")).is_success
        except httpx.HTTPError:
            return False

    async def report(
        self, status: str, message: str, *, log: str | None = None, patience: float = 0.0
    ) -> None:
        body = {"status": status, "statusMessage": message, "errorMessage": message}
        if log is not None:
            body["log"] = log
        try:
            await self._beat_until(time.monotonic() + patience, **body)
        except (httpx.HTTPError, ValueError) as error:
            logger.warning("Could not report run %s as %s: %r", self.id, status, error)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _beat(self, **body: str) -> bool:
        response = await self._http.post(f"{self._url}/heartbeat", json=body)
        response.raise_for_status()
        answer = response.json()
        if not isinstance(answer, dict):
            raise ValueError("LAREX sent an unexpected answer to a heartbeat")
        return bool(answer.get("cancelRequested"))

    async def _beat_until(self, deadline: float, **body: str) -> bool:
        delay = 0.5
        while True:
            try:
                return await self._beat(**body)
            except (httpx.HTTPError, ValueError) as error:
                if _refused_with(error) is not None or time.monotonic() + delay >= deadline:
                    raise
            await asyncio.sleep(delay * random.uniform(0.75, 1.25))
            delay = min(delay * 2, 10.0)


class ActiveRun(ClaimedRun):
    def __init__(
        self,
        connection: Connection,
        run: Mapping[str, Any],
        payload: ActionDispatchPayload,
        handler: ActionHandler,
    ) -> None:
        super().__init__(connection, run)
        self._payload = payload
        self._handler = handler
        self._client: ActionClient | None = None
        self._abandoned = False
        self._error: BaseException | None = None
        self._done = asyncio.Event()
        self._worker_loop = asyncio.get_running_loop()
        self._handler_loop: asyncio.AbstractEventLoop | None = None
        self._handler_task: asyncio.Task[None] | None = None
        self._lock = threading.Lock()
        self.started = False

    async def execute(self) -> None:
        cancel_requested = await self.begin()
        if cancel_requested is None or self._abandoned:
            return
        self.started = True
        heartbeats = asyncio.create_task(self._send_heartbeats())
        try:
            if cancel_requested:
                self._error = ActionCancelled()
            else:
                await self._call_handler()
            await self._report_end()
        finally:
            heartbeats.cancel()

    async def wait(self, seconds: float) -> bool:
        try:
            await asyncio.wait_for(self._done.wait(), seconds)
        except TimeoutError:
            return False
        return True

    def abandon(self) -> None:
        with self._lock:
            self._abandoned = True
            if self._handler_loop is not None and self._handler_task is not None:
                with suppress(RuntimeError):
                    self._handler_loop.call_soon_threadsafe(self._handler_task.cancel)

    @property
    def _finished(self) -> bool:
        return self._client is not None and self._client.finished

    async def _call_handler(self) -> None:
        thread = threading.Thread(target=self._work, name=f"larex-run-{self.id}", daemon=True)
        try:
            thread.start()
        except RuntimeError as error:
            self._error = error
        else:
            await self._done.wait()

    async def _send_heartbeats(self) -> None:
        last_answer = time.monotonic()
        while True:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            if self._finished:
                return
            try:
                cancel_requested = await self._beat(status="running")
            except (httpx.HTTPError, ValueError) as error:
                if _refused_with(error) in LOST_RUN_STATUS_CODES:
                    await asyncio.sleep(FINISH_SECONDS)
                    if self._finished:
                        return
                    logger.warning("LAREX has ended run %s; stopping it", self.id)
                elif time.monotonic() - last_answer < OUTAGE_GRACE_SECONDS:
                    continue
                else:
                    logger.error("LAREX didn't answer for too long; stopping run %s", self.id)
                self.abandon()
                return
            last_answer = time.monotonic()
            if self._client is not None:
                self._client.record_heartbeat(cancel_requested=cancel_requested)

    async def _report_end(self) -> None:
        if self._abandoned or self._finished:
            return
        error = self._error
        if isinstance(error, ActionCancelled) or (
            self._client is not None and self._client.cancel_requested
        ):
            end, message, log = "cancelled", "Cancelled", None
        elif error is None:
            end, message, log = "failed", "The Action ended without sending a result", None
        else:
            end, message, log = "failed", "Processor failed", _describe(error)
        await self.report(end, message, log=log, patience=OUTAGE_GRACE_SECONDS)

    def _work(self) -> None:
        try:
            asyncio.run(self._handle())
        except ActionCancelled as error:
            self._error = error
            logger.info("LAREX Action run %s cancelled", self.id)
        except BaseException as error:
            self._error = error
            if not self._abandoned:
                logger.exception("LAREX Action run %s failed", self.id)
        finally:
            with suppress(RuntimeError):
                self._worker_loop.call_soon_threadsafe(self._done.set)

    async def _handle(self) -> None:
        with self._lock:
            if self._abandoned:
                return
            self._handler_loop = asyncio.get_running_loop()
            self._handler_task = asyncio.current_task()
        with tempfile.TemporaryDirectory(prefix="larex-run-", ignore_cleanup_errors=True) as folder:
            async with ActionClient.from_dispatch(
                self._payload,
                retry=RetryPolicy(heartbeat_failure_grace=OUTAGE_GRACE_SECONDS),
                resolve_url=self.connection.resolve_url,
                cancel_check_interval=CANCEL_CHECK_SECONDS,
            ) as client:
                self._client = client
                await self._handler(
                    ActionContext(payload=self._payload, client=client, temp_dir=Path(folder))
                )


def _refused_with(error: Exception) -> int | None:
    if not isinstance(error, httpx.HTTPStatusError):
        return None
    code = error.response.status_code
    return code if 400 <= code < 500 and answered_by_larex(error.response) else None


def _describe(error: BaseException) -> str:
    text = f"{type(error).__name__}: {error}"[:MAX_ERROR_LENGTH]
    return text.encode("utf-8", "replace").decode("utf-8")

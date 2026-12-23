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
from .retry import RetryPolicy

HEARTBEAT_SECONDS = 15.0
START_WINDOW_SECONDS = 90.0
CANCEL_CHECK_SECONDS = 5.0
OUTAGE_GRACE_SECONDS = 3600.0
LOST_RUN_STATUS_CODES = {401, 403, 404}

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
        deadline = time.monotonic() + START_WINDOW_SECONDS
        delay = 0.5
        while time.monotonic() < deadline:
            try:
                return await self._beat()
            except httpx.HTTPStatusError as error:
                if error.response.status_code in LOST_RUN_STATUS_CODES:
                    break
            except httpx.TransportError:
                pass
            await asyncio.sleep(delay * random.uniform(0.75, 1.25))
            delay = min(delay * 2, 10.0)
        logger.warning("LAREX took back run %s before it started", self.id)
        return None

    async def release(self) -> bool:
        try:
            return (await self._http.post(f"{self._url}/release")).is_success
        except httpx.HTTPError:
            return False

    async def report(self, status: str, message: str) -> None:
        body = {"status": status, "statusMessage": message, "errorMessage": message}
        try:
            response = await self._http.post(f"{self._url}/heartbeat", json=body)
            response.raise_for_status()
        except httpx.HTTPError as error:
            logger.warning("Could not report run %s as %s: %r", self.id, status, error)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _beat(self) -> bool:
        response = await self._http.post(f"{self._url}/heartbeat", json={"status": "running"})
        response.raise_for_status()
        return bool(response.json().get("cancelRequested"))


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
        if cancel_requested:
            await self.report("cancelled", "Cancelled")
            return
        self.started = True
        threading.Thread(target=self._work, name=f"larex-run-{self.id}", daemon=True).start()
        heartbeats = asyncio.create_task(self._send_heartbeats())
        try:
            await self._done.wait()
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

    async def _send_heartbeats(self) -> None:
        last_answer = time.monotonic()
        while True:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            try:
                cancel_requested = await self._beat()
            except (httpx.HTTPError, ValueError) as error:
                if isinstance(error, httpx.HTTPStatusError) and (
                    error.response.status_code in LOST_RUN_STATUS_CODES
                ):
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

    def _work(self) -> None:
        try:
            asyncio.run(self._handle())
        except BaseException as error:
            if not self._abandoned:
                logger.exception("LAREX Action run %s ended unexpectedly", self.id, exc_info=error)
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
                await self._call_handler(
                    ActionContext(payload=self._payload, client=client, temp_dir=Path(folder))
                )

    async def _call_handler(self, context: ActionContext) -> None:
        try:
            await self._handler(context)
            if not context.client.finished:
                await context.fail("The Action ended without sending a result")
        except ActionCancelled:
            logger.info("LAREX Action run %s cancelled", self.id)
            await self._report_end(context.cancelled())
        except (Exception, asyncio.CancelledError) as error:
            if self._abandoned:
                return
            logger.exception("LAREX Action run %s failed", self.id)
            if not context.client.finished:
                details = f"{type(error).__name__}: {error}"
                await self._report_end(context.fail("Processor failed", log=details))

    async def _report_end(self, report: Any) -> None:
        try:
            await report
        except Exception:
            logger.exception("Could not report the end of LAREX Action run %s", self.id)

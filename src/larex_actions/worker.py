from __future__ import annotations

import asyncio
import json
import logging
import random
import time
import uuid
from collections.abc import Iterable, Mapping
from contextlib import suppress
from importlib import metadata
from typing import Any

import httpx
from pydantic import ValidationError

from .choices import ParameterValueProvider, load_choices
from .connections import Connection, ConnectionStore
from .models import ActionDispatchPayload
from .processor import Processor
from .retry import is_permanent_rejection
from .run import ActiveRun, ClaimedRun

WORKER_PROTOCOL_VERSIONS = [2]
WAIT_TIMEOUT_SECONDS = 40.0
CLAIM_PAUSE_SECONDS = 1.0
MAX_RETRY_SECONDS = 30.0
REJECTED_RETRY_SECONDS = 300.0
DUPLICATE_WORKER_SECONDS = 30.0
CONNECTION_CHECK_SECONDS = 2.0
STATUS_SECONDS = 10.0
STOP_REPORT_SECONDS = 5.0
CLEANUP_SECONDS = 15.0
CLAIM_END_SECONDS = 2.0
STOPPED_MESSAGE = "The processor was stopped during the run"

logger = logging.getLogger(__name__)


class Link:
    def __init__(self, connection: Connection, providers: Iterable[str]) -> None:
        self.connection = connection
        self.http = httpx.AsyncClient(
            base_url=f"{connection.api_url}/worker/",
            headers={"Authorization": f"Bearer {connection.token}"},
            timeout=httpx.Timeout(15.0, connect=5.0),
        )
        self.state = "Connecting"
        self.connected_state = "Connected"
        self.interrupt = asyncio.Event()
        self.known = False
        self.greeted_at = 0.0
        self.offered = False
        self.choices_due: dict[str, asyncio.Event] = {name: asyncio.Event() for name in providers}
        self.claim_id: str | None = None
        self.claim_error: Exception | None = None
        self.paused_until = 0.0
        self.action_states: dict[str, str] = {}

    def request_choices(self) -> None:
        for due in self.choices_due.values():
            due.set()

    def report(self, state: str, level: int = logging.INFO) -> None:
        if state != self.state:
            self.state = state
            logger.log(level, "%s: %s", self.connection.address, state)


class Worker:
    def __init__(
        self,
        processor: Processor,
        store: ConnectionStore,
        *,
        name: str,
        capacity: int = 1,
        only: str | None = None,
    ) -> None:
        if capacity < 1:
            raise ValueError("LAREX_MAX_CONCURRENT_RUNS must be at least 1")
        self._processor = processor
        self._actions = {action.id: action for action in processor.selected_actions(only)}
        self._store = store
        self._name = name
        self._capacity = capacity
        self._session = uuid.uuid4().hex
        self._links: dict[str, Link] = {}
        self._link_tasks: dict[str, asyncio.Future[Any]] = {}
        self._runs: dict[asyncio.Task[None], ActiveRun] = {}
        self._last_served: str | None = None
        self._turn = asyncio.Event()
        self._stopping = False

    @property
    def free_capacity(self) -> int:
        return max(0, self._capacity - len(self._runs))

    async def run(self, stop: asyncio.Event) -> None:
        stopped = asyncio.create_task(stop.wait())
        services = [
            asyncio.create_task(self._watch_connections()),
            asyncio.create_task(self._write_status()),
        ]
        claims = asyncio.create_task(self._claim_runs())
        logger.info("Processor %s is running as %s", self._processor.name, self._name)
        try:
            await asyncio.wait({stopped, claims, *services}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            self._stopping = True
            self._turn.set()
            await self._shut_down(claims, [stopped, *services])
        for task in (claims, *services):
            if not task.cancelled():
                task.result()

    async def _shut_down(self, claims: asyncio.Task[None], tasks: list[asyncio.Task[Any]]) -> None:
        for task in [*tasks, *self._link_tasks.values()]:
            task.cancel()
        await asyncio.gather(
            asyncio.wait({claims}, timeout=CLAIM_END_SECONDS),
            *(self._stop_run(run) for run in list(self._runs.values())),
        )
        waiting = [task for task, run in self._runs.items() if not run.started]
        for task in [claims, *waiting]:
            task.cancel()
        await asyncio.gather(
            claims, *waiting, *tasks, *self._link_tasks.values(), return_exceptions=True
        )
        for link in self._links.values():
            await link.http.aclose()
        self._store.status_path.unlink(missing_ok=True)

    async def _stop_run(self, run: ActiveRun) -> None:
        if run.started:
            logger.warning("Stopping run %s, because the processor is shutting down", run.id)
        else:
            run.abandon()
        with suppress(TimeoutError):
            await asyncio.wait_for(self._give_up(run), STOP_REPORT_SECONDS)
        if run.started:
            run.abandon()
            await run.wait(CLEANUP_SECONDS)

    async def _give_up(self, run: ActiveRun) -> None:
        if run.started or not await run.release():
            await run.report("failed", STOPPED_MESSAGE)

    async def _watch_connections(self) -> None:
        reported: str | None = None
        while True:
            try:
                connections = {item.address: item for item in self._store.read()}
            except (OSError, ValueError) as error:
                if reported != str(error):
                    reported = str(error)
                    logger.error("Could not read the connections: %s", error)
            else:
                await self._apply_connections(connections)
                if not connections and reported != "none":
                    logger.warning("Not connected to a LAREX yet; run larex-action connect")
                reported = None if connections else "none"
            await asyncio.sleep(CONNECTION_CHECK_SECONDS)

    async def _apply_connections(self, connections: Mapping[str, Connection]) -> None:
        for address, link in list(self._links.items()):
            task = self._link_tasks[address]
            if connections.get(address) != link.connection or task.done():
                del self._links[address], self._link_tasks[address]
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                await link.http.aclose()
                logger.info("%s: Connection removed", address)
        for address, connection in connections.items():
            if address not in self._links:
                providers = self._processor.choice_providers
                link = self._links[address] = Link(connection, providers)
                self._link_tasks[address] = asyncio.gather(
                    self._serve(link),
                    *(self._keep_choices(link, name, item) for name, item in providers.items()),
                )

    async def _serve(self, link: Link) -> None:
        failures = 0
        while True:
            delay = 0.0
            try:
                if not link.known:
                    await self._say_hello(link)
                if await self._wait_for_run(link):
                    failures = 0
            except httpx.HTTPStatusError as error:
                rejection = self._handle_rejection(link, error.response)
                if rejection is None:
                    failures += 1
                    delay = _retry_delay(failures)
                    code = error.response.status_code
                    link.report(f"LAREX answers with HTTP {code}", logging.WARNING)
                else:
                    delay = rejection
            except (httpx.TransportError, ValueError) as error:
                failures += 1
                delay = _retry_delay(failures)
                link.report(f"Can't reach LAREX ({type(error).__name__})", logging.WARNING)
            except Exception:
                failures += 1
                delay = _retry_delay(failures)
                logger.exception("%s: Unexpected error", link.connection.address)
            await asyncio.sleep(delay)

    def _handle_rejection(self, link: Link, response: httpx.Response) -> float | None:
        code = response.status_code
        if code == 409:
            link.known = False
            if time.monotonic() - link.greeted_at > DUPLICATE_WORKER_SECONDS:
                return 0.0
            link.report(
                f"Another processor also uses the name {self._name}; "
                "give each one its own LAREX_WORKER_NAME",
                logging.ERROR,
            )
            return DUPLICATE_WORKER_SECONDS
        if not is_permanent_rejection(response):
            return None
        if code == 401:
            state = "LAREX no longer accepts this connection; run larex-action connect again"
        elif code == 426:
            state = _error_message(response) or "LAREX and this processor need the same protocol"
        else:
            state = f"LAREX rejected the processor (HTTP {code}) {_error_message(response)}".strip()
        link.known = False
        link.report(state, logging.ERROR)
        return REJECTED_RETRY_SECONDS

    async def _say_hello(self, link: Link) -> None:
        response = await link.http.post(
            "hello",
            json={
                "protocolVersions": WORKER_PROTOCOL_VERSIONS,
                "sdkVersion": metadata.version("larex-action-sdk"),
                "release": self._processor.release,
                "workerId": self._name,
                "sessionId": self._session,
                "capacity": self._capacity,
                "actions": [
                    {"id": action.id, "digest": action.digest, "definition": action.definition}
                    for action in self._actions.values()
                ],
            },
        )
        answer = _json_object(response)
        link.known = True
        link.greeted_at = time.monotonic()
        link.request_choices()
        link.connected_state = f"Connected as {answer.get('connectionName')}"
        link.report(link.connected_state)
        states = {item["id"]: item["state"] for item in answer.get("actions", [])}
        for item in answer.get("actions", []):
            if link.action_states.get(item["id"]) != item["state"]:
                reasons = "; ".join(item.get("reasons") or [])
                logger.info(
                    "%s: %s: %s%s",
                    link.connection.address,
                    item["id"],
                    item["state"].lower().replace("_", " "),
                    f" ({reasons})" if reasons else "",
                )
        link.action_states = states

    async def _keep_choices(self, link: Link, name: str, provider: ParameterValueProvider) -> None:
        failures = 0
        while True:
            await link.choices_due[name].wait()
            link.choices_due[name].clear()
            body: dict[str, Any] = {"provider": name}
            try:
                choices = await load_choices(provider)
                body["choices"] = [choice.model_dump(by_alias=True) for choice in choices]
            except Exception as error:
                logger.exception("Could not load the choices %s", name)
                body["error"] = f"{type(error).__name__}: {error}"[:2000]
            try:
                response = await link.http.put("choices", json=body)
            except (httpx.HTTPError, ValueError) as error:
                failures += 1
                logger.warning("Could not send the choices %s: %s", name, type(error).__name__)
            else:
                if response.is_success:
                    failures = 0
                    continue
                message = _error_message(response)
                logger.warning(
                    "%s: LAREX didn't accept the choices %s (HTTP %d) %s",
                    link.connection.address,
                    name,
                    response.status_code,
                    message,
                )
                if is_permanent_rejection(response):
                    continue
                failures += 1
            await asyncio.sleep(_retry_delay(failures))
            link.choices_due[name].set()

    async def _wait_for_run(self, link: Link) -> bool:
        link.interrupt.clear()
        if link.claim_error is not None:
            error, link.claim_error = link.claim_error, None
            raise error
        free = self.free_capacity
        pause = link.paused_until - time.monotonic()
        if free and pause > 0:
            await _wait_until_set(link.interrupt, pause)
            return False
        if free and link.claim_id is not None:
            self._offer(link)
        if free and link.offered:
            await link.interrupt.wait()
            return False
        response = await self._interruptible_wait(link, free)
        if response is None:
            return False
        answer = _json_object(response)
        requests = answer.get("requests") or []
        if "choices" in requests:
            link.request_choices()
        link.known = link.known and "hello" not in requests
        if answer.get("runAvailable"):
            self._offer(link)
        link.report(link.connected_state)
        return True

    async def _interruptible_wait(self, link: Link, free: int) -> httpx.Response | None:
        request = asyncio.create_task(
            link.http.post(
                "wait",
                json={
                    "workerId": self._name,
                    "sessionId": self._session,
                    "freeCapacity": free,
                },
                timeout=httpx.Timeout(WAIT_TIMEOUT_SECONDS, connect=5.0),
            )
        )
        interrupted = asyncio.create_task(link.interrupt.wait())
        try:
            await asyncio.wait({request, interrupted}, return_when=asyncio.FIRST_COMPLETED)
            return request.result() if request.done() else None
        finally:
            for task in (request, interrupted):
                task.cancel()
            await asyncio.gather(request, interrupted, return_exceptions=True)

    def _offer(self, link: Link) -> None:
        link.offered = True
        self._turn.set()

    async def _claim_runs(self) -> None:
        while not self._stopping:
            await self._turn.wait()
            self._turn.clear()
            while (
                not self._stopping
                and self.free_capacity
                and (link := self._next_link()) is not None
            ):
                try:
                    await self._claim_run(link)
                except Exception:
                    logger.exception("%s: Could not start a run", link.connection.address)

    def _next_link(self) -> Link | None:
        links = list(self._links.values())
        addresses = [link.connection.address for link in links]
        start = addresses.index(self._last_served) + 1 if self._last_served in addresses else 0
        return next((link for link in links[start:] + links[:start] if link.offered), None)

    async def _claim_run(self, link: Link) -> None:
        link.offered = False
        link.claim_id = link.claim_id or uuid.uuid4().hex
        try:
            response = await link.http.post(
                "claims",
                json={
                    "workerId": self._name,
                    "sessionId": self._session,
                    "claimId": link.claim_id,
                },
            )
            answer = _json_object(response)
            if "run" not in answer:
                raise ValueError("LAREX omitted the claim result")
            claimed = answer["run"]
            if claimed is not None and (
                not isinstance(claimed, dict)
                or not all(
                    isinstance(claimed.get(key), str) and claimed[key].strip()
                    for key in ("runId", "secret")
                )
            ):
                raise ValueError("LAREX sent an incomplete run")
        except (httpx.HTTPError, ValueError, RuntimeError, TypeError) as error:
            link.claim_error = error
            return
        finally:
            link.interrupt.set()
        link.claim_id = None
        if claimed is None:
            link.paused_until = time.monotonic() + CLAIM_PAUSE_SECONDS
            return
        self._last_served = link.connection.address
        await self._start_run(link.connection, claimed)

    async def _start_run(self, connection: Connection, claimed: Mapping[str, Any]) -> None:
        if self._stopping:
            run = ClaimedRun(connection, claimed)
            await run.release()
            await run.aclose()
            return
        try:
            payload = ActionDispatchPayload.model_validate(claimed)
            action = self._actions[payload.processor_id]
        except (ValidationError, KeyError) as error:
            logger.error("Could not start run %s: %s", claimed.get("runId"), type(error).__name__)
            run = ClaimedRun(connection, claimed)
            await run.report("failed", "The processor doesn't understand this run")
            await run.aclose()
            return
        run = ActiveRun(connection, claimed, payload, action.handler)
        logger.info("%s: Starting %s run %s", connection.address, action.id, run.id)
        task = asyncio.create_task(self._execute(run))
        self._runs[task] = run
        self._capacity_changed()

    async def _execute(self, run: ActiveRun) -> None:
        try:
            await run.execute()
        except Exception:
            logger.exception("Run %s ended unexpectedly", run.id)
        finally:
            await run.aclose()
            task = asyncio.current_task()
            if task is not None:
                self._runs.pop(task, None)
            logger.info("%s: Run %s ended", run.connection.address, run.id)
            for link in self._links.values():
                if link.known:
                    link.offered = True
                    link.request_choices()
            self._capacity_changed()
            self._turn.set()

    def _capacity_changed(self) -> None:
        for link in self._links.values():
            link.interrupt.set()

    async def _write_status(self) -> None:
        while True:
            try:
                self._store.write_status(
                    {
                        "updatedAt": time.time(),
                        "processor": self._processor.name,
                        "activeRuns": len(self._runs),
                        "connections": {
                            address: link.state for address, link in self._links.items()
                        },
                    }
                )
            except OSError as error:
                logger.warning("Could not write %s: %s", self._store.status_path, error)
            await asyncio.sleep(STATUS_SECONDS)


def _retry_delay(failures: int) -> float:
    return min(2.0 ** min(failures - 1, 10), MAX_RETRY_SECONDS) * random.uniform(0.75, 1.25)


async def _wait_until_set(event: asyncio.Event, seconds: float) -> None:
    with suppress(TimeoutError):
        await asyncio.wait_for(event.wait(), seconds)


def _json_object(response: httpx.Response) -> dict[str, Any]:
    response.raise_for_status()
    content = response.json()
    if not isinstance(content, dict):
        raise ValueError("LAREX sent an unexpected answer")
    return content


def _error_message(response: httpx.Response) -> str:
    try:
        message = response.json().get("message")
    except (json.JSONDecodeError, AttributeError):
        return ""
    return message[:500] if isinstance(message, str) else ""

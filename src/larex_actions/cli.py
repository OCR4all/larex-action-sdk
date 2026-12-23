from __future__ import annotations

import argparse
import asyncio
import importlib
import logging
import os
import signal
import socket
import sys
import time
from contextlib import suppress
from importlib import metadata
from pathlib import Path
from typing import Any

import httpx

from .connections import API_PATH, Connection, ConnectionStore, normalize_address
from .exceptions import LarexActionError
from .processor import Processor
from .retry import answered_by_larex
from .worker import Worker

ENTRY_POINT_GROUP = "larex_actions"
CONTAINER_STATE_DIR = Path("/data/larex")
STATUS_MAX_AGE_SECONDS = 60


class CommandError(Exception):
    pass


def main(arguments: list[str] | None = None) -> int:
    options = _parser().parse_args(arguments)
    try:
        return options.command(options)
    except (CommandError, LarexActionError, OSError, ValueError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="larex-action")
    parser.add_argument(
        "--processor",
        metavar="MODULE:NAME",
        help="processor to use when several are installed, such as larex_action:processor",
    )
    commands = parser.add_subparsers(required=True, metavar="command")

    run = commands.add_parser("run", help="run the processor")
    run.add_argument("--only", metavar="ACTION", help="run only this Action")
    run.set_defaults(command=_run)

    connect = commands.add_parser("connect", help="connect the processor to a LAREX")
    connect.add_argument("address", help="address of LAREX, such as https://larex.example.org")
    connect.add_argument("--only", metavar="ACTION", help="offer only this Action")
    connect.set_defaults(command=_connect)

    connections = commands.add_parser(
        "connections", help="list connections; fails if the processor isn't running"
    )
    connections.set_defaults(command=_connections)

    disconnect = commands.add_parser("disconnect", help="remove a connection on both sides")
    disconnect.add_argument("address")
    disconnect.add_argument(
        "--force",
        action="store_true",
        help="remove the connection here even if LAREX can't be reached",
    )
    disconnect.set_defaults(command=_disconnect)
    return parser


def _run(options: argparse.Namespace) -> int:
    processor = _load_processor(options.processor)
    if not logging.getLogger().handlers:
        logging.basicConfig(
            level=logging.WARNING,
            format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        )
    sdk_logger = logging.getLogger("larex_actions")
    if sdk_logger.level == logging.NOTSET:
        sdk_logger.setLevel(logging.INFO)
    worker = Worker(
        processor,
        _store(options.processor),
        name=os.getenv("LAREX_WORKER_NAME") or socket.gethostname(),
        capacity=_capacity(),
        only=options.only,
    )
    asyncio.run(_run_until_stopped(worker))
    return 0


async def _run_until_stopped(worker: Worker) -> None:
    stop = asyncio.Event()
    for number in (signal.SIGTERM, signal.SIGINT):
        with suppress(NotImplementedError):
            asyncio.get_running_loop().add_signal_handler(number, stop.set)
    await worker.run(stop)
    sys.stdout.flush()
    logging.shutdown()
    os._exit(0)


def _connect(options: argparse.Namespace) -> int:
    address = normalize_address(options.address)
    processor = _load_processor(options.processor)
    store = _store(options.processor)
    _check_state_folder(store.folder)
    existing = next((item for item in store.read() if item.address == address), None)
    api_url = Connection(address=address, name="", token="").api_url
    with httpx.Client(base_url=api_url, timeout=15.0) as client:
        offer = {
            "processorName": processor.name,
            "actions": [
                {"id": action.id, "name": action.name}
                for action in processor.selected_actions(options.only)
            ],
        }
        try:
            request = _checked(client.post("/connect-requests", json=offer)).json()
            minutes, path = round(request["expiresInSeconds"] / 60), request["approvalPath"]
            code = request["code"]
        except httpx.TransportError as error:
            raise CommandError(f"LAREX can't be reached: {error}") from error
        except (KeyError, TypeError, ValueError) as error:
            raise CommandError("There is no LAREX at this address") from error
        print(f"Open {address}{path} as an instance admin and enter this code:")
        print(f"\n    {code}\n")
        if existing is not None:
            print(f"This processor is already connected as {existing.name}. To keep the")
            print("settings of its Actions, select it under Replace an existing processor.")
        print(f"The code is valid for {minutes} minutes. Waiting for the approval …", flush=True)
        name, token = _wait_for_token(client, request)
    store.save(Connection(address=address, name=name, token=token))
    print(f"Connected as {name}. Review its Actions in LAREX before using them.")
    if not _is_running(store):
        print("The processor isn't running; start it with larex-action run.")
    return 0


def _wait_for_token(client: httpx.Client, request: dict[str, Any]) -> tuple[str, str]:
    path = f"/connect-requests/{request['id']}/token"
    headers = {"Authorization": f"Bearer {request['secret']}"}
    deadline = time.monotonic() + request["expiresInSeconds"] + 30
    while time.monotonic() < deadline:
        time.sleep(request["pollSeconds"])
        try:
            response = client.post(path, headers=headers)
            answer = response.json()
            if response.is_success and answer["status"] == "approved":
                return answer["name"], answer["token"]
        except (httpx.TransportError, KeyError, TypeError, ValueError):
            continue
        if not answered_by_larex(response):
            continue
        if response.status_code == 403:
            raise CommandError("The connection was declined in LAREX")
        if response.status_code in {401, 410}:
            break
    raise CommandError("The code has expired; run larex-action connect again")


def _connections(options: argparse.Namespace) -> int:
    store = _store(options.processor)
    status = store.read_status() or {}
    running = _is_running(store)
    states = status.get("connections", {}) if running else {}
    connections = store.read()
    for connection in connections:
        state = states.get(connection.address, "Unknown")
        print(f"{connection.address}  {connection.name}  {state}")
    if not connections:
        print("Not connected to a LAREX yet; run larex-action connect")
    if not running:
        print("The processor isn't running", file=sys.stderr)
        return 1
    return 0


def _disconnect(options: argparse.Namespace) -> int:
    address = normalize_address(options.address)
    store = _store(options.processor)
    connection = next((item for item in store.read() if item.address == address), None)
    if connection is None:
        raise CommandError(f"There is no connection to {address}")
    try:
        response = httpx.delete(
            f"{connection.api_url}/worker/connection",
            headers={"Authorization": f"Bearer {connection.token}"},
            timeout=15.0,
        )
        removed = response.status_code == 204 or (
            response.status_code == 401 and answered_by_larex(response)
        )
    except httpx.TransportError:
        removed = False
    if not removed and not options.force:
        raise CommandError(
            f"{address} didn't confirm the disconnection, so the connection is still configured. "
            "Try again, or add --force if this LAREX no longer exists."
        )
    store.remove(address)
    print(f"Disconnected from {address}")
    if not removed:
        print("LAREX didn't confirm it; if it still exists, an admin should disconnect it there.")
    return 0


def _checked(response: httpx.Response) -> httpx.Response:
    if response.is_success:
        return response
    if response.is_redirect:
        target = response.headers.get("Location", "").partition(API_PATH)[0]
        raise CommandError(f"LAREX redirects to {target or 'another address'}; use that one")
    if response.status_code == 404:
        raise CommandError("This LAREX is too old, or there is no LAREX at this address")
    if response.status_code == 429:
        raise CommandError("Too many attempts; try again in 10 minutes")
    raise CommandError(f"LAREX answered with HTTP {response.status_code}")


def _load_processor(reference: str | None) -> Processor:
    target = reference or _entry_point().value
    module, _, name = target.partition(":")
    if reference is not None:
        sys.path.insert(0, str(Path.cwd()))
    processor = getattr(importlib.import_module(module), name or "processor", None)
    if not isinstance(processor, Processor):
        raise CommandError(f"{target} is not a Processor")
    return processor


def _entry_point() -> metadata.EntryPoint:
    entry_points = list(metadata.entry_points(group=ENTRY_POINT_GROUP))
    if len(entry_points) == 1:
        return entry_points[0]
    if not entry_points:
        raise CommandError(
            f'No processor is installed; add [project.entry-points."{ENTRY_POINT_GROUP}"] to '
            "pyproject.toml or use --processor"
        )
    names = ", ".join(point.value for point in entry_points)
    raise CommandError(f"Several processors are installed ({names}); choose one with --processor")


def _store(reference: str | None) -> ConnectionStore:
    configured = os.getenv("LAREX_STATE_DIR")
    if configured:
        return ConnectionStore(Path(configured))
    if CONTAINER_STATE_DIR.is_dir():
        return ConnectionStore(CONTAINER_STATE_DIR)
    name = (reference or _entry_point().name).replace(":", "-")
    return ConnectionStore(Path.home() / ".larex-action" / name)


def _check_state_folder(folder: Path) -> None:
    try:
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as error:
        raise CommandError(f"Can't create {folder}: {error.strerror}") from error
    if not os.access(folder, os.W_OK):
        raise CommandError(f"Can't write to {folder}")
    in_container = Path("/.dockerenv").exists() or Path("/run/.containerenv").exists()
    mounted = any(path.is_mount() for path in [folder, *folder.parents] if path != Path("/"))
    if in_container and not mounted:
        print(f"Warning: {folder} isn't a volume. The connection is lost when the container")
        print("is recreated.")


def _is_running(store: ConnectionStore) -> bool:
    status = store.read_status()
    if status is None:
        return False
    return time.time() - float(status.get("updatedAt", 0)) < STATUS_MAX_AGE_SECONDS


def _capacity() -> int:
    value = os.getenv("LAREX_MAX_CONCURRENT_RUNS") or "1"
    if not value.isdigit() or int(value) < 1:
        raise CommandError("LAREX_MAX_CONCURRENT_RUNS must be a number of at least 1")
    return int(value)

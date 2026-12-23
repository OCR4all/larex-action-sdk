from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .client import require_https_or_local

API_PATH = "/api/v1/public/actions"
RUN_PATH_MARKER = "/public/actions/"


@dataclass(frozen=True)
class Connection:
    address: str
    name: str
    token: str

    @property
    def api_url(self) -> str:
        return self.address + API_PATH

    def resolve_url(self, url: str) -> str:
        _, marker, path = url.partition(RUN_PATH_MARKER)
        if not marker:
            raise ValueError("LAREX sent a run address outside its Actions API")
        return f"{self.api_url}/{path}"


class ConnectionStore:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.path = folder / "connections.json"
        self.status_path = folder / "worker.json"

    def read(self) -> list[Connection]:
        try:
            content = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        return [
            Connection(address=item["address"], name=item["name"], token=item["token"])
            for item in content["connections"]
        ]

    def save(self, connection: Connection) -> None:
        others = [item for item in self.read() if item.address != connection.address]
        self._write_connections([*others, connection])

    def remove(self, address: str) -> None:
        self._write_connections([item for item in self.read() if item.address != address])

    def read_status(self) -> dict[str, Any] | None:
        try:
            return json.loads(self.status_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return None

    def write_status(self, status: dict[str, Any]) -> None:
        self._write(self.status_path, status)

    def _write_connections(self, connections: list[Connection]) -> None:
        self._write(self.path, {"connections": [asdict(item) for item in connections]})

    def _write(self, path: Path, content: dict[str, Any]) -> None:
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor, name = tempfile.mkstemp(dir=self.folder, prefix=f".{path.name}-")
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                json.dump(content, file, indent=2)
            Path(name).replace(path)
        except BaseException:
            Path(name).unlink(missing_ok=True)
            raise


def normalize_address(address: str) -> str:
    normalized = address.strip().rstrip("/")
    if "://" not in normalized:
        normalized = f"https://{normalized}"
    if "?" in normalized or "#" in normalized:
        raise ValueError("Enter the address of LAREX without a query or fragment")
    require_https_or_local(normalized)
    return normalized

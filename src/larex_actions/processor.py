from __future__ import annotations

import hashlib
import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path

import yaml

from .choices import ParameterValueProvider
from .client import ActionContext

ActionHandler = Callable[[ActionContext], Awaitable[None]]


@dataclass(frozen=True)
class ProcessorAction:
    id: str
    name: str
    definition: str
    digest: str
    handler: ActionHandler


class Processor:
    def __init__(self, name: str, *, package: str) -> None:
        if not name.strip():
            raise ValueError("The processor needs a name")
        self.name = name
        self.release = _package_version(package)
        self.actions: dict[str, ProcessorAction] = {}
        self.choice_providers: dict[str, ParameterValueProvider] = {}
        frame = inspect.currentframe()
        caller = frame.f_back if frame is not None else None
        self._folder = (
            Path(caller.f_code.co_filename).resolve().parent if caller is not None else Path.cwd()
        )

    def action(self, definition: str | Path, handler: ActionHandler) -> None:
        if not inspect.iscoroutinefunction(handler):
            raise TypeError("An Action handler must be an async function")
        path = self._folder / definition
        text = path.read_text(encoding="utf-8")
        content = yaml.safe_load(text)
        if not isinstance(content, dict) or content.get("version") != 2:
            raise ValueError(f"{path} must be an Action definition with version: 2")
        action_id, name = content.get("id"), content.get("name")
        if not isinstance(action_id, str) or not isinstance(name, str) or not action_id or not name:
            raise ValueError(f"{path} needs an id and a name")
        if action_id in self.actions:
            raise ValueError(f"The Action {action_id} is registered twice")
        self.actions[action_id] = ProcessorAction(
            id=action_id,
            name=name,
            definition=text,
            digest="sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest(),
            handler=handler,
        )

    def choices(self, name: str, provider: ParameterValueProvider) -> None:
        if name in self.choice_providers:
            raise ValueError(f"The choices {name} are registered twice")
        self.choice_providers[name] = provider

    def selected_actions(self, only: str | None = None) -> list[ProcessorAction]:
        if not self.actions:
            raise ValueError(f"The processor {self.name} has no Actions")
        if only is None:
            return list(self.actions.values())
        if only not in self.actions:
            raise ValueError(f"Unknown Action {only}; available: {', '.join(self.actions)}")
        return [self.actions[only]]


def _package_version(package: str) -> str | None:
    try:
        return metadata.version(package)
    except metadata.PackageNotFoundError:
        return None

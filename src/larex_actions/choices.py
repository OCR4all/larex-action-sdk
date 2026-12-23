from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import Any

from .models import ParameterChoice

ParameterValueProvider = Callable[
    [],
    Iterable[ParameterChoice | Mapping[str, Any] | str | int | float | bool]
    | Awaitable[Iterable[ParameterChoice | Mapping[str, Any] | str | int | float | bool]],
]


async def load_choices(
    provider: ParameterValueProvider,
) -> list[ParameterChoice]:
    if inspect.iscoroutinefunction(provider):
        raw_values = await provider()
    else:
        raw_values = await asyncio.to_thread(provider)
        if inspect.isawaitable(raw_values):
            raw_values = await raw_values
    if isinstance(raw_values, (str, bytes, Mapping)):
        raise ValueError("parameter value providers must return an iterable of choices")

    choices: list[ParameterChoice] = []
    seen: set[tuple[type[Any], str]] = set()
    for raw_value in raw_values:
        if len(choices) >= 1_000:
            raise ValueError("parameter value providers must not return more than 1000 choices")
        if isinstance(raw_value, ParameterChoice):
            choice = raw_value
        elif isinstance(raw_value, Mapping):
            choice = ParameterChoice.model_validate(raw_value)
        else:
            choice = ParameterChoice(value=raw_value, label=str(raw_value))
        key = (type(choice.value), json.dumps(choice.value, sort_keys=True))
        if key in seen:
            raise ValueError("parameter value providers must not return duplicate values")
        seen.add(key)
        choices.append(choice)
    return choices

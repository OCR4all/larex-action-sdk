from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from larex_actions.cli import main
from larex_actions.connections import Connection, ConnectionStore

from .conftest import larex_error

CONNECTION = Connection("https://larex.example", "Test", "private-worker-token")


def test_connection_store_redacts_tokens_and_replaces_only_the_named_connection(
    tmp_path: Path,
) -> None:
    store = ConnectionStore(tmp_path)
    other = Connection("https://other.example", "Other", "second-token")
    store.save(other)
    store.save(Connection(CONNECTION.address, "Old", "old-token"))
    store.save(CONNECTION)
    assert store.read() == [other, CONNECTION]
    assert CONNECTION.token not in repr(store.read())
    assert store.path.stat().st_mode & 0o077 == 0
    store.remove(CONNECTION.address)
    assert store.read() == [other]


@pytest.mark.parametrize("status", [204, 401, 503, "proxy", "offline"])
def test_disconnect_requires_confirmed_revocation(
    status: int | str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("LAREX_STATE_DIR", str(tmp_path))
    store = ConnectionStore(tmp_path)
    store.save(CONNECTION)

    def delete(url: str, *, headers: dict[str, str], timeout: float) -> httpx.Response:
        assert url == CONNECTION.api_url + "/worker/connection"
        assert headers == {"Authorization": f"Bearer {CONNECTION.token}"}
        if status == "offline":
            raise httpx.ConnectError("unavailable")
        if status == "proxy":
            return httpx.Response(401, text="Access denied by proxy")
        return larex_error(int(status)) if status != 204 else httpx.Response(204)

    monkeypatch.setattr(httpx, "delete", delete)
    result = main(["disconnect", CONNECTION.address])
    output = capsys.readouterr()
    assert CONNECTION.token not in output.out + output.err
    if status in {204, 401}:
        assert result == 0
        assert not store.read()
        assert "Disconnected" in output.out
    else:
        assert result == 1
        assert store.read() == [CONNECTION]
        assert "still configured" in output.err
        assert "Disconnected" not in output.out
        assert main(["disconnect", "--force", CONNECTION.address]) == 0
        assert not store.read()
        assert "an admin should disconnect it" in capsys.readouterr().out


def test_connect_polls_for_approval_and_records_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("LAREX_STATE_DIR", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "action.yml").write_text("version: 2\nid: demo\nname: Demo\n", encoding="utf-8")
    (tmp_path / "smoke_processor.py").write_text(
        "from larex_actions import Processor\n"
        "async def process(ctx): pass\n"
        "processor = Processor('Demo', package='test')\n"
        "processor.action('action.yml', process)\n",
        encoding="utf-8",
    )
    calls: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            assert json.loads(request.content)["actions"] == [{"id": "demo", "name": "Demo"}]
            return httpx.Response(
                200,
                json={
                    "id": "test",
                    "secret": "approval-secret",
                    "code": "ABCD-EFGH",
                    "approvalPath": "/approve",
                    "expiresInSeconds": 60,
                    "pollSeconds": 0,
                },
            )
        assert request.headers["Authorization"] == "Bearer approval-secret"
        if len(calls) == 2:
            return httpx.Response(200, json={"status": "pending"})
        return httpx.Response(
            200, json={"status": "approved", "name": CONNECTION.name, "token": CONNECTION.token}
        )

    client = httpx.Client

    def create_client(**kwargs: Any) -> httpx.Client:
        return client(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(httpx, "Client", create_client)
    monkeypatch.syspath_prepend(str(tmp_path))
    assert main(["--processor", "smoke_processor:processor", "connect", "larex.example/"]) == 0
    assert str(calls[0].url) == CONNECTION.api_url + "/connect-requests"
    assert str(calls[-1].url) == CONNECTION.api_url + "/connect-requests/test/token"
    assert ConnectionStore(tmp_path).read() == [CONNECTION]
    output = capsys.readouterr()
    assert "ABCD-EFGH" in output.out
    assert "approval-secret" not in output.out + output.err
    assert CONNECTION.token not in output.out + output.err

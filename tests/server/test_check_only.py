"""Read-only installed launcher verification must never print an account identifier."""

import asyncio
import importlib
import json
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock

import pytest


@pytest.fixture
def verifier(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(Path(__file__).parents[2]))
    return importlib.import_module("scripts.verify_resilient_stdio")


async def test_check_only_public_runtime_from_disposable_launcher(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    connections: list[bytes] = []

    async def sink(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            connections.append(await reader.readline())
        finally:
            writer.close()

    (tmp_path / "profile" / "Default").mkdir(parents=True)
    server = await asyncio.start_server(sink, "127.0.0.1", 0)
    for key, value in {
        "OZON_PROFILE_DIR": str(tmp_path / "profile"),
        "OZON_STOREFRONT": "public",
        "OZON_ENABLE_CART": "1",
        "OZON_ENABLE_WRITES": "0",
        "OZON_ENABLE_ORDERS": "0",
        "OZON_DISPLAY": "private",
        "OZON_TRANSPORT": "stdio",
        "OZON_PROXY_URL": f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}",
        "OZON_PROXY_REMOTE_DNS": "1",
        "OZON_SUPERVISOR_LOG": str(tmp_path / "supervisor.log"),
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("OZON_BROWSER_CHANNEL", raising=False)
    launcher = str(Path(sys.executable).with_name("ozon-mcp-supervised"))
    async with server:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "scripts.verify_resilient_stdio",
            "--check-only",
            launcher,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        output, error = await process.communicate()
        assert process.returncode == 0, error
    assert b"" in connections  # TCP probe sent no application bytes.
    assert b"ozon.ru" not in b"".join(connections).lower()
    report = json.loads(output)
    assert report["result"] == "PASS"
    assert report["signed_in"] is False
    assert report["browser_display"] == "ready"
    assert report["proxy_tcp"] == "reachable"
    assert report["display_mode"] == "private"
    assert report["upstream"] == "not_tested"
    assert "user_id" not in report


async def test_check_only_stops_before_composer_cookie_read(verifier: ModuleType) -> None:
    client = AsyncMock()
    client.call.return_value = {"storefront": "composer"}
    with pytest.raises(RuntimeError, match="public mode"):
        await verifier._check_only(client)
    client.call.assert_awaited_once_with("runtime_health")


async def test_check_only_sanitizes_mcp_errors(verifier: ModuleType) -> None:
    client = AsyncMock()
    client.call.side_effect = [
        {
            "storefront": "public",
            "display_mode": "private",
            "browser_display": "ready",
            "proxy_tcp": "reachable",
            "upstream": "not_tested",
        },
        RuntimeError("secret account identifier"),
    ]
    with pytest.raises(RuntimeError, match="Sign-in is unknown") as escaped:
        await verifier._check_only(client)
    assert "secret" not in str(escaped.value)

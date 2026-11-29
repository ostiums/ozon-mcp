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


@pytest.mark.parametrize("wait_for", ["drain", "reply"])
async def test_rpc_deadline_covers_drain_and_unrelated_notifications(
    verifier: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, wait_for: str
) -> None:
    protocol = importlib.import_module("scripts.verify_parallel_stdio")
    monkeypatch.setattr(protocol, "_REQUEST_TIMEOUT", 0.09)
    client = verifier.Client("fixture", "deadline", tmp_path)
    if wait_for == "drain":
        child = "import time; time.sleep(0.5)"
        arguments = {"text": "x" * 1_000_000}
    else:
        child = """
import sys, time
sys.stdin.readline()
for _ in range(25):
    print('{"jsonrpc":"2.0","method":"notifications/message"}', flush=True)
    time.sleep(0.015)
print('{"id":1,"result":{}}', flush=True)
"""
        arguments = {}
    client.process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", child, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE
    )
    try:
        with pytest.raises(TimeoutError):
            await client.request("fixture", arguments)
    finally:
        await client.kill()


@pytest.mark.parametrize("close_failure", ["timeout", "nonzero"])
async def test_check_only_prints_success_only_after_clean_exit(
    verifier: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    close_failure: str,
    tmp_path: Path,
) -> None:
    protocol = importlib.import_module("scripts.verify_parallel_stdio")
    monkeypatch.setattr(protocol, "_CLOSE_TIMEOUT", 0.1)
    client = verifier.Client("fixture", "shutdown", tmp_path)
    after_eof = "time.sleep(1)" if close_failure == "timeout" else "sys.exit(2)"
    client.process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", f"import sys, time; sys.stdin.buffer.read(); {after_eof}", stdin=asyncio.subprocess.PIPE
    )
    monkeypatch.setattr(verifier, "Client", lambda *_args: client)
    monkeypatch.setattr(verifier, "_check_only", AsyncMock(return_value={"result": "PASS"}))
    try:
        with pytest.raises(RuntimeError, match="launcher"):
            await verifier.verify("fixture", check_only=True)
        if close_failure == "timeout":
            assert client.process.returncode is None
        else:
            assert client.process.returncode == 2
        assert not capsys.readouterr().out
    finally:
        await client.kill()

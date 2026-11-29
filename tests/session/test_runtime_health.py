"""Local-only browser/network failure and recovery through the operator probes and reader."""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from contextlib import closing
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest
from playwright.async_api import async_playwright
from pydantic import SecretStr

from ozon_mcp.errors import OzonError, UpstreamError
from ozon_mcp.parsing.public_storefront import products_from_document
from ozon_mcp.services import runtime
from ozon_mcp.session import public_reader
from ozon_mcp.session.public_reader import matches_public_url, read_owned_public
from ozon_mcp.settings import OzonSettings

if TYPE_CHECKING:
    from playwright.async_api import Page


async def _read(page: Page, url: str) -> dict:
    return await read_owned_public(
        page, url, deadline=time.monotonic() + 4, total_ms=4000, check_title=lambda _title: None
    )


def _accept_fixture_origin(actual: str, requested: str) -> bool:
    """Substitute the reserved fixture origin only for the canonical-URL comparison."""
    local = "http://catalog.invalid/"
    if not actual.startswith(local) or not requested.startswith(local):
        return False
    return matches_public_url("https://www.ozon.ru/" + actual[len(local) :], requested)


class _Proxy:
    body = b"""<div data-widget="infiniteVirtualPaginator"><div class="tileGridDesktop">
      <div class="tile-root" data-index="0"><a target="_blank" href="/product/fixture-12345678/">
      <span class="tsBody500Medium">Fixture product</span></a>
      <span class="tsHeadline500Medium">123</span></div></div></div>"""

    def __init__(self) -> None:
        self.requests: list[bytes] = []
        self.empty_connection = asyncio.Event()
        self.status = "403 Forbidden"

    async def reply(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            data = await reader.readline()
            if not data:
                self.empty_connection.set()
                return
            self.requests.append(data)
            await reader.readuntil(b"\r\n\r\n")
            headers = f"HTTP/1.1 {self.status}\r\nContent-Type: text/html\r\nContent-Length: {len(self.body)}\r\n\r\n"
            writer.write(headers.encode() + self.body)
            await writer.drain()
        finally:
            writer.close()


async def test_proxy_refusal_and_http_status_through_one_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    proxy_fixture = _Proxy()
    async with asyncio.timeout(20), async_playwright() as pw:
        with closing(socket.socket()) as holder:
            holder.bind(("127.0.0.1", 0))
            port = holder.getsockname()[1]
            proxy = f"http://127.0.0.1:{port}"
            url = "http://catalog.invalid/search/?private=account-token"
            settings = OzonSettings(storefront="composer", proxy_url=SecretStr(f"http://user:secret@127.0.0.1:{port}"))
            monkeypatch.setattr(runtime, "get_settings", lambda: settings)
            monkeypatch.setattr(runtime, "get_session", Mock(side_effect=AssertionError("composer launch")))
            health = await runtime.runtime_health()
            assert health.proxy_tcp == "unreachable"
            assert health.browser_display == "not_probed"
            browser = await pw.chromium.launch(proxy={"server": proxy})
            page = await browser.new_page()
            async with page.expect_event("framenavigated", predicate=lambda frame: frame == page.main_frame):
                with pytest.raises(UpstreamError, match="ERR_PROXY_CONNECTION_FAILED") as refused:
                    await _read(page, url)
            assert "private" not in str(refused.value)
            async with await asyncio.start_server(proxy_fixture.reply, sock=holder.dup()):
                health = await runtime.runtime_health()
                assert health.proxy_tcp == "reachable"
                assert health.upstream == "not_tested"
                await proxy_fixture.empty_connection.wait()
                assert b"catalog.invalid" not in b"".join(proxy_fixture.requests)
                for private in ("127.0.0.1", "secret", str(port)):
                    assert private not in health.model_dump_json()
                with pytest.raises(UpstreamError, match="HTTP 403") as rejected:
                    await _read(page, url)
                assert any(b"catalog.invalid/search/" in data for data in proxy_fixture.requests)
                assert "private" not in str(rejected.value)
                proxy_fixture.status = "200 OK"
                prior = len(proxy_fixture.requests)

                monkeypatch.setattr(public_reader, "matches_public_url", _accept_fixture_origin)
                document = await _read(page, url)
                products = products_from_document(document)
                assert products
                assert products[0].title == "Fixture product"
                assert any(b"catalog.invalid/search/" in data for data in proxy_fixture.requests[prior:])
            await browser.close()


async def test_slow_browser_probe_is_bounded_and_shared(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = OzonSettings(storefront="public", proxy_url=None)
    entered = threading.Event()
    release = threading.Event()

    def frozen() -> None:
        entered.set()
        assert release.wait(timeout=3)

    probe = Mock(side_effect=frozen)
    monkeypatch.setattr(runtime, "get_settings", lambda: settings)
    monkeypatch.setattr(runtime, "get_session", lambda: SimpleNamespace(probe_public_browser=probe))
    monkeypatch.setattr(runtime, "_BROWSER_SECONDS", 0.04)
    try:
        first = await runtime.runtime_health()
        assert first.browser_display == "timeout"
        assert entered.is_set()
        assert first.proxy_tcp == "not_configured"
        second = await runtime.runtime_health()
        assert second.browser_display == "timeout"
        assert probe.call_count == 1
    finally:
        release.set()
        assert runtime._browser_probe.pending is not None
        await runtime._browser_probe.pending

    probe.side_effect = OzonError("Shared browser launch failed: private host and credentials")
    failed = await runtime.runtime_health()
    assert failed.browser_error == "browser_launch_failed"
    assert "credentials" not in failed.model_dump_json()
    probe.side_effect = None
    assert (await runtime.runtime_health()).browser_display == "ready"


@pytest.mark.parametrize(
    ("origin", "expected"),
    [
        ({"vcs_info": {"vcs": "git", "commit_id": "a" * 40}}, "a" * 40),
        ({"vcs_info": {"vcs": "git", "commit_id": "https://secret.invalid"}}, None),
        ({"dir_info": {"editable": True}}, None),
        ({"vcs_info": {"vcs": "other", "commit_id": "a" * 40}}, None),
    ],
)
def test_installation_identity_reveals_only_valid_git_commit(
    monkeypatch: pytest.MonkeyPatch, origin: dict, expected: str | None
) -> None:
    metadata = json.dumps({"url": "https://secret.invalid", **origin})
    dist = SimpleNamespace(version="1.5.0", read_text=lambda _name: metadata)
    monkeypatch.setattr(runtime, "distribution", lambda _name: dist)
    runtime._installation.cache_clear()
    try:
        assert runtime._installation() == ("1.5.0", expected)
    finally:
        runtime._installation.cache_clear()


async def test_proxy_dns_stall_does_not_queue_more_lookups(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = OzonSettings(storefront="composer", proxy_url=SecretStr("http://proxy.invalid:8080"))
    release = threading.Event()
    entered = threading.Event()

    def resolve(*_args: object, **_kwargs: object) -> list:
        entered.set()
        assert release.wait(timeout=3)
        return []

    resolver = Mock(side_effect=resolve)
    monkeypatch.setattr(runtime, "get_settings", lambda: settings)
    monkeypatch.setattr(runtime, "_PROXY_SECONDS", 0.04)
    monkeypatch.setattr(runtime.socket, "getaddrinfo", resolver)
    try:
        assert (await runtime.runtime_health()).proxy_tcp == "timeout"
        assert entered.is_set()
        assert (await runtime.runtime_health()).proxy_tcp == "timeout"
        assert resolver.call_count == 1
    finally:
        release.set()
        assert runtime._proxy_probe.pending is not None
        await runtime._proxy_probe.pending

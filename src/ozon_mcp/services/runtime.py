"""Local operator probes. Both run independently of upstream access and permissions."""

from __future__ import annotations

import asyncio
import json
import re
import socket
import time
from functools import cache
from importlib.metadata import PackageNotFoundError, distribution
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from playwright.sync_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError

from ozon_mcp.dependencies import get_session, run_blocking
from ozon_mcp.errors import OzonError, ProfileOwnerTimeoutError
from ozon_mcp.models.session import BrowserDisplay, ProxyTCP, RuntimeHealth
from ozon_mcp.settings import get_settings

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine

_PROXY_SECONDS = 2.0
_BROWSER_SECONDS = 25.0


class _Probe[T]:
    """Concurrent and timed-out callers share at most one outstanding worker operation."""

    def __init__(self, check: Callable[[], Coroutine[Any, Any, T]]) -> None:
        self.check = check
        self.pending: asyncio.Task[T] | None = None

    async def within(self, seconds: float) -> T:
        if self.pending is None or self.pending.done():
            self.pending = asyncio.create_task(self.check())
        async with asyncio.timeout(seconds):
            return await asyncio.shield(self.pending)


@cache
def _installation() -> tuple[str | None, str | None]:
    try:
        dist = distribution("ozon-mcp")
    except PackageNotFoundError:
        return None, None
    try:
        origin = json.loads(dist.read_text("direct_url.json") or "{}")
    except (OSError, ValueError):
        return dist.version, None
    vcs = origin.get("vcs_info") if isinstance(origin, dict) else None
    if isinstance(vcs, dict) and vcs.get("vcs") == "git":
        commit: object = vcs.get("commit_id")
        if isinstance(commit, str) and re.fullmatch(r"[a-fA-F0-9]{40}(?:[a-fA-F0-9]{24})?", commit):
            return dist.version, str.lower(commit)
    return dist.version, None


def _connect_proxy() -> ProxyTCP:
    proxy = get_settings().proxy_url
    if proxy is None:
        return "not_configured"
    endpoint = urlsplit(proxy.get_secret_value())
    deadline = time.monotonic() + _PROXY_SECONDS
    try:
        addresses = socket.getaddrinfo(endpoint.hostname, endpoint.port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return "unreachable"
    for family, kind, protocol, _, address in addresses:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return "timeout"
        try:
            with socket.socket(family, kind, protocol) as connection:
                connection.settimeout(remaining)
                connection.connect(address)
        except TimeoutError:
            return "timeout"
        except OSError:
            continue
        return "reachable"
    return "unreachable"


async def _check_proxy() -> ProxyTCP:
    return await asyncio.to_thread(_connect_proxy)


async def _check_browser() -> tuple[BrowserDisplay, str | None]:
    try:
        await run_blocking(lambda: get_session().probe_public_browser())
    except ProfileOwnerTimeoutError as exc:
        return "timeout", exc.code.value
    except (PlaywrightTimeoutError, TimeoutError):
        return "timeout", "browser_probe_timeout"
    except OzonError as exc:
        # Owner messages can include system-specific launch detail. Health
        # returns only fixed categories. session_status retains the operator error.
        if "Shared browser launch failed:" in str(exc):
            return "unavailable", "browser_launch_failed"
        return "unavailable", exc.code.value
    except (OSError, PlaywrightError, RuntimeError, ValueError):
        return "unavailable", "browser_probe_failed"
    return "ready", None


_proxy_probe = _Probe(_check_proxy)
_browser_probe = _Probe(_check_browser)


async def _proxy_status() -> ProxyTCP:
    try:
        return await _proxy_probe.within(_PROXY_SECONDS)
    except TimeoutError:
        return "timeout"


async def _browser_status() -> tuple[BrowserDisplay, str | None]:
    if get_settings().storefront != "public":
        return "not_probed", None
    try:
        return await _browser_probe.within(_BROWSER_SECONDS)
    except TimeoutError:
        return "timeout", "browser_probe_timeout"


async def runtime_health() -> RuntimeHealth:
    settings = get_settings()
    (browser, error), proxy = await asyncio.gather(_browser_status(), _proxy_status())
    version, commit = _installation()
    return RuntimeHealth(
        storefront=settings.storefront,
        display_mode=settings.display,
        browser_display=browser,
        browser_error=error,
        proxy_tcp=proxy,
        package_version=version,
        git_commit=commit,
    )

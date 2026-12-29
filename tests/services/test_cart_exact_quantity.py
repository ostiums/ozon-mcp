"""Quantity retries through the real session worker, with an additive cart."""

import asyncio
import threading
from typing import Any

import pytest

from ozon_mcp.services import cart
from ozon_mcp.settings import OzonSettings
from ozon_mcp.tools import cart as tools
from support import FakeSession, page


def _cart(*items: dict[str, Any]) -> dict[str, Any]:
    return page(header={"tabs": [{"name": "Корзина", "count": len(items)}]}, cartSplit={"cartItems": items})


async def test_retry_while_cancelled_call_still_runs_adds_only_once(
    session: FakeSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cart, "get_settings", lambda: OzonSettings(enable_cart=True))
    started, release = threading.Event(), threading.Event()
    units = 0

    def add() -> dict[str, Any]:
        nonlocal units
        started.set()
        assert release.wait(5)
        units += session.performed[-1][1][0]["quantity"]
        session.pages["/cart"] = _cart({"product": {"id": "123"}, "controls": {"quantity": {"current": units}}})
        return {}

    session.pages["/cart"] = _cart()
    session.actions["v2/addToCart"] = add
    first = asyncio.create_task(tools.set_cart_quantity("123", 1))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        retry = asyncio.create_task(tools.set_cart_quantity("123", 1))
        await asyncio.sleep(0)
    finally:
        release.set()
    result = await retry
    assert units == 1
    assert result.ok
    assert session.performed == [("v2/addToCart", [{"id": 123, "quantity": 1}])]
    assert session.posted == []

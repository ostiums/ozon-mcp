import asyncio
import os
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from ozon_mcp.errors import UpstreamError
from ozon_mcp.services import cart
from ozon_mcp.settings import OzonSettings
from ozon_mcp.tools import cart as tools
from ozon_mcp.utils.serde import dumps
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


def _action(name: str, **params: Any) -> dict[str, Any]:
    return {
        "id": "changeQuantity" if name == "changeItemQuantity" else "removeCartSplit",
        "behavior": "BEHAVIOR_TYPE_REFRESH",
        "link": "/cart",
        "params": {"postBody": dumps({"name": name, "params": dumps(params)})},
    }


def _line(current: int = 2) -> dict[str, Any]:
    return {
        "product": {"id": "123"},
        "checkbox": {"isChecked": False},
        "controls": {
            "quantity": {
                "minimum": 1,
                "maximum": 5,
                "multiplicity": 1,
                "current": current,
                "common": {"action": _action("changeItemQuantity", item=123, quantity="{qty}")},
            },
            "deleteButton": {"common": {"action": _action("deleteItems", items=["123"], previousItem="456")}},
        },
    }


@pytest.mark.parametrize("target", [1, 5])
def test_change_uses_only_the_matching_second_page_control(session: FakeSession, writes_on: None, target: int) -> None:
    other = {"product": {"id": "456"}, "checkbox": {"isChecked": True}, "controls": {"quantity": {"current": 1}}}
    session.pages = {
        "/cart?next": lambda: page(cartSplit={"cartItems": [_line(target if session.posted else 2)]}),
        "/cart": page(
            header={"tabs": [{"name": "Корзина", "count": 2}]},
            cartSplit={"cartItems": [other]},
            paginator={"nextPage": "/cart?next"},
        ),
    }
    assert cart.set_cart_quantity("123", target).ok
    assert cart.set_cart_quantity("123", target).ok
    assert session.performed == []
    assert session.posted == [
        ("/cart", {"name": "changeItemQuantity", "params": dumps({"item": 123, "quantity": str(target)})})
    ]
    assert "postBody" not in cart.get_cart().model_dump_json()


@pytest.mark.parametrize("target", [0, 1])
def test_conflicting_page_counts_cannot_prove_absence(session: FakeSession, writes_on: None, target: int) -> None:
    first = page(
        header={"name": "Корзина", "count": 2},
        cartSplit={"cartItems": [{"product": {"id": "456"}}]},
        paginator={"nextPage": "/cart?second"},
    )
    session.pages = {
        "/cart?second": page(
            header={"name": "Корзина", "count": 3},
            cartSplit={"cartItems": [{"product": {"id": "789"}}]},
            paginator={"nextPage": "/cart?third"},
        ),
        "/cart?third": page(cartSplit={"cartItems": [_line()]}),
        "/cart": lambda: first if target or session.posted else _cart(_line()),
    }
    result = cart.set_cart_quantity("123", target)
    assert not result.ok
    assert not session.performed
    if target == 0:
        assert len(session.posted) == 1
        assert "unknown" in (result.detail or "")
    else:
        assert not session.posted


@pytest.mark.parametrize("picker", [True, False])
def test_remove_uses_delete_even_without_a_quantity_picker(
    session: FakeSession, writes_on: None, *, picker: bool
) -> None:
    item = _line()
    if not picker:
        del item["controls"]["quantity"]
    session.pages["/cart"] = lambda: _cart() if session.posted else _cart(item)
    assert cart.set_cart_quantity("123", 0).ok
    assert cart.set_cart_quantity("123", 0).ok
    assert session.posted == [("/cart", {"name": "deleteItems", "params": '{"items":["123"],"previousItem":"456"}'})]
    assert session.performed == []


@pytest.mark.parametrize("sku", ["", "0123", "+123", " 123", "１２３", "0", "1_23"])
def test_sku_aliases_cannot_trigger_an_add(session: FakeSession, writes_on: None, sku: str) -> None:
    session.pages["/cart"] = _cart(_line())
    assert not cart.set_cart_quantity(sku, 1).ok
    assert not session.performed
    assert not session.posted


@pytest.mark.parametrize(
    "snapshot",
    [
        page(cartSplit={"cartItems": []}),
        page(header={"name": "Корзина", "count": False}),
        page(header={"tabs": [{"name": "Корзина", "count": 0}, {"name": "Корзина", "count": 1}]}),
        page(header={"name": "Корзина", "count": 2}, cartSplit={"cartItems": [_line()]}),
        _cart(_line(), _line()),
        _cart({"product": {}}),
        _cart({"product": {"id": "0123"}}),
    ],
)
def test_unreliable_cart_never_authorizes_a_write(
    session: FakeSession, writes_on: None, snapshot: dict[str, Any]
) -> None:
    session.pages["/cart"] = snapshot
    assert not cart.set_cart_quantity("123", 1).ok
    assert not session.performed
    assert not session.posted


def test_unrelated_broken_banner_does_not_hide_an_exact_split(session: FakeSession, writes_on: None) -> None:
    snapshot = _cart(_line())
    snapshot["widgetStates"] = {"cartSplitBanner-2": "{", **snapshot["widgetStates"]}
    session.pages["/cart"] = snapshot
    assert cart.set_cart_quantity("123", 2).ok
    assert not session.performed
    assert not session.posted


@pytest.mark.parametrize("split", ["{", "[]", "null", "{}", '{"cartItems":null}', '{"cartItems":{}}'])
@pytest.mark.parametrize("target", [0, 1])
def test_malformed_split_cannot_prove_absence(session: FakeSession, writes_on: None, split: str, target: int) -> None:
    broken = _cart()
    broken["widgetStates"]["cartSplit-2"] = split
    session.pages["/cart"] = lambda: broken if target or session.posted else _cart(_line())
    result = cart.set_cart_quantity("123", target)
    assert not result.ok
    assert not session.performed
    assert len(session.posted) == (1 if target == 0 else 0)
    if target == 0:
        assert "unknown" in (result.detail or "")
    assert cart.get_cart().item_count == 0


@pytest.mark.parametrize(
    ("target", "action"),
    [
        (1, {}),
        (1, {"link": "/cart", "params": {"postBody": "invalid"}}),
        (1, {"link": "/cart", "params": {"postBody": dumps({"name": "changeItemQuantity", "params": "[]"})}}),
        (1, _action("changeItemQuantity", item=456, quantity="{qty}")),
        (1, _action("changeItemQuantity", item=123, quantity="{qty}", items=["456"])),
        (1, _action("changeItemQuantity", item=123, quantity="3")),
        (1, _action("changeItemQuantity", item=123, quantity="{qty}") | {"id": "changeCheckbox"}),
        (1, _action("changeItemQuantity", item=123, quantity="{qty}") | {"link": "/checkout"}),
        (0, _action("selectItems", items=["123"])),
        (0, _action("deleteItems", items=["456"])),
        (0, _action("deleteItems", items=["123", "456"])),
        (0, _action("deleteItems", items=["123"], mode="all")),
    ],
)
def test_refuse_unsafe_controls(session: FakeSession, writes_on: None, target: int, action: dict[str, Any]) -> None:
    item = _line()
    item["controls"]["quantity" if target else "deleteButton"]["common"]["action"] = action
    session.pages["/cart"] = _cart(item)
    assert not cart.set_cart_quantity("123", target).ok
    assert not session.performed
    assert not session.posted


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("minimum", 4),
        ("maximum", 2),
        ("multiplicity", 2),
        ("multiplicity", 0),
        ("minimum", True),
        ("current", None),
        ("current", True),
    ],
)
def test_refuse_invalid_quantity_changes(session: FakeSession, writes_on: None, field: str, value: int | None) -> None:
    item = _line()
    item["controls"]["quantity"][field] = value
    session.pages["/cart"] = _cart(item)
    assert not cart.set_cart_quantity("123", 3).ok
    assert not session.performed
    assert not session.posted


def _lost_reply() -> dict[str, Any]:
    raise TimeoutError("private message")


@pytest.mark.parametrize(
    ("after", "expected"),
    [
        (_cart(_line(1)), None),
        (_cart(_line(4)), "4"),
        (_cart(), "unknown"),
        (page(), "unknown"),
        (_lost_reply, "unknown"),
    ],
)
def test_lost_add_reply_requires_readback(
    session: FakeSession, writes_on: None, after: Any, expected: str | None
) -> None:
    session.pages["/cart"] = _cart()

    def add() -> dict[str, Any]:
        session.pages["/cart"] = after
        return _lost_reply()

    session.actions["v2/addToCart"] = add
    result = cart.set_cart_quantity("123", 1)
    assert session.fetched == ["/cart", "/cart"]
    assert len(session.performed) == 1
    assert "private message" not in (result.detail or "")
    assert result.ok is (expected is None)
    if expected:
        assert expected in (result.detail or "")


def test_delete_only_line_cannot_be_added_again(session: FakeSession, writes_on: None) -> None:
    item = _line()
    del item["controls"]["quantity"]
    session.pages["/cart"] = _cart(item)
    result = cart.set_cart_quantity("123", 1)
    assert not result.ok
    assert "unknown" in (result.detail or "")
    assert not session.performed
    assert not session.posted


def test_incomplete_readback_cannot_verify_removal(session: FakeSession, writes_on: None) -> None:
    incomplete = page(header={"name": "Корзина", "count": 1})
    session.pages["/cart"] = lambda: incomplete if session.posted else _cart(_line())
    result = cart.set_cart_quantity("123", 0)
    assert not result.ok
    assert "unknown" in (result.detail or "")
    assert len(session.posted) == 1


def test_present_line_without_quantity_cannot_confirm_a_change(session: FakeSession, writes_on: None) -> None:
    item = _line()
    del item["controls"]["quantity"]
    session.pages["/cart"] = lambda: _cart(item) if session.posted else _cart(_line())
    result = cart.set_cart_quantity("123", 1)
    assert not result.ok
    assert "present" in (result.detail or "")
    assert "unknown" in (result.detail or "")


def test_refusal_reports_the_observed_quantity(session: FakeSession, writes_on: None) -> None:
    session.pages["/cart"] = _cart(_line(4))
    result = cart.set_cart_quantity("123", 9)
    assert not result.ok
    assert "4" in (result.detail or "")
    assert not session.posted
    assert not session.performed


def test_preflight_reports_only_the_domain_code(session: FakeSession, writes_on: None) -> None:
    def unavailable() -> dict[str, Any]:
        raise UpstreamError(503, "private message")

    session.pages["/cart"] = unavailable
    result = cart.set_cart_quantity("123", 1)
    assert not result.ok
    assert "[upstream_unavailable]" in (result.detail or "")
    assert "private message" not in (result.detail or "")
    assert not session.performed
    assert not session.posted


@pytest.mark.parametrize(
    "reply",
    [
        _lost_reply,
        {},
        {"_httpStatus": 0},
        {"_httpStatus": 202},
        {"_httpStatus": 302},
        {"_httpStatus": 408},
        {"_httpStatus": 503},
        {"_httpStatus": "200"},
        {"_httpStatus": -1},
    ],
)
def test_unresolved_add_blocks_immediate_retries(session: FakeSession, writes_on: None, reply: Any) -> None:
    session.pages["/cart"] = _cart()
    session.actions["v2/addToCart"] = reply
    first = cart.set_cart_quantity("123", 1)
    assert not first.ok
    assert "unknown" in (first.detail or "")

    for target in (1, 0):
        retry = cart.set_cart_quantity("123", target)
        assert not retry.ok
        assert "unknown" in (retry.detail or "")
        assert "0" in (retry.detail or "")
        assert "second" in (retry.detail or "")
    assert len(session.performed) == 1

    session.pages["/cart"] = _cart(_line(1))
    assert cart.set_cart_quantity("123", 1).ok
    session.pages["/cart"] = _cart()
    assert cart.set_cart_quantity("123", 0).ok
    assert len(session.performed) == 1


@pytest.mark.parametrize("status", [200, 201])
def test_completed_add_with_verified_absence_explains_how_to_retry(
    session: FakeSession, writes_on: None, status: int
) -> None:
    session.pages["/cart"] = _cart()
    session.actions["v2/addToCart"] = {"_httpStatus": status}
    result = cart.set_cart_quantity("123", 1)
    assert not result.ok
    detail = result.detail or ""
    assert "unknown" not in detail
    assert "out of stock" in detail
    assert "not orderable" in detail
    assert "apparel" in detail
    assert "variant SKU" in detail
    assert "product_details" in detail

    session.pages["/cart"] = lambda: _cart(_line(1)) if len(session.performed) == 2 else _cart()
    assert cart.set_cart_quantity("123", 1).ok
    assert len(session.performed) == 2


def test_interrupted_add_requires_a_complete_read_started_after_expiry(
    session: FakeSession, writes_on: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupt() -> dict[str, Any]:
        raise asyncio.CancelledError

    session.pages["/cart"] = _cart()
    session.actions["v2/addToCart"] = interrupt
    with pytest.raises(asyncio.CancelledError):
        cart.set_cart_quantity("123", 1)
    started = next(tmp_path.rglob("*.pending")).stat().st_mtime
    now = started + 60.25
    monkeypatch.setattr(time, "time", lambda: now)
    retry = cart.set_cart_quantity("123", 0)
    assert not retry.ok
    assert "in 60 seconds" in (retry.detail or "")

    def slow_read() -> dict[str, Any]:
        nonlocal now
        now = started + 120
        return _cart()

    now = started + 119.5
    session.pages["/cart"] = slow_read
    retry = cart.set_cart_quantity("123", 1)
    assert not retry.ok
    assert "Retry now" in (retry.detail or "")
    session.pages["/cart"] = page(header={"name": "Корзина", "count": 1})
    assert not cart.set_cart_quantity("123", 1).ok
    assert len(session.performed) == 1

    session.pages["/cart"] = lambda: _cart(_line(1)) if len(session.performed) == 2 else _cart()
    session.actions["v2/addToCart"] = {"_httpStatus": 200}
    assert cart.set_cart_quantity("123", 1).ok
    assert len(session.performed) == 2


def test_future_marker_blocks_at_most_one_window(
    session: FakeSession, writes_on: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session.pages["/cart"] = _cart()
    session.actions["v2/addToCart"] = {"_httpStatus": 202}
    assert not cart.set_cart_quantity("123", 1).ok
    marker = next(tmp_path.rglob("*.pending"))
    now = marker.stat().st_mtime
    os.utime(marker, (now + 3600, now + 3600))
    monkeypatch.setattr(time, "time", lambda: now)
    assert not cart.set_cart_quantity("123", 0).ok
    now += 120
    assert cart.set_cart_quantity("123", 0).ok
    assert len(session.performed) == 1


def test_incomplete_readback_keeps_add_pending(session: FakeSession, writes_on: None) -> None:
    session.pages["/cart"] = lambda: page() if len(session.fetched) == 2 else _cart()
    session.actions["v2/addToCart"] = {"_httpStatus": 200}
    assert not cart.set_cart_quantity("123", 1).ok
    assert not cart.set_cart_quantity("123", 1).ok
    assert len(session.performed) == 1


def test_complete_refusal_allows_retry(session: FakeSession, writes_on: None) -> None:
    session.pages["/cart"] = _cart()
    session.actions["v2/addToCart"] = {"_httpStatus": 400}
    assert not cart.set_cart_quantity("123", 1).ok
    session.pages["/cart"] = lambda: _cart(_line(1)) if len(session.performed) == 2 else _cart()
    assert cart.set_cart_quantity("123", 1).ok
    assert len(session.performed) == 2


def test_pending_add_is_specific_to_profile_and_sku(
    session: FakeSession, writes_on: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    session.pages["/cart"] = _cart()
    session.actions["v2/addToCart"] = _lost_reply
    for profile, sku in (("a", "123"), ("a", "456"), ("b", "123"), ("a", "123")):
        monkeypatch.setattr(cart.get_settings(), "profile_dir", tmp_path / profile)
        assert not cart.set_cart_quantity(sku, 1).ok
    assert [body[0]["id"] for _, body in session.performed] == [123, 456, 123]


def test_competing_caller_cannot_read_until_verification_finishes(session: FakeSession, writes_on: None) -> None:
    def read() -> dict[str, Any]:
        session.pages["/cart"] = _cart()
        contender = cart.set_cart_quantity("123", 1)
        assert not contender.ok
        assert "busy" in (contender.detail or "")
        session.pages["/cart"] = read
        return _cart(_line(1)) if session.performed else _cart()

    session.pages["/cart"] = read
    assert cart.set_cart_quantity("123", 1).ok
    assert session.fetched == ["/cart", "/cart"]
    assert len(session.performed) == 1


@pytest.mark.parametrize("operation", ["touch", "unlink"])
def test_failed_retry_storage_prevents_dispatch_or_reports_readback(
    session: FakeSession, writes_on: None, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    def unavailable(*args: Any, **kwargs: Any) -> None:
        raise PermissionError("private message")

    session.pages["/cart"] = lambda: _cart(_line(4)) if session.performed else _cart()
    monkeypatch.setattr(Path, operation, unavailable)
    result = cart.set_cart_quantity("123", 1)
    assert not result.ok
    assert "private message" not in (result.detail or "")
    if operation == "touch":
        assert not session.performed
    else:
        assert len(session.performed) == 1
        assert "4" in (result.detail or "")

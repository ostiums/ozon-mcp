"""Read the whole cart and use its line controls for existing products."""

import math
import os
import time
from pathlib import Path
from typing import Any, Final

from playwright.sync_api import Error as PlaywrightError

from ozon_mcp.dependencies import get_session
from ozon_mcp.errors import CartDisabledError, OzonError
from ozon_mcp.models.cart import Cart, CartItem
from ozon_mcp.models.common import WriteResult
from ozon_mcp.parsing.cart import CartLine, parse_cart, valid_sku
from ozon_mcp.parsing.common import declared_count, next_pages
from ozon_mcp.session.shared_browser import cart_lock
from ozon_mcp.settings import get_settings
from ozon_mcp.utils.serde import dumps

# The header states the cart's real size on this tab.
_CART_TAB: Final = "Корзина"
_MAX_CART_PAGES: Final = 30
_PENDING_ADD_SECONDS: Final = 120
_TRANSPORT_ERRORS: Final = (OSError, RuntimeError, PlaywrightError)
_READ_ERRORS: Final = (*_TRANSPORT_ERRORS, AttributeError, KeyError, TypeError, ValueError)

# Modes Ozon itself sends from the checkboxes; SPECIFIED variants are idempotent
# (they set a state, they do not toggle).
_SELECT: Final = "MODE_SELECT_SPECIFIED"
_UNSELECT: Final = "MODE_UNSELECT_SPECIFIED"
_SELECT_ALL: Final = "MODE_SELECT_ALL"
SELECTION_MODES: Final = ("only", "add", "remove", "all", "none")


def _require_cart() -> None:
    if not get_settings().cart_enabled:
        raise CartDisabledError


def get_cart() -> Cart:
    """The whole cart, following the scroll pagination.

    Ozon serves the cart four items at a time and offers more than one
    paginator, shuffled between requests, only one of which continues the items
    — so the walk tries each in turn and keeps going until it has as many items
    as the cart itself says it holds. Without that, the same call answered 38
    items or 4 depending on which paginator came first, and a caller choosing
    what to order had no way to tell.
    """
    return _read_cart()


def _read_cart(*, lines: dict[str, CartLine] | None = None) -> Cart:
    session = get_session()
    data = session.fetch("/cart")
    cart = parse_cart(data, lines=lines)
    cart.total_items = declared_count(data, tab=_CART_TAB, strict=lines is not None)
    seen = {item.id for item in cart.items}
    for _ in range(_MAX_CART_PAGES):
        if cart.total_items is not None and len(cart.items) >= cart.total_items:
            break
        fresh: list[CartItem] = []
        for following in next_pages(data):
            page_data = session.fetch(following, backend="entrypoint")
            if lines is not None:
                total = declared_count(page_data, tab=_CART_TAB, strict=True)
                if total is not None and total != cart.total_items:
                    raise ValueError("Cart size changed during pagination")
            page = parse_cart(page_data, lines=lines)
            fresh = [item for item in page.items if item.id and item.id not in seen]
            if fresh:
                data = page_data
                cart.groups += [group for group in page.groups if group not in cart.groups]
                break
        if not fresh:
            break
        seen.update(item.id for item in fresh)
        cart.items += fresh
    cart.item_count = len(cart.items)
    return cart


def _read_line(sku: str) -> CartLine | None:
    lines: dict[str, CartLine] = {}
    cart = _read_cart(lines=lines)
    if cart.total_items != len(lines):
        raise ValueError("Incomplete cart")
    return lines.get(sku)


def _observed(sku: str, line: CartLine | None) -> str:
    if line and line.current is None:
        return f"SKU {sku} is present but its quantity is unknown."
    return f"The cart holds {line.current if line else 0} of SKU {sku}."


def set_cart_quantity(sku: str, quantity: int) -> WriteResult:
    """Set the exact quantity. Zero removes the item.

    Use addToCart only for absent SKUs because it can increment an existing quantity.
    """
    _require_cart()
    if not valid_sku(sku) or type(quantity) is not int or not 0 <= quantity <= 999:
        return WriteResult(ok=False, detail="Use a positive decimal SKU and a quantity from 0 to 999.")
    try:
        with cart_lock(get_settings().profile_dir) as base:
            if base is None:
                return WriteResult(ok=False, detail="Cart is busy. Retry when the other quantity change finishes.")
            return _set_locked_quantity(sku, quantity, base.with_suffix(f".cart.{sku}.pending"))
    except OSError:
        return WriteResult(ok=False, detail="Could not access local cart retry state. Check the cart before retrying.")


def _pending_wait(pending: Path, read_started: float) -> int | None:
    try:
        started = pending.lstat().st_mtime
    except FileNotFoundError:
        return None
    if started > read_started:
        # A clock rollback must not turn a short guard into an indefinite one.
        started = read_started
        os.utime(pending, (started, started), follow_symlinks=False)
    deadline = started + _PENDING_ADD_SECONDS
    if read_started >= deadline:
        pending.unlink()
        return None
    return max(0, math.ceil(deadline - time.time()))


def _set_locked_quantity(sku: str, quantity: int, pending: Path) -> WriteResult:
    read_started = time.time()
    try:
        line = _read_line(sku)
    except _READ_ERRORS as error:
        code = f"[{error.code}] " if isinstance(error, OzonError) else ""
        return WriteResult(ok=False, detail=f"{code}Could not read the complete cart. No change was sent.")
    if line is not None:
        pending.unlink(missing_ok=True)
    elif (wait := _pending_wait(pending, read_started)) is not None:
        unit = "second" if wait == 1 else "seconds"
        retry = f"Retry in {wait} {unit}." if wait else "Retry now."
        return WriteResult(
            ok=False,
            detail=f"{_observed(sku, line)} The previous add's outcome is unknown. {retry}",
        )
    if (line.current if line else 0) == quantity:
        return WriteResult()
    command = line.command(quantity) if line else None
    if line is None:
        pending.touch(mode=0o600, exist_ok=False)
    elif command is None:
        return WriteResult(ok=False, detail=f"{_observed(sku, line)} No safe control for quantity {quantity}.")
    try:
        if line is None:
            reply = get_session().action("v2/addToCart", [{"id": int(sku), "quantity": quantity}])
        else:
            reply = get_session().post_page("/cart", command)
        status = reply.get("_httpStatus")
    except _TRANSPORT_ERRORS:
        status = 0
    return _verify_quantity(sku, quantity, status=status, pending=pending if line is None else None)


def _verify_quantity(sku: str, quantity: int, *, status: object, pending: Path | None) -> WriteResult:
    try:
        found = _read_line(sku)
    except _READ_ERRORS:
        return WriteResult(ok=False, detail=f"Outcome unknown for SKU {sku}. Check the cart before retrying.")
    matched = (found.current if found else 0) == quantity
    completed = type(status) is int and 200 <= status < 300 and status != 202
    refused = type(status) is int and 400 <= status < 500 and status != 408
    if pending is not None and (found is not None or completed or refused):
        try:
            pending.unlink()
        except OSError:
            return WriteResult(ok=matched, detail=f"{_observed(sku, found)} Could not clear the local pending add.")
    if matched:
        return WriteResult()
    detail = f"{_observed(sku, found)} Requested {quantity}."
    if completed and pending is not None and found is None:
        detail += (
            " The product may be out of stock or not orderable."
            " For apparel, use the variant SKU from product_details()."
        )
    elif not (completed or refused):
        detail += " The final outcome is unknown. Check the cart before retrying."
    return WriteResult(ok=False, detail=detail)


def _send_selection(mode: str, skus: list[str] | None = None) -> None:
    params: dict[str, Any] = {"mode": mode}
    if skus is not None:
        params["items"] = [str(sku) for sku in skus]
    body = {"name": "selectItems", "params": dumps(params)}
    get_session().post_page("/cart", body)


def select_cart_items(skus: list[str] | None = None, mode: str = "only") -> Cart:
    """Choose which cart items form the order.

    ``only`` is the useful default: "order exactly these" is what a person
    actually asks for, and it should not require unticking everything else by
    hand. The other modes map straight onto Ozon's own commands.
    """
    _require_cart()
    if mode not in SELECTION_MODES:
        msg = f"unknown mode {mode!r}; use one of {', '.join(SELECTION_MODES)}"
        raise OzonError(msg)
    wanted = [str(sku) for sku in skus or []]
    if mode in {"only", "add", "remove"} and not wanted:
        msg = f"mode {mode!r} needs at least one sku"
        raise OzonError(msg)

    if mode == "all":
        _send_selection(_SELECT_ALL)
    elif mode == "add":
        _send_selection(_SELECT, wanted)
    elif mode == "remove":
        _send_selection(_UNSELECT, wanted)
    else:
        checked = [item.id for item in get_cart().items if item.checked and item.id]
        if mode == "none":
            if checked:
                _send_selection(_UNSELECT, checked)
        else:  # only
            _send_selection(_SELECT, wanted)
            extra = [sku for sku in checked if sku not in wanted]
            if extra:
                _send_selection(_UNSELECT, extra)
    return get_cart()

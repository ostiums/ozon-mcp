"""The cart, and the ticks that decide what an order contains."""

from typing import Annotated

from pydantic import Field

from ozon_mcp.dependencies import run_blocking
from ozon_mcp.mcp_server import mcp
from ozon_mcp.models.cart import Cart
from ozon_mcp.models.common import WriteResult
from ozon_mcp.services import cart
from ozon_mcp.utils.annotations import CartSelectMode, Sku


@mcp.tool()
async def get_cart() -> Cart:
    """The whole cart (paginated through): items with title, price, quantity and
    `checked` — the tick is what decides the order's contents — plus Ozon's own
    group headings ("Доступны для заказа", «Бронирование товаров»).
    """
    return await run_blocking(cart.get_cart)


@mcp.tool()
async def set_cart_quantity(
    sku: Sku,
    quantity: Annotated[int, Field(ge=0, le=999, description="Desired quantity in the cart; 0 removes the item.")],
) -> WriteResult:
    """[GATED by cart_enabled] Set the exact cart quantity. Zero removes the item.
    Use the variant SKU from product_details(). If the quantity already
    matches, the tool skips the write.
    The tool reads the cart again after each write. `ok=true` confirms a match
    at the time of the check. If `ok=false`, `detail` explains the refusal,
    reports the observed quantity or says the outcome is unknown.
    Check get_cart() before retrying an uncertain write.
    An uncertain add blocks retries for the missing SKU in this profile for
    up to 120 seconds, even for zero. Follow the retry time in `detail`.
    If a completed add leaves the SKU absent, check availability and the
    variant SKU. You can retry immediately.
    Use select_cart_items() to choose items for checkout.
    """
    return await run_blocking(lambda: cart.set_cart_quantity(sku, quantity))


@mcp.tool()
async def select_cart_items(
    skus: Annotated[
        list[str] | None,
        Field(description='Cart item ids (the `id` field of get_cart().items). Required for "only", "add", "remove".'),
    ] = None,
    mode: CartSelectMode = "only",
) -> Cart:
    """[GATED by cart_enabled] Choose which cart items make up the order.
    This is the step that composes a checkout: get_checkout() reports nothing
    orderable until something is ticked, and it orders exactly what is ticked —
    so "buy these two" is mode="only" with those two skus, whatever else the
    cart holds. Returns the cart as it is afterwards, so the ticks can be
    checked before ordering.
    """
    return await run_blocking(lambda: cart.select_cart_items(skus, mode))

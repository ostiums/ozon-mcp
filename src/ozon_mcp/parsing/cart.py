"""Parse cart widgets into DTOs."""

import re
from dataclasses import dataclass
from typing import Any, TypeGuard

from ozon_mcp.models.cart import Cart, CartItem
from ozon_mcp.parsing.common import find_all, prices, widgets_all
from ozon_mcp.utils.serde import dumps, loads


def valid_sku(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,18}", value) is not None


def _command_params(control: dict[str, Any], name: str, action_id: str) -> dict[str, Any] | None:
    try:
        action = control["common"]["action"]
        if action["link"] != "/cart" or action.get("id", action_id) != action_id:
            return None
        body = loads(action["params"]["postBody"])
        if body["name"] != name or set(body) != {"name", "params"}:
            return None
        params = loads(body["params"])
    except (KeyError, TypeError, ValueError):
        return None
    return params if isinstance(params, dict) else None


@dataclass(frozen=True)
class CartLine:
    """Private controls for one SKU. They never enter the cart DTO."""

    sku: str
    current: int | None
    controls: dict[str, Any]

    def command(self, quantity: int) -> dict[str, str] | None:
        """Accept only the single-line command advertised for this exact SKU."""
        name = "changeItemQuantity" if quantity else "deleteItems"
        action_id = "changeQuantity" if quantity else "removeCartSplit"
        control = self.controls.get("quantity" if quantity else "deleteButton", {})
        params = _command_params(control, name, action_id)
        if params is None:
            return None
        if quantity:
            if type(params.get("item")) is not int or params != {"item": int(self.sku), "quantity": "{qty}"}:
                return None
            limits = [control.get(key) for key in ("minimum", "maximum", "multiplicity")]
            if self.current is None or any(type(n) is not int or n <= 0 for n in limits):
                return None
            minimum, maximum, multiple = limits
            if not minimum <= quantity <= maximum or quantity % multiple:
                return None
            params["quantity"] = str(quantity)
        elif (
            params.get("items") != [self.sku]
            or params.keys() - {"items", "previousItem"}
            or ("previousItem" in params and not valid_sku(params["previousItem"]))
        ):
            return None
        return {"name": name, "params": dumps(params)}


def parse_cart(data: dict[str, Any], *, lines: dict[str, CartLine] | None = None) -> Cart:
    """Cart items aggregated across all cartSplit widgets (available /
    unavailable / by-seller).
    """
    items: list[CartItem] = []
    groups: list[str] = []
    for split in widgets_all(data, "cartSplit", strict=lines is not None):
        state = split if isinstance(split, dict) else {}
        entries = state.get("cartItems")
        if lines is not None and not isinstance(entries, list):
            raise ValueError("Invalid cart split")
        header = state.get("header") or {}
        group = next((t for t in find_all(header, "text") if isinstance(t, str) and t.strip()), None)
        if group and group not in groups:
            groups.append(group)
        for entry in entries or []:
            product = entry.get("product") or {}
            controls = entry.get("controls") or {}
            quantity = controls.get("quantity") or {}
            if lines is not None:
                sku = product.get("id")
                current = quantity.get("current")
                if not valid_sku(sku) or sku in lines:
                    raise ValueError("Invalid or duplicate cart SKU")
                if current is not None and (type(current) is not int or current <= 0):
                    raise ValueError("Invalid cart quantity")
                lines[sku] = CartLine(sku, current, controls)
            texts = [t for t in find_all(product.get("titleColumn") or {}, "text") if isinstance(t, str)]
            title = max((t for t in texts if len(t) > 6), key=len, default=None)
            found = prices(product.get("priceColumn") or {})
            items.append(
                CartItem(
                    id=product.get("id"),
                    title=title,
                    price=found[0] if found else None,
                    quantity=quantity.get("current"),
                    max_quantity=quantity.get("maximum"),
                    checked=(entry.get("checkbox") or {}).get("isChecked"),
                    is_favorite=(controls.get("favoriteToggle") or {}).get("isFavorite"),
                    group=group,
                )
            )
    return Cart(items=items, item_count=len(items), groups=groups)

"""Public product delivery declarations and the storefront's displayed pickup point."""

import re
from collections.abc import Iterator
from typing import Any

from ozon_mcp.models.catalog import DeliveryEstimate
from ozon_mcp.parsing.visible_cards import DELIVERY_DATE, _has_class, _Node, _one, _parse, _text, _walk

_PAGE_LAYOUT = {"blockVertical", "wallpaper", "container", "row", "column"}
_PDP_WIDGETS = _PAGE_LAYOUT | {
    "webProductMini",
    "webPdpGrid",
    "webProductMainWidget",
    "webSale",
    "webStickyColumn",
    "webStickyProducts",
    None,
}
_ADDRESS_WIDGETS = _PAGE_LAYOUT | {"header", None}
_DATE_TOKEN = re.compile(rf"\b(?:{DELIVERY_DATE.pattern})\b", re.IGNORECASE)
_DELIVERY_LABEL = re.compile(r"\b(?:Доставим|Доставка)\b", re.IGNORECASE)


def _ancestors(node: _Node) -> Iterator[_Node]:
    while node.parent:
        node = node.parent
        yield node


def _in_layout(node: _Node, widgets: set[str | None]) -> bool:
    """A standalone product widget or one inside the product's own layout."""
    return all(
        not _has_class(parent, "tile-root")
        and parent.tag not in {"aside", "article"}
        and (parent.tag != "header" or "header" in widgets)
        and parent.attrs.get("data-widget") in widgets
        for parent in _ancestors(node)
    )


def _delivery_lines(widget: _Node) -> list[str]:
    blocks = [child for child in widget.children if isinstance(child, _Node) and child.tag in {"div", "p", "li", "ul"}]
    if len(widget.children) > 1 and all(isinstance(n, _Node) and _DATE_TOKEN.search(_text(n)) for n in widget.children):
        blocks = [n for n in widget.children if isinstance(n, _Node)]
    if blocks and len(blocks) == len(widget.children):
        return [line for block in blocks for line in _delivery_lines(block)]
    text = _text(widget)
    if _DATE_TOKEN.search(text) or _DELIVERY_LABEL.search(text):
        return [text]
    return []


def _button_dates(widget: _Node) -> list[str]:
    return [
        text
        for button in _walk(widget)
        if button.tag == "button"
        for span in _walk(button)
        if span.tag == "span"
        and _has_class(span, "tsCompact400Small")
        and (text := _text(span))
        and DELIVERY_DATE.fullmatch(re.sub(r"^Доставим\s+", "", text, flags=re.IGNORECASE))
    ]


def _pickup_locations(widget: _Node) -> list[str]:
    locations: list[str] = []
    for content in _walk(widget):
        if "data-content" not in content.attrs:
            continue
        nodes = _walk(content)
        if any(_has_class(n, "tsBodyControl400Small") and _text(n) == "Пункт Ozon •" for n in nodes):
            locations.extend(
                _text(n) for n in nodes if n.tag == "span" and _has_class(n, "tsBody400Small") and _text(n)
            )
    return locations


def delivery_from_document(document: dict[str, Any], sku: str) -> DeliveryEstimate:
    """Each field requires one distinct declaration for the validated product."""
    root = _parse(document.get("deliveryHtml", document.get("html")) or "")
    dates: list[str] = []
    locations: list[str] = []
    for widget in _walk(root):
        name = widget.attrs.get("data-widget")
        if name == "addressBookBarWeb" and _in_layout(widget, _ADDRESS_WIDGETS):
            locations.extend(_pickup_locations(widget))
        elif name == "webAddToCart" and _in_layout(widget, _PDP_WIDGETS):
            dates.extend(_button_dates(widget))
        elif name == "webDelivery" and _in_layout(widget, _PDP_WIDGETS):
            dates.extend(_delivery_lines(widget))
    date = _one(dates)
    if date:
        # A relative day followed by its calendar date is a single estimate.
        value = re.sub(r"\b(?:сегодня|завтра|послезавтра),\s*(?=\d)", "", date, flags=re.IGNORECASE)
        if len(_DATE_TOKEN.findall(value)) != 1:
            date = None
    return DeliveryEstimate(sku=sku, delivery=date, address=_one(locations))

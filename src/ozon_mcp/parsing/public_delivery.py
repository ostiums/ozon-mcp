"""Public product delivery declarations and the storefront's displayed destination."""

import re
from collections.abc import Iterator, Sequence
from typing import Any

from ozon_mcp.models.catalog import DeliveryEstimate
from ozon_mcp.parsing.public_storefront import ADDRESS_PROMPT_PATTERN, COURIER_ADDRESS_PATTERN
from ozon_mcp.parsing.visible_cards import (
    CALENDAR_DATE,
    DAY_OF_MONTH,
    DELIVERY_DATE,
    RELATIVE_DAY,
    _has_class,
    _Node,
    _one,
    _parse,
    _walk,
)

_PAGE_LAYOUT = {"blockVertical", "wallpaper", "container", "row", "column"}
PDP_LAYOUT_WIDGETS = _PAGE_LAYOUT | {
    "webProductMini",
    "webPdpGrid",
    "webProductMainWidget",
    "webSale",
    "webStickyColumn",
    "webStickyProducts",
    None,
}
_ADDRESS_WIDGETS = _PAGE_LAYOUT | {"header", None}
_COURIER_ADDRESS = re.compile(COURIER_ADDRESS_PATTERN, re.IGNORECASE)
_ADDRESS_PROMPT = re.compile(ADDRESS_PROMPT_PATTERN, re.IGNORECASE)
_DELIVERY_LABEL = re.compile(r"^(?:Доставим|Доставка)\b\s*[:–—-]?\s*", re.IGNORECASE)
_ARRIVAL = re.compile(
    rf"{DELIVERY_DATE.pattern}"
    rf"|(?:{RELATIVE_DAY}),\s*{CALENDAR_DATE}"
    rf"|с\s+{CALENDAR_DATE}\s+по\s+{CALENDAR_DATE}"
    rf"|до\s+{CALENDAR_DATE}"
    rf"|{DAY_OF_MONTH}\s*[-–—]\s*{CALENDAR_DATE}"
    rf"|{CALENDAR_DATE}\s+или\s+позже"
    r"|через\s+(?:\d+\s+)?(?:день|дня|дней|час|часа|часов|неделю|недели|недель)",
    re.IGNORECASE,
)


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


def _arrival_value(text: str) -> str | None:
    value = _DELIVERY_LABEL.sub("", text)
    return value.casefold() if _ARRIVAL.fullmatch(value) else None


def _delivery_lines(node: _Node) -> Sequence[str | None]:
    parts: list[str] = []
    has_direct_text = False
    for child in node.children:
        if isinstance(child, str):
            parts.append(child.strip())
            has_direct_text = True
        elif "data-widget" not in child.attrs:
            for line in _delivery_lines(child):
                if line is None:
                    return [None]
                parts.append(line)
    text = " ".join(parts)
    if len(parts) <= 1:
        return parts
    if has_direct_text or _arrival_value(text):
        return [text]
    if all(_arrival_value(line) or _DELIVERY_LABEL.match(line) for line in parts):
        return parts
    # Beside unrelated copy, a bare date could belong to that copy (e.g. an order cutoff).
    if any(_arrival_value(line) and not _DELIVERY_LABEL.match(line) for line in parts):
        return [None]
    return [line for line in parts if _DELIVERY_LABEL.match(line)]


def _widget_nodes(node: _Node) -> Iterator[_Node]:
    yield node
    for child in node.children:
        if isinstance(child, _Node) and "data-widget" not in child.attrs:
            yield from _widget_nodes(child)


def _subline_text(node: _Node) -> str:
    parts = (
        child.strip() if isinstance(child, str) else _subline_text(child)
        for child in node.children
        if isinstance(child, str) or "data-widget" not in child.attrs
    )
    return " ".join(part for part in parts if part)


def _button_dates(widget: _Node) -> list[str]:
    return [
        _subline_text(row)
        for row in _widget_nodes(widget)
        if row.tag == "div"
        and row.parent is not None
        and row.parent.tag == "button"
        and any(isinstance(c, _Node) and c.tag == "span" and _has_class(c, "tsCompact400Small") for c in row.children)
    ]


def _unique_arrival(lines: list[str | None]) -> str | None:
    declarations: dict[str, str] = {}
    for line in lines:
        if line is None:
            return None
        if value := _arrival_value(line):
            declarations.setdefault(value, line)
        elif _DELIVERY_LABEL.match(line):
            return None
    return next(iter(declarations.values())) if len(declarations) == 1 else None


def _destination_locations(widget: _Node) -> list[str]:
    locations: list[str] = []
    for content in _widget_nodes(widget):
        if "data-content" not in content.attrs:
            continue
        nodes = [
            node
            for node in _widget_nodes(content)
            if next((parent for parent in _ancestors(node) if "data-content" in parent.attrs), None) is content
        ]
        captions = [_subline_text(node) for node in nodes if _has_class(node, "tsBodyControl400Small")]
        if captions and any(caption != "Пункт Ozon •" for caption in captions):
            continue
        courier_value = None
        if not captions and content.tag == "div" and not any(node.tag == "button" for node in nodes):
            courier_value = _subline_text(content)
        for node in nodes:
            if node.tag != "span" or not _has_class(node, "tsBody400Small"):
                continue
            address = _subline_text(node)
            if not address or _ADDRESS_PROMPT.match(address):
                continue
            parents = list(_ancestors(node))[:3]
            courier_path = [parent.tag for parent in parents] == ["div", "div", "div"] and parents[2] is content
            if captions or (courier_path and courier_value == address and _COURIER_ADDRESS.fullmatch(address)):
                locations.append(address)
    return locations


def delivery_from_document(document: dict[str, Any], sku: str) -> DeliveryEstimate:
    """Each field requires one distinct declaration for the validated product."""
    root = _parse(document.get("deliveryHtml", document.get("html")) or "")
    dates: list[str | None] = []
    locations: list[str] = []
    for widget in _walk(root):
        name = widget.attrs.get("data-widget")
        if name == "addressBookBarWeb" and _in_layout(widget, _ADDRESS_WIDGETS):
            locations.extend(_destination_locations(widget))
        elif name == "webAddToCart" and _in_layout(widget, PDP_LAYOUT_WIDGETS):
            dates.extend(_button_dates(widget))
        elif name == "webDelivery" and _in_layout(widget, PDP_LAYOUT_WIDGETS):
            dates.extend(_delivery_lines(widget))
    return DeliveryEstimate(sku=sku, delivery=_unique_arrival(dates), address=_one(locations))

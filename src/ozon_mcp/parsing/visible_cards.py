"""Search tiles from the inspected public grid, and nothing outside it.

The grid is ``div[data-widget=infiniteVirtualPaginator]`` containing
``div[data-widget=tileGridDesktop]`` (also the older class form). Each tile is ``div.tile-root[data-index]``. The title
is ``span.tsBody500Medium`` inside ``a[target=_blank][href^=/product/]``. The
amount is ``span.tsHeadline500Medium`` in that same tile. Hashed classes are
ignored. The amount is the displayed price, not a bank price: the inspected
tile had no «С банками» label.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Final, override

from ozon_mcp.parsing.public_storefront import PublicProduct, product_link
from ozon_mcp.utils.money import to_kopecks

EMPTY_RESULT_PHRASES: Final = (
    "ничего не нашлось",
    "по вашему запросу товаров не найдено",
    "товары не найдены",
)
_SKIP_TAGS: Final = frozenset({"script", "style", "noscript", "template", "iframe"})
_VOID_TAGS: Final = frozenset({"area", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "wbr"})
_TITLE_CLASS: Final = "tsBody500Medium"
_PRICE_CLASS: Final = "tsHeadline500Medium"
RELATIVE_DAY: Final = r"сегодня|завтра|послезавтра"
DAY_OF_MONTH: Final = r"(?:[1-9]|[12][0-9]|3[01])"
CALENDAR_DATE: Final = (
    rf"{DAY_OF_MONTH}\s+(?:января|февраля|марта|апреля|мая|июня|июля|"
    r"августа|сентября|октября|ноября|декабря)"
)
DELIVERY_DATE: Final = re.compile(
    rf"{RELATIVE_DAY}|за\s+(?:час|\d+\s+минут[уы]?)|(?:с\s+)?{CALENDAR_DATE}", re.IGNORECASE
)
# Both observed layouts; each grid is a strict descendant of the paginator.
PUBLIC_PAGINATOR: Final = 'div[data-widget="infiniteVirtualPaginator"]'
PUBLIC_GRID: Final = 'div:is(.tileGridDesktop, [data-widget="tileGridDesktop"])'
PUBLIC_GRID_SELECTOR: Final = PUBLIC_PAGINATOR + " " + PUBLIC_GRID
PUBLIC_TILE_ROOT_SELECTOR: Final = PUBLIC_GRID_SELECTOR + " div.tile-root[data-index]"
PUBLIC_ANCHOR_SELECTOR: Final = PUBLIC_TILE_ROOT_SELECTOR + ' a[target="_blank"][href^="/product/"]'
PUBLIC_TILE_SELECTOR: Final = PUBLIC_ANCHOR_SELECTOR + " span.tsBody500Medium"
PUBLIC_TILE_STAGES: Final = (
    ("paginator", PUBLIC_PAGINATOR),
    ("tile_grids", PUBLIC_GRID_SELECTOR),
    ("tile_roots", PUBLIC_TILE_ROOT_SELECTOR),
    ("product_anchors", PUBLIC_ANCHOR_SELECTOR),
    ("title_spans", PUBLIC_TILE_SELECTOR),
)


@dataclass(eq=False)
class _Node:
    tag: str
    attrs: dict[str, str]
    parent: _Node | None
    children: list[_Node | str] = field(default_factory=list)


def visible_products(markup: str) -> tuple[list[PublicProduct], bool]:
    """Tiles inside the known grid. Empty is returned only for a stated empty page."""
    if not markup.strip():
        return [], False
    root = _parse(markup)
    tiles = _tiles(root)
    if not tiles:
        return [], _states_empty(_text(root))
    products = []
    badges_by_sku: dict[str, set[str]] = {}
    for tile in tiles:
        product = _tile_product(tile)
        if product is None:
            continue
        products.append(product)
        badges_by_sku.setdefault(product.sku, set()).update(_delivery_badges(tile))
    for product in products:
        badges = badges_by_sku[product.sku]
        product.delivery = next(iter(badges)) if len(badges) == 1 else None
    return products, False


def _tiles(root: _Node) -> list[_Node]:
    tiles: list[_Node] = []
    for paginator in _walk(root):
        if paginator.tag != "div" or paginator.attrs.get("data-widget") != "infiniteVirtualPaginator":
            continue
        for grid in _walk(paginator)[1:]:
            if grid.tag != "div" or not (
                _has_class(grid, "tileGridDesktop") or grid.attrs.get("data-widget") == "tileGridDesktop"
            ):
                continue
            tiles.extend(node for node in _walk(grid)[1:] if _is_tile(node) and all(node is not old for old in tiles))
    return tiles


def _is_tile(node: _Node) -> bool:
    return node.tag == "div" and "data-index" in node.attrs and _has_class(node, "tile-root")


def _tile_product(tile: _Node) -> PublicProduct | None:
    links = _product_links(tile)
    skus = {sku for _url, sku in links}
    urls = {url for url, _sku in links}
    if len(skus) != 1 or len(urls) != 1:
        return None
    url = next(iter(urls))
    sku = next(iter(skus))
    title, price = _title(tile, sku), _displayed_price(tile)

    if title is None or price is None or to_kopecks(price) is None:
        return None
    return PublicProduct(sku=sku, url=url, title=title, displayed_price=price)


def _product_links(tile: _Node) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for node in _walk(tile):
        if node.tag != "a" or node.attrs.get("target") != "_blank":
            continue
        href = node.attrs.get("href", "")
        identified = product_link(href) if href.startswith("/product/") else None
        if identified is not None:
            found.append(identified)
    return found


def _title(tile: _Node, sku: str) -> str | None:
    texts: list[str] = []
    for node in _walk(tile):
        if node.tag != "a" or node.attrs.get("target") != "_blank":
            continue
        href = node.attrs.get("href", "")
        identified = product_link(href) if href.startswith("/product/") else None
        if identified is None or identified[1] != sku:
            continue
        for span in _walk(node):
            if span.tag == "span" and _has_class(span, _TITLE_CLASS):
                text = _text(span)
                if text:
                    texts.append(text)
    return _one(texts)


def _displayed_price(tile: _Node) -> str | None:
    texts = [_text(node) for node in _walk(tile) if node.tag == "span" and _has_class(node, _PRICE_CLASS)]
    return _one([text for text in texts if text])


def _delivery_badges(tile: _Node) -> set[str]:
    return {
        label
        for node in _walk(tile)
        if node.tag == "div"
        and _has_class(node, "tsBodyControl500Medium")
        and node.parent is not None
        and node.parent.tag == "div"
        and node.parent.parent is not None
        and node.parent.parent.tag == "button"
        and DELIVERY_DATE.fullmatch(label := _text(node))
    }


def _one(values: list[str]) -> str | None:
    distinct = set(values)
    if len(distinct) == 1:
        return next(iter(distinct))
    return None


def _has_class(node: _Node, name: str) -> bool:
    return name in node.attrs.get("class", "").split()


def _states_empty(text: str) -> bool:
    folded = " ".join(text.casefold().split())
    return any(phrase in folded for phrase in EMPTY_RESULT_PHRASES)


def _text(node: _Node) -> str:
    parts = [child if isinstance(child, str) else _text(child) for child in node.children]
    return " ".join(part.strip() for part in parts if part.strip())


def _walk(node: _Node) -> list[_Node]:
    nodes = [node]
    for child in node.children:
        if isinstance(child, _Node):
            nodes.extend(_walk(child))
    return nodes


def _parse(markup: str) -> _Node:
    parser = _Tree()
    parser.feed(markup)
    parser.close()
    return parser.root


class _Tree(HTMLParser):
    """Element tree that ignores scripts and hidden subtrees."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node("document", {}, None)
        self._stack: list[_Node] = [self.root]
        self._skip: list[str] = []

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._start(tag, attrs, void=tag in _VOID_TAGS)

    @override
    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._start(tag, attrs, void=True)

    def _start(self, tag: str, attrs: list[tuple[str, str | None]], *, void: bool) -> None:
        if self._skip:
            if not void:
                self._skip.append(tag)
            return
        attr = {key: value or "" for key, value in attrs}
        if (
            tag in _SKIP_TAGS
            or "hidden" in attr
            or attr.get("aria-hidden") == "true"
            or re.search(
                r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\s*(?:;|$)",
                attr.get("style", ""),
                re.IGNORECASE,
            )
        ):
            if not void:
                self._skip.append(tag)
            return
        node = _Node(tag, attr, self._stack[-1])
        self._stack[-1].children.append(node)
        if not void:
            self._stack.append(node)

    @override
    def handle_endtag(self, tag: str) -> None:
        if self._skip:
            if self._skip[-1] == tag:
                self._skip.pop()
            return
        while len(self._stack) > 1 and self._stack[-1].tag != tag:
            self._stack.pop()
        if len(self._stack) > 1 and self._stack[-1].tag == tag:
            self._stack.pop()

    @override
    def handle_data(self, data: str) -> None:
        if self._skip or not data.strip():
            return
        self._stack[-1].children.append(data)

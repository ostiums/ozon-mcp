"""Explicit public-storefront reads. Composer stays the default elsewhere."""

import re
from urllib.parse import quote

from ozon_mcp.constants import REVIEW_SORTS, SEARCH_SORTS
from ozon_mcp.dependencies import get_session
from ozon_mcp.errors import OzonError
from ozon_mcp.models.catalog import DeliveryEstimate, OwnedSearchProbe, ProductCard, Reviews, Tile
from ozon_mcp.parsing.public_delivery import delivery_from_document
from ozon_mcp.parsing.public_reviews import PublicReviewCollection, review_urls_match, reviews_from_document
from ozon_mcp.parsing.public_storefront import (
    PublicProduct,
    format_public_diagnostics,
    product_link,
    products_from_document,
)
from ozon_mcp.settings import get_settings
from ozon_mcp.utils.money import to_kopecks

_PRODUCT_IDENTITY_ERROR = "Public product page did not declare the requested SKU."


def public_storefront_enabled() -> bool:
    """True only when the operator selected the public page reader."""
    return get_settings().storefront == "public"


def require_composer(action: str) -> None:
    """Refuse a composer catalog read while the public reader is selected."""
    if not public_storefront_enabled():
        return
    message = (
        f"{action} is not on the public storefront. This mode does not call the composer API "
        "and does not fall back to it."
    )
    raise OzonError(message)


def search_public(
    query: str | None,
    category: str | None,
    sort: str,
    page: int,
    filters: dict[str, str] | None,
    limit: int,
) -> list[Tile]:
    """One public search page. Pagination through the composer API is not used."""
    if filters:
        message = "Public storefront search does not apply composer facets."
        raise OzonError(message)
    if not query and not category:
        message = "search needs a query, a category, or both"
        raise OzonError(message)
    path = _search_path(query, category, sort, page)
    products = _declared_products(path)
    tiles = [_tile(product) for product in products]
    if sort in {"cheap", "expensive"}:
        tiles.sort(key=lambda tile: _sort_key(tile, descending=sort == "expensive"))
    return tiles[:limit]


def product_public(sku: str) -> ProductCard:
    """The product page's own declared card. A different SKU is not returned."""
    product, estimate = _product_and_delivery(sku)
    if estimate is None:
        estimate = DeliveryEstimate(sku=sku)
    return ProductCard(
        title=product.title,
        sku=product.sku,
        delivery=estimate.delivery,
        address=estimate.address,
        url=product.url,
        pack_weight=product.pack_weight,
        nutrition=product.nutrition,
        protein_per_100g=product.protein_per_100g,
        seller=product.seller,
        price=product.price,
        price_regular=product.price_regular,
        price_old=product.price_old,
        displayed_price=product.displayed_price,
        available=product.available,
        variants=product.variants,
        characteristics=product.characteristics,
        description=product.description,
    )


def _declared_products(path: str) -> list[PublicProduct]:
    document = get_session().read_public_page(path)
    if not isinstance(document, dict):
        document = {}
    products = products_from_document(document)
    if products is None:
        message = (
            "Public storefront page has no declared product list. Nothing was read. "
            "This is not an empty search result. No schema.org product and no visible "
            "link to /product/<sku>/ were found. " + format_public_diagnostics(document.get("diagnostics"))
        )
        raise OzonError(message)
    return products


_COUNT_FIELDS: tuple[str, ...] = (
    "paginator",
    "tile_grids",
    "tile_roots_attached",
    "product_anchors_attached",
    "title_spans_attached",
    "title_spans_visible",
    "first_title_visible",
)
_VISIBILITY: frozenset[str] = frozenset({"visible", "hidden", "prerender", "unread"})


def _count_token(value: object) -> str:
    if value is None:
        return "not_taken"
    if isinstance(value, bool):
        return "True" if value else "False"
    if isinstance(value, int) and value >= 0:
        return str(value)
    return "error"


def owned_search_probe() -> OwnedSearchProbe:
    """The current owned page only. No navigation and no other tab's body."""
    raw = get_session().probe_owned_search()
    payload: dict[str, object] = {
        "storefront": raw.get("storefront"),
        "public_read_timeout": raw.get("public_read_timeout"),
        "browser_timeout": raw.get("browser_timeout"),
        "navigated": False,
        "owned_page": raw.get("owned_page"),
        "dom_counts": raw.get("dom_counts"),
        "url_class": raw.get("url_class"),
        "query_keys": raw.get("query_keys"),
        "query_keys_dropped": raw.get("query_keys_dropped"),
        "context_pages": raw.get("context_pages"),
        "owned_index": raw.get("owned_index"),
        "other_search_pages": raw.get("other_search_pages"),
        "elapsed_ms": raw.get("elapsed_ms"),
        "document_visibility": raw.get("document_visibility")
        if raw.get("document_visibility") in _VISIBILITY
        else "unread",
        "document_focused": _count_token(raw.get("document_focused")),
    }
    for field in _COUNT_FIELDS:
        payload[field] = _count_token(raw.get(field))
    return OwnedSearchProbe.model_validate(payload)


def _search_path(query: str | None, category: str | None, sort: str, page: int) -> str:
    # Price ordering applies only to tiles read from one relevance-ordered page.
    # Raw price aliases are suppressed too; no speculative relevance flags.
    value = SEARCH_SORTS.get(sort, sort)
    if value in {"price", "price_desc"}:
        value = ""
    base = f"/category/{category.strip('/')}/" if category else "/search/"
    path = f"{base}?page={page}"
    if query:
        path += f"&text={quote(query, safe='')}"
    if value:
        path += f"&sorting={value}"
    return path


def _tile(product: PublicProduct) -> Tile:
    return Tile(
        sku=product.sku,
        title=product.title,
        price=product.price,
        price_regular=product.price_regular,
        price_old=product.price_old,
        displayed_price=product.displayed_price,
        url=product.url,
        delivery=product.delivery,
    )


def _sort_key(tile: Tile, *, descending: bool) -> tuple[bool, int]:
    price = to_kopecks(tile.displayed_price or tile.price)
    return price is None, -(price or 0) if descending else price or 0


def delivery_public(sku: str) -> DeliveryEstimate:
    """Read only an explicit public delivery declaration for the requested SKU."""
    _, estimate = _product_and_delivery(sku)
    if estimate is None:
        raise OzonError(_PRODUCT_IDENTITY_ERROR)
    return estimate


def _product_and_delivery(sku: str) -> tuple[PublicProduct, DeliveryEstimate | None]:
    """A matching card may share a page. Delivery requires a single declared product."""
    document = get_session().read_public_page(f"/product/{sku}/")
    if not isinstance(document, dict):
        document = {}
    url = document.get("url")
    products = products_from_document(document) or []
    matches = [product for product in products if product.sku == sku]
    if url:
        identity = product_link(url)
        if identity is None or identity[1] != sku:
            raise OzonError(_PRODUCT_IDENTITY_ERROR)
    if len(matches) != 1:
        raise OzonError(_PRODUCT_IDENTITY_ERROR)
    estimate = delivery_from_document(document, sku) if len(products) == 1 else None
    return matches[0], estimate


def reviews_public(sku: str, limit: int, sort: str) -> Reviews:
    """Walk public review pages using declared widgets or schema.org reviews."""
    if limit < 1 or re.fullmatch(r"[0-9]{6,}", sku) is None:
        raise OzonError("Public reviews need a numeric SKU and a positive limit.")
    if sort not in REVIEW_SORTS:
        raise OzonError("Public reviews sort must be useful, best, or worst.")
    path = f"/product/{sku}/reviews/?sort={REVIEW_SORTS[sort]}"
    answer = Reviews()
    collected = PublicReviewCollection()
    visited: set[str] = set()
    session = get_session()
    for _ in range(40):
        visited.add(path)
        document = session.read_public_page(path)
        if not review_urls_match(str(document.get("url") or ""), "https://www.ozon.ru" + path):
            raise OzonError("Public reviews page changed the requested product, page, or sort.")
        page = reviews_from_document(document, sku)
        if page is None:
            raise OzonError(
                "Public reviews page has no readable widget state or schema.org reviews for this product. "
                "This is not an empty result. No composer fallback was attempted."
            )
        answer.count = answer.count if answer.count is not None else page.answer.count
        answer.score = answer.score if answer.score is not None else page.answer.score
        if not answer.distribution:
            answer.distribution = page.answer.distribution
        fresh = 0
        for identifier, review in zip(page.review_ids, page.answer.reviews, strict=True):
            if collected.add(review, identifier):
                fresh += 1
        if len(collected.reviews) >= limit or not fresh or not page.next_path or page.next_path in visited:
            break
        path = page.next_path
    answer.reviews = collected.reviews[:limit]
    answer.fetched = len(answer.reviews)
    answer.photos = list(dict.fromkeys(photo for review in answer.reviews for photo in review.photos))
    return answer

from pathlib import Path
from unittest.mock import Mock

import pytest
from playwright.sync_api import sync_playwright

from ozon_mcp.parsing.public_storefront import PUBLIC_PAGE_READER
from ozon_mcp.services import public_catalog

FIXTURE = Path("tests/fixtures/public-product-delivery.html")


@pytest.mark.parametrize("cutoff", [False, True])
def test_fixed_snapshot_keeps_only_visible_delivery_fields(monkeypatch: pytest.MonkeyPatch, *, cutoff: bool) -> None:
    markup = FIXTURE.read_text(encoding="utf-8").replace("data-addressbookbar", 'data-account="fixture-private-header"')
    markup = markup.replace(
        'data-widget="webAddToCart"', 'data-widget="webAddToCart" data-state="fixture-private-cart"'
    )
    markup = markup.replace(
        "</button></div></div>", '<span class="tsCompact400Small" hidden>Сегодня</span></button></div></div>'
    )
    markup += '<div aria-hidden="true"><div data-widget="webDelivery">Доставим завтра</div></div>'
    markup = markup.replace(
        "<div><div><div data-content>",
        '<div data-content><button><div class="tsBodyControl400Small">Аккаунт</div></button>'
        '<span class="tsBody400Small">fixture-private-account</span></div><div><div><div data-content>',
    )
    markup = markup.replace(
        "Пример... дом 1</span>",
        'Пример... дом 1</span><div data-widget="anotherWidget">'
        '<span class="tsBody400Small">fixture-private-nested</span></div>',
    )
    if cutoff:
        markup = markup.replace(
            '<span class="tsCompact400Small">Доставим послезавтра',
            'Закажите до <span class="tsCompact400Small">24 декабря',
        )
    url = "https://www.ozon.ru/product/185618681/"
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        page.route("**/*", lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=markup))
        page.goto(url)
        document = page.evaluate(PUBLIC_PAGE_READER)
        browser.close()
    assert "fixture-private" not in str(document)
    session = Mock()
    session.read_public_page.return_value = document
    monkeypatch.setattr(public_catalog, "get_session", lambda: session)
    estimate = public_catalog.delivery_public("185618681")
    assert estimate.delivery == (None if cutoff else "Доставим послезавтра")
    assert (estimate.address, estimate.source) == ("Пример... дом 1", None)

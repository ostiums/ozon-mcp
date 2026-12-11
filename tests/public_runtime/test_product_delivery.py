from pathlib import Path
from unittest.mock import Mock

import pytest
from playwright.sync_api import sync_playwright

from ozon_mcp.parsing.public_storefront import PUBLIC_PAGE_READER
from ozon_mcp.services import public_catalog

FIXTURE = Path("tests/fixtures/public-product-delivery.html")


@pytest.mark.parametrize(
    ("cutoff_tag", "pickup_prompt"), [(None, False), ("div", False), ("p", False), ("span", False), (None, True)]
)
def test_fixed_snapshot_keeps_only_visible_delivery_fields(
    monkeypatch: pytest.MonkeyPatch, cutoff_tag: str | None, *, pickup_prompt: bool
) -> None:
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
    if pickup_prompt:
        markup = markup.replace("Пример... дом 1", "Выберите: адрес доставки, улица Примерная, 42")
    if cutoff_tag:
        markup = markup.replace(
            '<div><span class="tsCompact400Small">Доставим послезавтра</span></div>',
            f'<{cutoff_tag}>Закажите до <span class="tsCompact400Small">24 декабря</span></{cutoff_tag}>',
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
    if pickup_prompt:
        assert "Выберите" not in document["deliveryHtml"]
    assert estimate.delivery == (None if cutoff_tag else "Доставим послезавтра")
    assert (estimate.address, estimate.source) == (None if pickup_prompt else "Пример... дом 1", None)


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        ("Примерск, улица Выдуманная, 42", "Примерск, улица Выдуманная, 42"),
        ("Примерск, Выдуманное ш., 107 к. 2", "Примерск, Выдуманное ш., 107 к. 2"),
        ("Примерск, Берёзовая, 42", "Примерск, Берёзовая, 42"),
        ("Примерск, 1-я Выдуманная, 10", "Примерск, 1-я Выдуманная, 10"),
        ("Выберите адрес доставки", None),
        ("Выберите: адрес доставки", None),
        ("Выберите адрес доставки, улица Примерная, 42", None),
        ("Адрес не указан", None),
        ("fixture-private-exact-path", None),
    ],
)
def test_fixed_snapshot_reads_courier_destination(
    monkeypatch: pytest.MonkeyPatch, address: str, expected: str | None
) -> None:
    markup = Path("tests/fixtures/public-product-courier-delivery.html").read_text(encoding="utf-8")
    markup = markup.replace("Примерск, улица Выдуманная, 42", address)
    markup = markup.replace(
        '<div data-widget="addressBookBarWeb">',
        '<div data-widget="addressBookBarWeb" data-account="fixture-private-header">'
        '<div data-content><div><div><span class="tsBody400Small">fixture-private-account</span>'
        "<p>Аккаунт</p></div></div></div>"
        '<div data-content><div><div><span class="tsBody400Small">fixture-private-button</span>'
        "<button></button></div></div></div>"
        '<div data-content style="display: none"><div><div>'
        '<span class="tsBody400Small">fixture-private-hidden</span></div></div></div>',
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
    if expected is None:
        assert address not in document["deliveryHtml"]
    session = Mock()
    session.read_public_page.return_value = document
    monkeypatch.setattr(public_catalog, "get_session", lambda: session)
    estimate = public_catalog.delivery_public("185618681")
    assert (estimate.delivery, estimate.address, estimate.source) == ("Доставим послезавтра", expected, None)

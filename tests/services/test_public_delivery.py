"""Public product tools read the same SKU, date and displayed destination."""

from pathlib import Path
from unittest.mock import Mock

import pytest

from ozon_mcp.errors import OzonError
from ozon_mcp.models.catalog import DeliveryEstimate
from ozon_mcp.parsing.public_storefront import document_from_html
from ozon_mcp.services import catalog, public_catalog
from ozon_mcp.settings import OzonSettings

URL = "https://www.ozon.ru/product/185618681/"
HEADING = '<div data-widget="webProductHeading"><h1>Test product</h1></div>'
FIXTURE = Path("tests/fixtures/public-product-delivery.html")
LOCATION = "Пример... дом 1"
DATE = "Доставим послезавтра"


def _session(markup: str, monkeypatch: pytest.MonkeyPatch, url: str = URL) -> Mock:
    document = document_from_html(markup)
    document["url"] = url
    session = Mock()
    session.read_public_page.return_value = document
    monkeypatch.setattr(public_catalog, "get_settings", lambda: OzonSettings(storefront="public"))
    monkeypatch.setattr(public_catalog, "get_session", lambda: session)
    return session


def _check(markup: str, date: str | None, address: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    session = _session(markup, monkeypatch)
    for tool in (catalog.product_details, catalog.delivery_estimate):
        result = tool("185618681")
        assert (result.sku, result.delivery, result.address) == ("185618681", date, address)
        if isinstance(result, DeliveryEstimate):
            assert result.source is None
        session.read_public_page.assert_called_once_with("/product/185618681/")
        session.read_public_page.reset_mock()
    session.fetch.assert_not_called()
    session.widget_state.assert_not_called()


@pytest.mark.parametrize(
    ("cart", "date"), [("В корзину", DATE), ("В корзине", "Завтра"), ("В корзину", "Доставим с 24 ноября")]
)
def test_observed_date_and_displayed_location(cart: str, date: str, monkeypatch: pytest.MonkeyPatch) -> None:
    markup = FIXTURE.read_text(encoding="utf-8").replace("В корзину", cart).replace(DATE, date)
    _check(markup, date, LOCATION, monkeypatch)


@pytest.mark.parametrize(
    ("markup", "expected"),
    [
        ('<div data-widget="webDelivery">Доставим завтра</div>', "Доставим завтра"),
        ('<div data-widget="webDelivery" hidden>Доставим завтра</div>', None),
        ("<header>Доставим завтра</header>", None),
        (
            '<div data-widget="webDelivery">Доставим завтра</div><div data-widget="webDelivery">Доставка позже</div>',
            None,
        ),
        ('<div data-widget="webDelivery"><p>Доставка завтра</p><p>Доставка сегодня</p></div>', None),
        ('<div data-widget="webDelivery"><p>Доставка завтра</p><p>Доставка завтра</p></div>', "Доставка завтра"),
        ('<div data-widget="webDelivery">Доставка завтра или послезавтра</div>', None),
        (
            '<div data-widget="webDelivery"><span>Доставка завтра</span><span>Доставка завтра</span></div>',
            "Доставка завтра",
        ),
        ('<div data-widget="webDelivery">Доставка бесплатно</div>', None),
        ('<div data-widget="webDelivery">Завтра, 13 декабря</div>', "Завтра, 13 декабря"),
        ('<div data-widget="webDelivery">Доставка <span>завтра</span></div>', "Доставка завтра"),
        ('<div data-widget="webDelivery"><span>Доставка завтра</span><span>Доставка сегодня</span></div>', None),
        ('<div data-widget="webDelivery"><p>Закажите до 24 декабря</p></div>', None),
        ('<div data-widget="webDelivery"><p>Закажите до</p><p>24 декабря</p></div>', None),
        ('<div data-widget="webDelivery"><p>Закажите до <span>24 декабря</span></p></div>', None),
        ('<div data-widget="webDelivery"><div data-widget="webListReviews">Отзыв от 24 декабря</div></div>', None),
        (
            '<div data-widget="webDelivery">Доставим завтра<p data-widget="webListReviews">Сегодня</p></div>',
            "Доставим завтра",
        ),
        ('<div data-widget="webDelivery">Доставка через 2 дня</div>', "Доставка через 2 дня"),
        (
            '<div data-widget="webDelivery">Доставим с 24 декабря по 26 декабря</div>',
            "Доставим с 24 декабря по 26 декабря",
        ),
        ('<div data-widget="webDelivery"><p>Доставка</p><p>Завтра</p></div>', "Доставка Завтра"),
        ('<div data-widget="webDelivery"><p>В пункт выдачи</p><p>Завтра</p><p>Доставка послезавтра</p></div>', None),
        ('<div data-widget="webDelivery">Доставка: завтра</div>', "Доставка: завтра"),
        ('<div data-widget="webDelivery">Доставим — завтра</div>', "Доставим — завтра"),
        ('<div data-widget="webDelivery">Доставка до 24 декабря</div>', "Доставка до 24 декабря"),
        ('<div data-widget="webDelivery">Доставим 24–26 декабря</div>', "Доставим 24–26 декабря"),
        ('<div data-widget="webDelivery">Доставим 24 декабря или позже</div>', "Доставим 24 декабря или позже"),
        ("", None),
    ],
)
def test_standalone_delivery(markup: str, expected: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    _check(HEADING + markup, expected, None, monkeypatch)


def test_matching_and_conflicting_controls(monkeypatch: pytest.MonkeyPatch) -> None:
    markup = FIXTURE.read_text(encoding="utf-8")
    duplicate = markup.replace(DATE + "</span>", DATE + '</span><span class="tsCompact400Small">Завтра</span>')
    _check(duplicate, None, LOCATION, monkeypatch)
    sticky = markup.replace("webProductMini", "webStickyColumn").replace("webPdpGrid", "webStickyProducts")
    _check(sticky, DATE, LOCATION, monkeypatch)
    main = markup.replace("webProductMini", "webProductMainWidget").replace("webPdpGrid", "webSale")
    _check(main, DATE, LOCATION, monkeypatch)
    _check(markup + markup.replace(DATE, "Послезавтра"), DATE, LOCATION, monkeypatch)
    _check(markup + markup.replace(DATE, "Доставим 24 декабря или позже"), None, LOCATION, monkeypatch)
    _check(markup + markup, DATE, LOCATION, monkeypatch)
    _check(markup + markup.replace(DATE, "Завтра"), None, LOCATION, monkeypatch)
    _check(markup + markup.replace(LOCATION, "Другой пункт"), DATE, None, monkeypatch)
    _check(markup + '<div data-widget="webDelivery">Доставим завтра</div>', None, LOCATION, monkeypatch)


def test_only_current_product_and_selected_location(monkeypatch: pytest.MonkeyPatch) -> None:
    markup = FIXTURE.read_text(encoding="utf-8")
    other = markup[markup.index('<div data-widget="webProductMini"') : markup.index("</body>")].replace(DATE, "Сегодня")
    distractions = (
        f'<div data-widget="webSimilarProducts">{other}</div>'
        f'<div data-widget="webListReviews">{other}</div>'
        f'<div aria-hidden="true">{other}</div>'
        "<header>Доставим завтра</header>"
    )
    foreign = markup.replace(LOCATION, "Другой пункт").replace(DATE, "Сегодня")
    _check(markup + f'<div data-widget="webSimilarProducts">{foreign}</div>', DATE, LOCATION, monkeypatch)
    _check(markup + distractions, DATE, LOCATION, monkeypatch)
    _check(markup.replace("Пункт Ozon •", "Аккаунт") + distractions, DATE, None, monkeypatch)
    _check(markup.replace(DATE, "Бонусы за покупку") + distractions, None, LOCATION, monkeypatch)


@pytest.mark.parametrize("tag", ["div", "p", "span"])
def test_purchase_cutoff_is_not_an_arrival(tag: str, monkeypatch: pytest.MonkeyPatch) -> None:
    markup = FIXTURE.read_text(encoding="utf-8").replace(
        f'<div><span class="tsCompact400Small">{DATE}</span></div>',
        f'<{tag}>Закажите до <span class="tsCompact400Small">24 декабря</span></{tag}>',
    )
    _check(markup, None, LOCATION, monkeypatch)


def test_schema_only_product_with_delivery(monkeypatch: pytest.MonkeyPatch) -> None:
    schema = (
        '<script type="application/ld+json">{"@type":"Product","url":"/product/185618681/","name":"Книга"}</script>'
    )
    _check(
        FIXTURE.read_text(encoding="utf-8").replace("webProductHeading", "unknown") + schema,
        DATE,
        LOCATION,
        monkeypatch,
    )


@pytest.mark.parametrize(
    "markup",
    [
        "<p>Not a product</p>",
        HEADING + '<div data-widget="webCharacteristics"><dl><dt>Артикул</dt><dd>999999</dd></dl></div>',
    ],
)
def test_wrong_product_has_no_delivery(markup: str, monkeypatch: pytest.MonkeyPatch) -> None:
    session = _session(markup, monkeypatch)
    for tool in (catalog.delivery_estimate, catalog.product_details):
        with pytest.raises(OzonError, match="requested SKU"):
            tool("185618681")
        session.read_public_page.assert_called_once_with("/product/185618681/")
        session.read_public_page.reset_mock()


def test_mixed_product_list_cannot_supply_a_page_estimate(monkeypatch: pytest.MonkeyPatch) -> None:
    markup = Path("tests/fixtures/public-storefront-search.html").read_text(encoding="utf-8")
    session = _session(markup + '<div data-widget="webDelivery">Доставим завтра</div>', monkeypatch, "")
    card = catalog.product_details("1600000001")
    assert card.sku == "1600000001"
    assert card.delivery is None
    with pytest.raises(OzonError, match="requested SKU"):
        catalog.delivery_estimate("1600000001")
    assert session.read_public_page.call_count == 2


@pytest.mark.parametrize(
    ("replacement", "expected"),
    [
        ("{}", "Примерск, улица Выдуманная, 42"),
        ('<span class="tsBody400Small">Примерск, Выдуманное ш., 107 к. 2</span>', "Примерск, Выдуманное ш., 107 к. 2"),
        ('<span class="tsBody400Small">Примерск, Берёзовая, 42</span>', "Примерск, Берёзовая, 42"),
        ('<span class="tsBody400Small">Примерск, 1-я Выдуманная, 10</span>', "Примерск, 1-я Выдуманная, 10"),
        ('<p class="tsBodyControl400Small">Аккаунт</p>{}', None),
        ("<p>Аккаунт</p>{}", None),
        ("<button>{}</button>", None),
        ('<div aria-hidden="true">{}</div>', None),
        ('<div data-widget="privateProfile">{}</div>', None),
        ('<span class="tsBody400Small">Выберите адрес доставки</span>', None),
        ('<span class="tsBody400Small">Укажите адрес</span>', None),
        ('<span class="tsBody400Small">Выберите: адрес доставки</span>', None),
        ('<span class="tsBody400Small">Выберите адрес доставки, улица Примерная, 42</span>', None),
        ('<span class="tsBody400Small">Адрес не указан</span>', None),
        ('<span class="tsBody400Small">fixture-private-exact-path</span>', None),
    ],
)
def test_courier_destination(replacement: str, expected: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    markup = Path("tests/fixtures/public-product-courier-delivery.html").read_text(encoding="utf-8")
    field = '<span class="tsBody400Small">Примерск, улица Выдуманная, 42</span>'
    _check(markup.replace(field, replacement.format(field)), DATE, expected, monkeypatch)


def test_conflicting_courier_destinations(monkeypatch: pytest.MonkeyPatch) -> None:
    markup = Path("tests/fixtures/public-product-courier-delivery.html").read_text(encoding="utf-8")
    other = markup.replace("Примерск, улица Выдуманная, 42", "Примерск, улица Несуществующая, 13")
    _check(markup + other, DATE, None, monkeypatch)


def test_pickup_caption_cannot_turn_an_instruction_into_an_address(monkeypatch: pytest.MonkeyPatch) -> None:
    markup = FIXTURE.read_text(encoding="utf-8").replace(LOCATION, "Выберите: адрес доставки, улица Примерная, 42")
    _check(markup, DATE, None, monkeypatch)

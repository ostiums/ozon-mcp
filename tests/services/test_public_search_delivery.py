from pathlib import Path
from types import SimpleNamespace

import pytest

from ozon_mcp.models.catalog import Tile
from ozon_mcp.parsing.public_storefront import document_from_html
from ozon_mcp.services import catalog, public_catalog
from ozon_mcp.settings import OzonSettings

GRID = Path("tests/fixtures/public-search-delivery.html")


def _search(markup: str, monkeypatch: pytest.MonkeyPatch) -> list[Tile]:
    session = SimpleNamespace(read_public_page=lambda _path: document_from_html(markup))
    monkeypatch.setattr(public_catalog, "get_settings", lambda: OzonSettings(storefront="public"))
    monkeypatch.setattr(public_catalog, "get_session", lambda: session)
    return catalog.search("подарки", sort="cheap", limit=20)


@pytest.mark.parametrize("relative", ["Завтра", "Послезавтра", "За 30 минут", "За час", "С 27 ноября"])
def test_search_keeps_visible_badges_with_their_skus(relative: str, monkeypatch: pytest.MonkeyPatch) -> None:
    markup = GRID.read_text(encoding="utf-8").replace("Завтра", relative)
    assert [(t.sku, t.delivery) for t in _search(markup, monkeypatch)] == [
        ("1600000003", None),
        ("1600000002", "19 ноября"),
        ("1600000001", relative),
    ]


def _badge(text: str) -> str:
    return f'<button><div><svg></svg><div class="tsBodyControl500Medium">{text}</div></div><div></div></button>'


@pytest.mark.parametrize(
    ("declarations", "expected"),
    [
        ([["Завтра", "Завтра"], ["Завтра"]], "Завтра"),
        ([[], ["Завтра"]], "Завтра"),
        ([["Завтра", "Послезавтра"], ["Завтра"]], None),
        ([["Завтра"], ["Послезавтра"], ["Завтра"]], None),
    ],
)
def test_duplicate_declarations_across_one_sku(
    declarations: list[list[str]], expected: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    tiles = []
    for index, dates in enumerate(declarations):
        badges = "".join(_badge(text) for text in dates)
        tiles.append(f"""
            <div class="tile-root" data-index="{index}">
              <a target="_blank" href="/product/book-1600000004/"><span class="tsBody500Medium">Книга</span></a>
              <span class="tsHeadline500Medium">500 ₽</span>{badges}
            </div>""")
    markup = (
        '<div data-widget="infiniteVirtualPaginator"><div class="tileGridDesktop">' + "".join(tiles) + "</div></div>"
    )
    assert [(t.sku, t.delivery) for t in _search(markup, monkeypatch)] == [("1600000004", expected)]


def test_search_ignores_hidden_and_incidental_dates(monkeypatch: pytest.MonkeyPatch) -> None:
    distractions = (
        f'<div aria-hidden="true">{_badge("Послезавтра")}</div>'
        '<div class="tsBodyControl500Medium">Сегодня</div>'
        "<button><div>Сегодня</div></button>" + _badge("Скидка до 19 ноября")
    )
    markup = GRID.read_text(encoding="utf-8").replace("</button>", "</button>" + distractions, 1)
    assert _search(markup, monkeypatch)[-1].delivery == "Завтра"

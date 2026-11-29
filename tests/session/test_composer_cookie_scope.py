"""Use offline Chromium cookie storage and a disconnected HTTP session to check scope."""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest
from playwright.sync_api import sync_playwright

from ozon_mcp.constants import COMPOSER_URL, HOME_URL
from ozon_mcp.session.transport import OzonSession
from ozon_mcp.settings import OzonSettings

if TYPE_CHECKING:
    from pathlib import Path


def test_composer_copies_only_applicable_cookies_with_their_original_scope(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = OzonSettings(storefront="composer", profile_dir=tmp_path / "profile", proxy_url=None)
    monkeypatch.setattr("ozon_mcp.session.transport.get_settings", lambda: settings)
    session = OzonSession()
    session._launch_browser = Mock()  # Supply an offline context and suppress the bootstrap navigation/fetch.
    session._page = Mock()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(offline=True)
        session._context = context
        lifetime = int(time.time()) + 3600
        context.add_cookies([
            {"name": "__Secure-user-id", "value": "123456", "url": HOME_URL},
            {"name": "__Secure-user-id", "value": "foreign-id", "url": "https://unrelated.invalid/"},
            {"name": "foreign", "value": "other-site", "url": "https://unrelated.invalid/"},
            {"name": "__Secure-access-token", "value": "foreign-token", "url": "https://unrelated.invalid/"},
            {"name": "storefront-only", "value": "restricted", "domain": ".ozon.ru", "path": "/my/"},
            {"name": "api", "value": "shared", "domain": ".ozon.ru", "path": "/api/"},
            {
                "name": "action-leaf",
                "value": "leaf",
                "domain": "www.ozon.ru",
                "path": "/api/composer-api.bx/_action/v2/fixture",
            },
            {
                "name": "__Secure-access-token",
                "value": "partitioned",
                "domain": ".ozon.ru",
                "path": "/",
                "partitionKey": "https://unrelated.invalid",
                "sameSite": "None",
                "secure": True,
            },
            {
                "name": "__Secure-refresh-token",
                "value": "narrow",
                "domain": "www.ozon.ru",
                "path": "/api/composer-api.bx/",
                "secure": True,
                "httpOnly": True,
                "sameSite": "Strict",
                "expires": lifetime,
            },
        ])
        session._bootstrap()
        jar = {c.name: c for c in session._http.cookies.jar}
        assert set(jar) == {"__Secure-user-id", "__Secure-refresh-token", "api", "action-leaf"}
        assert jar["__Secure-user-id"].value == "123456"
        assert jar["api"].domain == ".ozon.ru"
        assert jar["api"].domain_specified
        assert jar["api"].path == "/api/"
        assert jar["action-leaf"].path == "/api/composer-api.bx/_action/v2/fixture"
        token = jar["__Secure-refresh-token"]
        assert token.domain == "www.ozon.ru"
        assert not token.domain_specified
        assert token.path == "/api/composer-api.bx/"
        assert token.secure
        assert {c["value"] for c in session._synced.values()} == {"123456", "narrow"}
        # libcurl's response cookie format lacks SameSite and can lack
        # the browser's original security/expiry attributes.
        token.value = "rotated"
        token.expires = None
        token.secure = False
        token._rest.clear()
        session.save_state()
        assert "__Secure-refresh-token" not in {c["name"] for c in context.cookies(HOME_URL)}
        rotated = next(c for c in context.cookies(COMPOSER_URL) if c["name"] == "__Secure-refresh-token")
        assert rotated["value"] == "rotated"
        assert rotated["expires"] == lifetime
        assert rotated["secure"]
        assert rotated["httpOnly"]
        assert rotated["sameSite"] == "Strict"
        # An explicit session cookie in libcurl has no expiration and discard=True,
        # including when the response updates only the lifetime of the same value.
        token.discard = True
        session.save_state()
        session_only = next(c for c in context.cookies(COMPOSER_URL) if c["name"] == "__Secure-refresh-token")
        assert session_only["expires"] == -1
        assert session_only["value"] == rotated["value"]
        assert session_only["secure"]
        assert session_only["httpOnly"]
        assert session_only["sameSite"] == "Strict"
        session._http.close()
        browser.close()


@pytest.mark.parametrize(("storefront", "unrelated", "imported"), [("123456", "0", True), ("0", "123456", False)])
def test_legacy_profile_seed_judges_only_the_storefront_guest_cookie(
    tmp_path: Path, storefront: str, unrelated: str, *, imported: bool
) -> None:
    session = OzonSession(profile_dir=tmp_path / "profile")
    session._context = Mock()
    session._seed_state = tmp_path / "state.json"
    cookies = [
        {"name": "__Secure-user-id", "domain": ".ozon.ru", "path": "/", "value": storefront},
        {"name": "__Secure-user-id", "domain": "unrelated.invalid", "path": "/", "value": unrelated},
        {
            "name": "__Secure-user-id",
            "domain": ".ozon.ru",
            "path": "/",
            "value": unrelated,
            "partitionKey": "https://unrelated.invalid",
            "secure": True,
        },
    ]
    session._seed_state.write_text(json.dumps({"cookies": cookies}))
    session._seed_from_state()
    if imported:
        session._context.add_cookies.assert_called_once_with(cookies)
    else:
        session._context.add_cookies.assert_not_called()

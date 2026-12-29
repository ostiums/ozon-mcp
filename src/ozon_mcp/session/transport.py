"""Authenticated OZON session — persistent browser profile, HTTP-served.

OZON's Variti antibot blocks non-browser clients, but a real Chromium only has
to pass the challenge **once**: harvest its cookies plus the exact client-hint
header set, and thereafter direct HTTP via curl_cffi (Chrome TLS impersonation)
reaches the authenticated composer-api / _action endpoints without a live
browser per call.

The browser runs on a **persistent profile** rather than a Playwright
``storage_state`` snapshot. storage_state only carries cookies and
localStorage; OzonID — the auth realm guarding checkout — keeps its session and
device trust outside both, so a snapshot silently drops it and checkout falls
back to a login prompt. A real profile directory keeps everything (IndexedDB,
service workers, device fingerprint), so one interactive login stays valid.

That makes the profile the single source of truth for the session, which is why
cookies rotated on the HTTP side are pushed back into the live context: Chrome
then flushes them to disk, and the refresh chain survives a restart.
"""

import logging
import math
import re
import secrets
import shutil
import stat
import threading
import time
from contextlib import suppress
from http.cookiejar import Cookie, CookieJar
from pathlib import Path
from typing import Any, Final, Self
from urllib.parse import quote, urljoin, urlsplit

from curl_cffi import CurlOpt, requests as curl_requests
from playwright.async_api import Page as AsyncPage
from playwright.sync_api import Error as PlaywrightError, sync_playwright

from ozon_mcp.constants import (
    ACTION_URL,
    COMPOSER_URL,
    ENTRYPOINT_URL,
    HARVEST_HEADERS,
    HOME_URL,
    LAUNCH_ARGS,
    WIDGET_URL,
)
from ozon_mcp.errors import OzonError, RateLimitedError, SessionExpiredError, UpstreamError
from ozon_mcp.parsing.public_storefront import (
    query_key_names,
    url_class,
)
from ozon_mcp.parsing.visible_cards import PUBLIC_TILE_SELECTOR, PUBLIC_TILE_STAGES
from ozon_mcp.session.browser_account import request_on_owned_page
from ozon_mcp.session.page_health import classify_page_title, health_message
from ozon_mcp.session.phone_form import (
    has_separate_russian_prefix,
    login_code_channel,
    normalize_phone_input,
    raise_for_phone_format_error,
    select_phone_input,
)
from ozon_mcp.session.profile_lock import clear_dead_profile_lock
from ozon_mcp.session.proxy import browser_network_args, http_proxy_choice, playwright_proxy
from ozon_mcp.session.public_reader import read_owned_public
from ozon_mcp.session.shared_browser import BrowserLease, acquire_browser
from ozon_mcp.settings import get_settings
from ozon_mcp.utils.observability import BROWSER_ACTIVE, SESSION_BOOTSTRAPS, UPSTREAM_LATENCY, UPSTREAM_REQUESTS
from ozon_mcp.utils.serde import dumps, loads

logger = logging.getLogger("ozon_mcp")

# Cookies that carry the login; only these are worth syncing back to the browser.
_SESSION_COOKIES: Final[frozenset[str]] = frozenset({
    "__Secure-access-token",
    "__Secure-refresh-token",
    "__Secure-user-id",
    "ozonIdAuthResponseToken",
})

Backend = str  # "composer" | "entrypoint" | "action"

# OZON hands out tokens shaped "<ver>.<userId>.<secret>"; userId 0 means guest.
_GUEST_USER_ID: Final = "0"
_TOO_MANY_REQUESTS: Final = 429
_CLIENT_ERROR: Final = 400
_SERVER_ERROR: Final = 500
# Ozon serves each login step from its own "-lite" iframe: the email or phone
# form from /ozonid-lite, the one-time code from /otp-lite — so the frame's URL
# is what tells the two steps apart.
_OTP_FRAME: Final = "otp-lite"
_AUTH_FRAME_PATHS: Final = frozenset({"/ozonid-lite", "/otp-lite"})


_STOREFRONT_COOKIE_DOMAINS: Final = {"www.ozon.ru", ".www.ozon.ru", ".ozon.ru"}
_ACTION_COOKIE_PATH: Final = urlsplit(ACTION_URL).path
_API_COOKIE_PATHS: Final = tuple(urlsplit(url).path for url in (COMPOSER_URL, ENTRYPOINT_URL, WIDGET_URL, ACTION_URL))


def _top_level_partition(cookie: dict[str, Any]) -> bool:
    """A top-level navigation has an Ozon site key and no cross-site ancestor."""
    return not cookie.get("partitionKey") or (
        cookie.get("_crHasCrossSiteAncestor") is False and str(cookie["partitionKey"]) == "https://ozon.ru"
    )


def _api_cookie(cookie: dict[str, Any]) -> bool:
    if cookie["domain"].lower() not in _STOREFRONT_COOKIE_DOMAINS or cookie.get("partitionKey"):
        return False
    path = str(cookie["path"])
    # The concrete action endpoint is only known after bootstrap. Retain its
    # subtree with the original path so libcurl can select the applicable leaves.
    prefix = path if path.endswith("/") else path + "/"
    return path.startswith(_ACTION_COOKIE_PATH) or any(p == path or p.startswith(prefix) for p in _API_COOKIE_PATHS)


def _http_cookie(cookie: dict[str, Any]) -> Cookie:
    domain = cookie["domain"]
    expires = cookie["expires"]
    return Cookie(
        version=0,
        name=cookie["name"],
        value=cookie["value"],
        port=None,
        port_specified=False,
        domain=domain,
        domain_specified=domain.startswith("."),
        domain_initial_dot=domain.startswith("."),
        path=cookie["path"],
        path_specified=True,
        secure=cookie["secure"],
        expires=int(expires) if expires > 0 else None,
        discard=expires <= 0,
        comment=None,
        comment_url=None,
        rest={"HttpOnly": ""} if cookie["httpOnly"] else {},
    )


def _is_auth_frame(url: str) -> bool:
    parsed = urlsplit(url)
    return parsed.scheme == "https" and parsed.netloc == "www.ozon.ru" and parsed.path in _AUTH_FRAME_PATHS


def _validate_api_url(url: str) -> None:
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc != "www.ozon.ru" or not parsed.path.startswith("/api/"):
        raise OzonError("refusing a request outside the fixed HTTPS Ozon API")


def _outcome(status: int) -> str:
    """Bucket the status so the metric label stays low-cardinality."""
    if status == 0:
        return "error"
    if 200 <= status < 300:
        return "ok"
    return f"{status // 100}xx"


def _reject_symlink_ancestors(path: Path) -> None:
    """Validate configured storage before mkdir, chmod or recursive removal."""
    for entry in (path.absolute(), *path.absolute().parents):
        if entry.is_symlink():
            raise OSError(f"session storage must not be a symbolic link: {entry}")


def _make_private(path: Path, *, create: bool = False) -> None:
    """Restrict stored session data without traversing symbolic links.

    Chromium's Singleton files can be links outside the profile. Keep those
    links intact and never change the permissions of their targets.
    """
    _reject_symlink_ancestors(path)
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return
    if stat.S_ISLNK(mode):
        raise OSError(f"session storage must not be a symbolic link: {path}")
    if stat.S_ISREG(mode):
        path.chmod(0o600, follow_symlinks=False)
    elif stat.S_ISDIR(mode):
        path.chmod(0o700, follow_symlinks=False)
        for parent, directories, files in path.walk(follow_symlinks=False):
            for name in directories:
                (parent / name).chmod(0o700, follow_symlinks=False)
            for name in files:
                entry = parent / name
                if stat.S_ISREG(entry.lstat().st_mode):
                    entry.chmod(0o600, follow_symlinks=False)


def _copy_private_profile(source: Path, destination: Path) -> None:
    """Keep the destination private while the copy is being written, too."""
    _reject_symlink_ancestors(source)
    _reject_symlink_ancestors(destination)
    source_path, destination_path = source.resolve(), destination.resolve()
    if source_path.is_relative_to(destination_path) or destination_path.is_relative_to(source_path):
        raise OSError("session profile and backup paths must not overlap")
    _make_private(source)
    if destination.exists():
        shutil.rmtree(destination)
    _make_private(destination, create=True)
    shutil.copytree(
        source,
        destination,
        symlinks=True,
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("Singleton*"),
    )
    _make_private(destination)


def _redirect_detail(location: object, request_url: str) -> str:
    """Return fixed labels only. Destination text is never included."""
    prefix = "Redirect destination: "
    if location is None or (isinstance(location, str) and not location):
        return prefix + "host=missing; path=unknown."
    if not isinstance(location, str):
        return prefix + "host=malformed; path=unknown."
    return prefix + _redirect_classes(location, request_url)


def _redirect_classes(location: str, request_url: str) -> str:
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in location) or "\\" in location:
        return "host=malformed; path=unknown."
    try:
        target = urlsplit(urljoin(request_url, location))
        host = target.hostname
        port = target.port
    except (ValueError, UnicodeError):
        return "host=malformed; path=unknown."
    if port is not None and port <= 0:
        return "host=malformed; path=unknown."
    if target.scheme not in {"https", "http"} or not host or target.username is not None or target.password is not None:
        return "host=malformed; path=unknown."
    if host == "www.ozon.ru":
        host_class = "same-canonical-ozon"
    elif host == "ozon.ru" or host.endswith(".ozon.ru"):
        host_class = "other-ozon"
    else:
        host_class = "external"
    path = target.path
    if path in {"/", "/search/"}:
        path_class = path
    elif path == "/api" or path.startswith("/api/"):
        path_class = "api-path"
    else:
        path_class = "other-path"
    return f"host={host_class}; path={path_class}."


def _page_is_closed(page: Any) -> bool:
    closed = getattr(page, "is_closed", None)
    if closed is None:
        return False
    try:
        return bool(closed())
    except Exception:
        return True


def _driver_disconnected(playwright: Any) -> bool:
    # Page.is_closed() stays false when the local driver dies before delivering
    # close events. A second RPC can then wait forever on its dead dispatcher.
    implementation = getattr(playwright, "_impl_obj", None)
    connection = getattr(implementation, "_connection", None)
    driver = getattr(connection, "_transport", None)
    failure = getattr(driver, "on_error_future", None)
    return failure is not None and bool(failure.done())


def _elapsed_ms(started: float) -> int:
    return max(0, int((time.monotonic() - started) * 1000))


_STAGE_FIELDS: Final = {
    "paginator": "paginator",
    "tile_grids": "tile_grids",
    "tile_roots": "tile_roots_attached",
    "product_anchors": "product_anchors_attached",
    "title_spans": "title_spans_attached",
}


def _immediate_count(page: Any, selector: str) -> int | str:
    try:
        return int(page.locator(selector).count())
    except Exception:
        return "error"


def _budget_left(started: float, total_ms: int) -> bool:
    return _elapsed_ms(started) < total_ms


def _listed_pages(context: Any) -> list[Any] | None:
    """The context's page objects, or None when the list cannot be read.

    Only the list is read. No page body, title, or URL is touched here.
    """
    if context is None:
        return None
    try:
        return list(context.pages)
    except Exception:
        return None


def _identity_mark(page: Any, context: Any) -> dict[str, Any]:
    """Which owned page this is, without its URL, title, or any other tab's body.

    Other pages contribute a count of ``ozon-search`` classifications only.
    Query names are returned only when this page itself is that class.
    """
    pages = _listed_pages(context)
    owned_index: int | None = None
    other_search = 0
    if pages is not None:
        for index, candidate in enumerate(pages):
            if candidate is page:
                owned_index = index
                continue
            try:
                candidate_url = getattr(candidate, "url", "")
            except Exception:
                candidate_url = ""
            if url_class(candidate_url) == "ozon-search":
                other_search += 1
    try:
        raw_url = getattr(page, "url", "")
    except Exception:
        raw_url = ""
    klass = url_class(raw_url)
    if klass == "ozon-search":
        keys, dropped = query_key_names(raw_url)
    else:
        keys, dropped = "not_taken", 0
    return {
        "context_pages": len(pages) if pages is not None else None,
        "owned_index": owned_index,
        "other_search_pages": other_search if pages is not None else None,
        "url_class": klass,
        "query_keys": keys,
        "query_keys_dropped": dropped,
    }


def _stage_counts(page: Any, *, started: float, total_ms: int) -> dict[str, Any]:
    """Non-waiting attached and visible counts. A late stage is None, not zero."""
    measured: dict[str, Any] = {}
    for name, selector in PUBLIC_TILE_STAGES:
        field = _STAGE_FIELDS[name]
        measured[field] = _immediate_count(page, selector) if _budget_left(started, total_ms) else None
    if not _budget_left(started, total_ms):
        measured["title_spans_visible"] = None
        measured["first_title_visible"] = None
        return measured
    try:
        measured["title_spans_visible"] = int(page.locator(PUBLIC_TILE_SELECTOR).filter(visible=True).count())
    except Exception:
        measured["title_spans_visible"] = "error"
    attached = measured.get("title_spans_attached")
    if not _budget_left(started, total_ms):
        measured["first_title_visible"] = None
    elif attached == 0:
        measured["first_title_visible"] = False
    elif isinstance(attached, int) and attached > 0:
        try:
            measured["first_title_visible"] = bool(page.locator(PUBLIC_TILE_SELECTOR).first.is_visible())
        except Exception:
            measured["first_title_visible"] = "error"
    else:
        measured["first_title_visible"] = None
    return measured


def _public_catalog_path(path: str) -> str:
    """Allow only a same-site search, category or product path."""
    if not path.startswith("/") or path.startswith("//") or "\\" in path or any(ord(char) < 32 for char in path):
        message = "public storefront reads only an on-site catalog path"
        raise OzonError(message)
    parsed = urlsplit(path)
    if parsed.scheme or parsed.netloc:
        message = "public storefront reads only an on-site catalog path"
        raise OzonError(message)
    route = parsed.path
    if route == "/search" or route.startswith(("/search/", "/category/", "/product/")):
        return path
    message = "public storefront reads only /search, /category and /product"
    raise OzonError(message)


def _response_redirect_detail(response: Any, status: int, url: str) -> str:
    if response is None or not 300 <= status < _CLIENT_ERROR:
        return ""
    location = None
    with suppress(Exception):
        location = response.headers.get("Location")
    return _redirect_detail(location, url)


class OzonSession:  # ruff: ignore[too-many-public-methods] - shared browser operations
    """Persistent-profile browser plus a curl_cffi transport (thread-safe)."""

    def __init__(self, profile_dir: Path | None = None) -> None:
        settings = get_settings()
        self._profile = profile_dir or settings.profile_dir
        self._backup = settings.profile_backup
        self._seed_state = settings.state_path
        self._impersonate = settings.impersonate
        self._lock = threading.RLock()
        self._playwright: Any = None
        self._browser_lease: BrowserLease | None = None
        self._context: Any = None
        self._page: Any = None
        self._http: Any = None
        self._headers: dict[str, str] = {}
        self._synced: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._logging_in = False
        self._last_used = 0.0

    # -- browser lifecycle ---------------------------------------------------
    def _launch_browser(self) -> None:
        self._discard_dead_browser()
        if self._page is not None:
            self._raise_for_antibot_challenge()
            return
        public = get_settings().storefront == "public"
        fresh = not (self._profile / "Default").exists()
        if public:
            if fresh:
                raise OzonError("Public mode requires an existing profile; no state is imported.")
        else:
            _make_private(self._profile, create=True)
            _make_private(self._backup)
            _make_private(self._seed_state)
            self._clear_stale_lock()
        settings = get_settings()
        proxy_url = settings.proxy_url.get_secret_value() if settings.proxy_url is not None else None
        launch_kwargs: dict[str, Any] = {
            "user_data_dir": str(self._profile),
            "headless": False,
            "timeout": int(settings.public_read_timeout * 1000) if public else self._browser_ms(),
            "args": [*LAUNCH_ARGS, *browser_network_args(proxy_url=proxy_url, remote_dns=settings.proxy_remote_dns)],
            "locale": "ru-RU",
            "timezone_id": "Europe/Moscow",
            "viewport": {"width": 1366, "height": 900},
            # Keep SIGTERM for this process. Playwright's default handler would replace it.
            "handle_sigterm": False,
        }
        proxy = playwright_proxy(proxy_url)
        if proxy is not None:
            launch_kwargs["proxy"] = proxy
        if settings.browser_channel is not None:
            launch_kwargs["channel"] = settings.browser_channel
        try:
            self._playwright = sync_playwright().start()
            self._open_context(launch_kwargs, public=public, fresh=fresh)
        except BaseException:
            self._close_browser()
            raise
        BROWSER_ACTIVE.set(1)
        if public:
            return  # Public catalog navigation owns its shared deadline.
        self._page.goto(HOME_URL, wait_until="domcontentloaded", timeout=self._browser_ms(1.5))
        self._page.wait_for_timeout(12_000)  # let Variti set cookies
        self._raise_for_antibot_challenge()

    def _open_context(self, launch_kwargs: dict[str, Any], *, public: bool, fresh: bool) -> None:
        if public:
            launch_kwargs["display_mode"] = get_settings().display
            self._browser_lease = acquire_browser(self._profile, launch_kwargs, get_settings().public_read_timeout)
            self._context, self._page = self._browser_lease.attach(self._playwright, get_settings().public_read_timeout)
        else:
            self._context = self._playwright.chromium.launch_persistent_context(**launch_kwargs)
            if fresh:
                self._seed_from_state()
            self._page = self._context.pages[0] if self._context.pages else self._context.new_page()

    def _raise_for_antibot_challenge(self, title: str | None = None) -> None:
        """Stop on an unhealthy title. A network title is not a CAPTCHA."""
        message = health_message(classify_page_title((self._page.title() if title is None else title) or ""))
        if message is None:
            return
        self._logging_in = False
        logger.warning("%s", message)
        raise RuntimeError(message)

    def back_up_profile(self) -> None:
        """Snapshot a profile that is known to be signed in.

        Some Ozon pages sign the session out — the payment-confirmation page
        does — and with a persistent profile Chrome writes that logged-out state
        straight to disk, where no HTTP-side guard can intercept it. Without a
        copy, recovering costs another one-time code from the account owner.

        The browser is closed first, and that is the whole point: Chromium keeps
        its cookie jar in memory and writes it out when it exits, so copying the
        directory while it runs snapshots the session as it was *before* the
        login — which is how a fresh sign-in ended up backed up as a guest one.
        """
        self._close_browser()
        if not self._profile.exists():
            return
        try:
            _copy_private_profile(self._profile, self._backup)
            logger.info("backed up the signed-in profile to %s", self._backup)
        except OSError:
            logger.warning("could not back up the profile", exc_info=True)

    def restore_profile(self) -> bool:
        """Put the last signed-in profile back, if one was kept."""
        try:
            _make_private(self._backup)
            if not (self._backup / "Default").exists():
                return False
            self._close_browser()
            _copy_private_profile(self._backup, self._profile)
        except OSError:
            logger.warning("could not restore the profile", exc_info=True)
            return False
        logger.info("restored the signed-in profile from %s", self._backup)
        return True

    def _clear_stale_lock(self) -> None:
        """Drop a lock whose owner is dead. A live or foreign owner blocks startup."""
        for name in clear_dead_profile_lock(self._profile):
            logger.info("removed stale profile lock %s", name)

    def _seed_from_state(self) -> None:
        """Import a legacy ``state.json`` into a brand-new profile.

        Enough to keep the read tools working without a fresh login; it cannot
        restore OzonID, so checkout still needs one interactive sign-in.
        """
        try:
            _make_private(self._seed_state)
            saved = loads(self._seed_state.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.info("no session to seed at %s; interactive login required", self._seed_state)
            return
        cookies = [c for c in saved.get("cookies") or [] if c.get("name") and c.get("domain")]
        if any(
            c["name"] == "__Secure-user-id"
            and c.get("value") == _GUEST_USER_ID
            and c["domain"].lower() in _STOREFRONT_COOKIE_DOMAINS
            and c.get("path", "/") == "/"
            and _top_level_partition(c)
            for c in cookies
        ):
            logger.warning("seed session at %s is anonymous; interactive login required", self._seed_state)
            return
        if cookies:
            self._context.add_cookies(cookies)
            logger.info("seeded %d cookies from %s into a fresh profile", len(cookies), self._seed_state)

    def _close_browser(self) -> None:
        lease = getattr(self, "_browser_lease", None)
        owned = self._page if lease is not None else self._context
        if _driver_disconnected(self._playwright):
            owned = None
        for obj, method in ((owned, "close"), (self._playwright, "stop")):
            try:
                if obj is not None:
                    getattr(obj, method)()
            except Exception:
                logger.debug("browser teardown error", exc_info=True)
        if lease is not None:
            lease.close()
        self._browser_lease = None
        self._playwright = self._context = self._page = None
        BROWSER_ACTIVE.set(0)
        if get_settings().storefront != "public":
            _make_private(self._profile)

    def _discard_dead_browser(self) -> None:
        lease = getattr(self, "_browser_lease", None)
        if (
            _driver_disconnected(self._playwright)
            or (lease is not None and not lease.is_alive())
            or (self._page is not None and _page_is_closed(self._page))
        ):
            self._close_browser()

    def _ensure_browser(self) -> None:
        self._discard_dead_browser()
        if self._page is None:
            self._launch_browser()

    # -- bootstrap: harvest cookies + headers, build the HTTP session --------
    def _bootstrap(self, reason: str = "initial") -> None:
        SESSION_BOOTSTRAPS.labels(reason=reason).inc()
        if get_settings().storefront == "public":
            raise OzonError("Public account requests use the owned browser, not HTTP bootstrap.")
        self._launch_browser()
        if not self._browser_is_signed_in():
            # A page signed the profile out; put the kept copy back rather than
            # asking the account owner for another code.
            if self.restore_profile():
                SESSION_BOOTSTRAPS.labels(reason="restored").inc()
                self._launch_browser()
            if not self._browser_is_signed_in() and not self._logging_in:
                # Answering anyway would look like an empty account.
                raise SessionExpiredError
        captured: dict[str, str] = {}

        def on_request(request: Any) -> None:
            if "composer-api.bx/page/json/v2" in request.url and not captured:
                captured.update(request.headers)

        self._page.on("request", on_request)
        self._page.evaluate(
            "async () => { await fetch('/api/composer-api.bx/page/json/v2?url=/my/orderlist',"
            " {headers: {accept: 'application/json'}, credentials: 'include'}); }"
        )
        self._page.wait_for_timeout(500)
        cookies = [c for c in self._context.cookies() if _api_cookie(c)]
        jar = CookieJar()
        for cookie in cookies:
            jar.set_cookie(_http_cookie(cookie))
        self._http = curl_requests.Session(cookies=jar, **self._http_client_kwargs())
        self._headers = {k: v for k, v in captured.items() if k.lower() in HARVEST_HEADERS}
        self._synced = {(c["name"], c["domain"], c["path"]): c for c in cookies if c["name"] in _SESSION_COOKIES}
        self._last_used = time.time()

    def _http_client_kwargs(self) -> dict[str, Any]:
        """Explicit proxy, or an empty proxy so libcurl ignores the environment.

        curl_cffi stores ``trust_env`` but does not apply it. An explicit proxy
        is used for every scheme, and HTTPS uses CONNECT. ``NO_PROXY`` does not
        replace that proxy. With no configured proxy, an empty proxy string
        stops libcurl from reading ``http_proxy``.
        """
        settings = get_settings()
        proxy_url = settings.proxy_url.get_secret_value() if settings.proxy_url is not None else None
        choice = http_proxy_choice(proxy_url)
        # libcurl also reads NO_PROXY independently of curl_cffi's trust_env.
        # Set it explicitly so an ambient wildcard cannot bypass this proxy.
        kwargs: dict[str, Any] = {
            "impersonate": self._impersonate,
            "trust_env": False,
            "curl_options": {CurlOpt.NOPROXY: ""},
        }
        if choice.disable_env_proxy:
            kwargs["curl_options"][CurlOpt.PROXY] = ""
            return kwargs
        kwargs["proxy"] = choice.proxy
        if choice.proxy_auth is not None:
            kwargs["proxy_auth"] = choice.proxy_auth
        return kwargs

    def _browser_is_signed_in(self) -> bool:
        """Whether the profile still holds a session, judged by its own cookie."""
        return self._cookie_user() is not None

    def _cookie_user(self) -> str | None:
        try:
            cookies = self._context.cookies(HOME_URL)
        except PlaywrightError:
            raise OzonError("The browser could not read the sign-in cookie. Sign-in is unknown.") from None
        cookie = next((c for c in cookies if c["name"] == "__Secure-user-id" and _top_level_partition(c)), None)
        value = (cookie or {}).get("value")
        return str(value) if value and value != _GUEST_USER_ID else None

    def _ensure_http(self) -> None:
        # The browser is deliberately kept alive: it owns the profile, so closing
        # it would leave HTTP-side token rotations with nowhere to be persisted.
        if self._http is None or not self._headers:
            self._bootstrap()

    def _rebootstrap(self) -> None:
        self._http = None
        self._close_browser()
        self._bootstrap(reason="rechallenge")

    # -- persistence ---------------------------------------------------------
    def save_state(self) -> None:
        """Push HTTP-rotated session cookies back into the browser profile."""
        with self._lock:
            if get_settings().storefront == "public":
                return  # Browser owns token rotation; never inject cookies.
            if self._context is None or self._http is None:
                return
            jar = {(c.name, c.domain, c.path): c for c in self._http.cookies.jar if c.name in _SESSION_COOKIES}
            # Visiting the checkout login flow downgrades the session to a guest
            # one. Persisting that would overwrite a working login with an
            # anonymous token and silently lock the account out.
            if any(
                c.name == "__Secure-user-id"
                and c.value == _GUEST_USER_ID
                and c.domain.lower() in _STOREFRONT_COOKIE_DOMAINS
                and c.path == "/"
                for c in jar.values()
            ):
                logger.warning("session went anonymous upstream; refusing to persist it")
                return
            rotated: list[dict[str, Any]] = []
            for key, c in jar.items():
                previous = self._synced.get(key, {})
                previous_expiry = previous.get("expires", -1)
                expires = c.expires
                if expires is None:
                    expires = -1 if c.discard else previous_expiry
                if previous.get("value") == c.value and int(previous_expiry) == int(expires):
                    continue
                cookie = {**previous, "name": c.name, "value": c.value, "domain": c.domain, "path": c.path}
                cookie["secure"] = previous.get("secure", False) or c.secure
                cookie["httpOnly"] = (
                    previous.get("httpOnly", False)
                    or c.has_nonstandard_attr("HttpOnly")
                    or c.get_nonstandard_attr("http_only") == "True"
                )
                cookie["expires"] = expires
                rotated.append(cookie)
            if not rotated:
                return
            try:
                self._context.add_cookies(rotated)
                self._synced.update({(c["name"], c["domain"], c["path"]): c for c in rotated})
                logger.info("synced %d rotated cookie(s) into the profile", len(rotated))
            except Exception:
                logger.debug("cookie sync error", exc_info=True)

    def close(self) -> None:
        with self._lock:
            self.save_state()
            self._close_browser()
            self._http = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    # -- HTTP transport ------------------------------------------------------
    @staticmethod
    def _blocked(status: int, text: str) -> bool:
        return status in {403, 307} or "incidentId" in text or "abt-challenge" in text

    @staticmethod
    def _browser_ms(share: float = 1.0) -> int:
        """A Playwright timeout in milliseconds, from the configured budget.

        Playwright counts in milliseconds and the setting is in seconds; the
        share scales one wait against the others, so tuning one number moves
        them all together instead of leaving eight literals to chase.
        """
        return int(get_settings().browser_timeout * share * 1000)

    def _sleep_before_retry(self, attempt: int, retry_after: float | None) -> None:
        """Wait before the next attempt: what Ozon asked for, or a backoff.

        The wait is capped and jittered — capped because a Retry-After of an
        hour must not hang a tool call, jittered because several calls that
        failed together would otherwise come back in lockstep.
        """
        settings = get_settings()
        base = retry_after if retry_after is not None else settings.retry_backoff_seconds * (2 ** (attempt - 1))
        delay = min(base, settings.retry_cap_seconds)
        # secrets, not random: the module is used for nothing else here, and one
        # source of randomness is one less thing to get wrong.
        time.sleep(delay * (0.5 + secrets.randbelow(500) / 1000))

    @staticmethod
    def _retry_after(response: Any) -> float | None:
        """The wait Ozon asked for, if it asked in seconds."""
        header = ""
        with suppress(Exception):
            header = str((response.headers or {}).get("Retry-After") or "")
        try:
            seconds = float(header.strip())
        except ValueError:
            return None
        return seconds if math.isfinite(seconds) and seconds >= 0 else None

    def _request(self, method: str, url: str, body: object = None, backend: Backend = "composer") -> dict[str, Any]:
        """One call to Ozon, retried, and never answered with an empty page.

        A failure used to come back as ``{"widgetStates": {}}``, which every
        parser turns into an empty list — so a 502, a timeout or a rate limit
        read exactly like an account with no orders. Anything that is not a page
        now raises instead.

        A command's 4xx carrying JSON is passed through on purpose: Ozon
        reports refused actions that way, and the caller needs the reason.
        Reads always reject error statuses, including JSON error pages.
        """
        _validate_api_url(url)
        settings = get_settings()
        # A timeout or a 5xx can arrive after the action has already committed.
        # Without an upstream idempotency key, replaying it can order twice.
        attempts = max(1, settings.request_attempts) if method.upper() in {"GET", "HEAD"} else 1
        with self._lock:
            if getattr(self, "_page", None) is not None and getattr(self, "_context", None) is not None:
                self._reconcile_completed_manual_login()
            if self._logging_in:
                raise OzonError("login is in progress; finish submit_login_code() before reading account data")
            if settings.storefront == "public":
                return self._request_in_browser(method, url, body, backend)
            return self._request_http(method, url, body, backend, attempts)

    def _request_http(self, method: str, url: str, body: object, backend: Backend, attempts: int) -> dict[str, Any]:
        settings = get_settings()
        status, text, retry_after = 0, "", None
        started = time.monotonic()
        response: Any = None
        redirect_detail = ""
        for attempt in range(1, attempts + 1):
            redirect_detail = ""
            self._ensure_http()
            headers = dict(self._headers)
            headers["accept"] = "application/json"
            if body is not None:
                headers["content-type"] = "application/json"
            try:
                response = self._http.request(
                    method,
                    url,
                    headers=headers,
                    timeout=settings.request_timeout,
                    allow_redirects=False,
                    data=dumps(body) if body is not None else None,
                )
                status, text = response.status_code, response.text
                retry_after = self._retry_after(response) if status == _TOO_MANY_REQUESTS else None
            # A transport failure carries no status; it is retried like a 5xx.
            except Exception:
                response = None
                status, text, retry_after = 0, "", None
                logger.debug("upstream transport error (%s)", backend)

            redirect_detail = _response_redirect_detail(response, status, url)
            action = self._retry_action(status, text, attempt, attempts, backend)
            if action == "rebootstrap":
                self._rebootstrap()
                continue
            if action == "sleep":
                self._sleep_before_retry(attempt, retry_after)
                continue
            if action == "page":
                return self._page_from(
                    text,
                    status,
                    backend,
                    started,
                    url=url,
                    allow_client_error=method.upper() != "GET",
                    redirect_detail=redirect_detail,
                )
        UPSTREAM_LATENCY.labels(backend=backend).observe(time.monotonic() - started)
        UPSTREAM_REQUESTS.labels(backend=backend, outcome="failed").inc()
        if status == _TOO_MANY_REQUESTS:
            raise RateLimitedError(retry_after)
        raise UpstreamError(status, redirect_detail)

    def _request_in_browser(self, method: str, url: str, body: object, backend: Backend) -> dict[str, Any]:
        """Existing account operations on the authenticated browser's own origin.

        This does not use curl impersonation, harvest headers, transfer cookies,
        restore profiles, follow redirects, or retry commands after an uncertain
        result. Catalog reads still use only the passive public DOM reader.
        """
        self._ensure_browser()
        if self._page is None or _page_is_closed(self._page):
            raise OzonError("Account request has no open owned page.")
        if not self._browser_is_signed_in():
            raise SessionExpiredError
        started = time.monotonic()
        response = self._page._sync(  # ruff: ignore[private-member-access] - same-page bounded async bridge
            request_on_owned_page(
                AsyncPage(self._page._impl_obj),  # ruff: ignore[private-member-access] - same owned page
                method,
                url,
                body,
                budget=get_settings().request_timeout,
                check_title=self._raise_for_antibot_challenge,
            )
        )
        return self._page_from(
            response["text"], response["status"], backend, started, url=url, allow_client_error=method.upper() != "GET"
        )

    def _retry_action(self, status: int, text: str, attempt: int, attempts: int, backend: Backend) -> str:
        if self._blocked(status, text):
            UPSTREAM_REQUESTS.labels(backend=backend, outcome="rechallenge").inc()
            return "rebootstrap" if attempt < attempts else "stop"
        if status == _TOO_MANY_REQUESTS or status >= _SERVER_ERROR or status == 0:
            UPSTREAM_REQUESTS.labels(backend=backend, outcome=_outcome(status)).inc()
            return "sleep" if attempt < attempts else "stop"
        return "page"

    def _reconcile_completed_manual_login(self) -> None:
        """Clear login-in-progress only after a signed-in browser with no auth frame.

        A changed title or a finished wait is not enough. The code form and a
        signed-out profile leave the flag set.
        """
        if not self._logging_in or self._page is None or self._context is None:
            return
        try:
            frames = list(self._page.frames)
        except Exception:
            return
        if any(_is_auth_frame(getattr(frame, "url", "") or "") for frame in frames):
            return
        if not self._browser_is_signed_in():
            return
        self._logging_in = False

    def _page_from(
        self,
        text: str,
        status: int,
        backend: Backend,
        started: float,
        *,
        url: str,
        allow_client_error: bool = False,
        redirect_detail: str = "",
    ) -> dict[str, Any]:
        """Turn a served response into a page, or refuse to call it one.

        Error pages cannot stand in for an empty account. JSON refusals are
        retained only for commands, where callers inspect their error fields.
        """
        UPSTREAM_LATENCY.labels(backend=backend).observe(time.monotonic() - started)
        UPSTREAM_REQUESTS.labels(backend=backend, outcome=_outcome(status)).inc()
        if status == 401:
            raise SessionExpiredError
        if status >= _CLIENT_ERROR and not allow_client_error:
            raise UpstreamError(status)
        self._last_used = time.time()
        self.save_state()
        try:
            data = loads(text)
        except ValueError:
            data = None
        if 300 <= status < _CLIENT_ERROR or not isinstance(data, dict):
            raise UpstreamError(status, redirect_detail)
        # A JSON field must never turn an accepted add into a retryable refusal.
        if url == ACTION_URL + "v2/addToCart" or "_httpStatus" not in data:
            data["_httpStatus"] = status
        return data

    def fetch(self, path: str, backend: Backend = "composer") -> dict[str, Any]:
        """Fetch a page's JSON by on-site path. backend: composer | entrypoint.

        ``%`` is left alone, so a caller that had to escape a value — a search
        phrase, which may hold ``&`` — hands over an already-encoded path and
        gets it through intact. Escaping it again turned "тунец" into
        ``%25D1%2582…``, and Ozon answered that nonsense query with whatever it
        felt like: car accessories, for canned tuna. ``?``, ``&`` and ``=`` stay
        raw so the page query remains the page query. A redirect is refused.
        That refusal is why a live search 302 is ``upstream_unavailable``; the
        server reason for that 302 was not established.
        """
        base = ENTRYPOINT_URL if backend == "entrypoint" else COMPOSER_URL
        return self._request("GET", base + quote(path, safe="/?=&%"), backend=backend)

    def post_page(self, path: str, body: object, backend: Backend = "composer") -> dict[str, Any]:
        """POST a page-level command and get the refreshed page back.

        Some controls are not ``_action`` endpoints: the site posts to the
        page's own JSON URL and re-renders from the response. Which backend
        serves it depends on the page — the cart posts to composer, the checkout
        to entrypoint — and posting to the wrong one silently changes nothing.
        """
        base = ENTRYPOINT_URL if backend == "entrypoint" else COMPOSER_URL
        # The inner path is a *value* of the endpoint's url= parameter, so its
        # own query has to be escaped: left raw, its parameters detach and act
        # on the endpoint instead, and the command silently does nothing.
        return self._request("POST", base + quote(path, safe="/"), body=body, backend=backend)

    def widget_state(self, state_id: str, async_data: str) -> dict[str, Any]:
        """Fill one lazily-loaded widget by naming its state.

        The page ships such widgets empty; the site then posts a base64
        descriptor of the component to this endpoint to get the real content.
        """
        return self._request("POST", WIDGET_URL + quote(state_id, safe=""), body={"asyncData": async_data})

    def action(self, action_path: str, body: object) -> dict[str, Any]:
        """POST a composer ``_action/<action_path>`` (body sent as JSON verbatim)."""
        path = action_path.partition("?")[0]
        if not re.fullmatch(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*", path) or any(
            ord(char) < 32 or char in "\\#" for char in action_path
        ):
            raise OzonError("invalid Ozon action path")
        return self._request("POST", ACTION_URL + action_path, body=body, backend="action")

    def refresh(self) -> bool:
        """Silent session refresh (no 2FA): re-bootstrap so OZON mints a fresh
        access-token on navigation, then persist. Returns the auth state.
        """
        with self._lock:
            if get_settings().storefront == "public":
                self._ensure_browser()
                # Refresh the public document without restoring or importing state.
                self._page.goto(HOME_URL, wait_until="domcontentloaded", timeout=self._browser_ms())
                self._raise_for_antibot_challenge()
                return self._browser_is_signed_in()
            self._rebootstrap()
            return self.is_authenticated(self.fetch("/my/orderlist"))

    # -- DOM reads (need the browser) ----------------------------------------
    def read_public_page(self, path: str) -> dict[str, Any]:
        """Read one owned public document; never adopt restored or foreign tabs."""
        checked = _public_catalog_path(path)
        with self._lock:
            if self._logging_in:
                raise OzonError("login is in progress; finish it before reading the storefront")
            started = time.monotonic()
            total_ms = int(get_settings().public_read_timeout * 1000)
            self._ensure_browser()
            if self._page is None or _page_is_closed(self._page):
                raise OzonError("Public read has no open owned page. This is not an empty search result.")
            # Same Playwright loop and same page. The small sync/async bridge is
            # needed because sync Page.evaluate has no timeout parameter.
            data = self._page._sync(  # ruff: ignore[private-member-access] - same-page bounded async bridge
                read_owned_public(
                    AsyncPage(self._page._impl_obj),  # ruff: ignore[private-member-access] - same owned page
                    HOME_URL.rstrip("/") + checked,
                    deadline=started + total_ms / 1000,
                    total_ms=total_ms,
                    check_title=self._raise_for_antibot_challenge,
                )
            )
            self._last_used = time.time()
            return data

    def probe_owned_search(self) -> dict[str, Any]:
        """Structural counts for the current owned page. Does not navigate or adopt a tab.

        The browser is not launched. Other pages contribute only a search-class
        count. DOM counts are taken only when this page's URL class is
        ``ozon-search``. No HTML, title, URL, or cookie is returned.
        """
        settings = get_settings()
        report: dict[str, Any] = {
            "storefront": settings.storefront,
            "public_read_timeout": settings.public_read_timeout,
            "browser_timeout": settings.browser_timeout,
            "navigated": False,
            "owned_page": "absent",
            "dom_counts": "not_taken",
            "url_class": "missing",
            "query_keys": "not_taken",
            "query_keys_dropped": 0,
            "context_pages": None,
            "owned_index": None,
            "other_search_pages": None,
            "elapsed_ms": 0,
            "document_visibility": "unread",
            "document_focused": None,
        }
        with self._lock:
            if self._page is None or _page_is_closed(self._page):
                return report
            started = time.monotonic()
            total_ms = int(settings.public_read_timeout * 1000)
            mark = _identity_mark(self._page, self._context)
            report.update(
                owned_page="present",
                url_class=mark["url_class"],
                query_keys=mark["query_keys"],
                query_keys_dropped=mark["query_keys_dropped"],
                context_pages=mark["context_pages"],
                owned_index=mark["owned_index"],
                other_search_pages=mark["other_search_pages"],
            )
            if mark["url_class"] != "ozon-search":
                report["elapsed_ms"] = _elapsed_ms(started)
                return report
            counts = _stage_counts(self._page, started=started, total_ms=total_ms)
            # This sanctioned probe is counts-only: no evaluate script.
            visibility, focused = "unread", None
            report.update(counts)
            report["document_visibility"] = visibility
            report["document_focused"] = focused
            report["dom_counts"] = "measured"
            report["elapsed_ms"] = _elapsed_ms(started)
            return report

    def page_extract(self, path: str, js: str, *, scroll: bool = False) -> Any:
        """Navigate to ``path`` and evaluate ``js`` against the rendered DOM.

        Kept only as a fallback: everything is served over HTTP now, but the
        delivery estimate rides a layout-pinned widget endpoint, so reading the
        rendered page is the safety net if Ozon changes that layout.
        """
        if not path.startswith("/") or path.startswith("//") or "\\" in path or any(ord(char) < 32 for char in path):
            raise OzonError("DOM extraction requires an on-site Ozon path")
        with self._lock:
            self._ensure_browser()
            url = HOME_URL.rstrip("/") + path
            self._page.goto(url, wait_until="domcontentloaded", timeout=self._browser_ms())
            self._page.wait_for_timeout(6_000)
            if scroll:  # trigger lazy widgets
                for delta in (4000, 9000, 16000):
                    self._page.mouse.wheel(0, delta)
                    self._page.wait_for_timeout(1500)
            self._last_used = time.time()
            return self._page.evaluate(js)

    # -- interactive login ---------------------------------------------------
    def _auth_frame(self) -> Any:
        """The iframe holding the current login step; wait for it to appear.

        The step changes the iframe: the email form is served from
        ``/ozonid-lite`` and, once the address is submitted, Ozon swaps in
        ``/otp-lite`` for the code. Matching only the first URL made the code
        step look like a vanished login form, so a login begun in one call could
        never be completed in another.
        """
        for _ in range(30):
            frame = next((frame for frame in self._page.frames if _is_auth_frame(frame.url or "")), None)
            if frame is not None:
                return frame
            self._page.wait_for_timeout(1000)
        msg = "OzonID login frame never appeared"
        raise OzonError(msg)

    def begin_login(self, login: str) -> str:
        """Open the login form and ask Ozon to send a one-time code.

        The code is delivered out of band, so this returns as soon as Ozon has
        moved on to asking for it; ``complete_login`` finishes the job.

        Reaching that step is checked rather than assumed. Clicking through the
        form and reporting "a code was sent" regardless is how a login that Ozon
        never accepted — an address it does not know, a form that wanted a phone,
        a challenge in the way — became "waiting for a code that never arrives",
        with nothing to say why.
        """
        with self._lock:
            self._logging_in = True
            self._http = None
            try:
                channel = self._begin_login_form(login)
            except Exception:
                self._logging_in = False
                raise
            return channel

    def _begin_login_form(self, login: str) -> str:
        # Reuse a healthy context. _launch_browser checks the open page and
        # starts a browser only when none exists.
        self._launch_browser()
        self._page.goto(HOME_URL + "my/orderlist", wait_until="domcontentloaded", timeout=self._browser_ms())
        self._page.wait_for_timeout(6_000)
        self._raise_for_antibot_challenge()
        self._page.get_by_role("button", name="войти", exact=False).first.click(timeout=self._browser_ms(0.25))
        frame = self._auth_frame()
        self._page.wait_for_timeout(2_500)
        by_mail = "@" in login
        if by_mail:
            frame.get_by_text("Войти по почте", exact=False).first.click(timeout=self._browser_ms(0.15))
            self._page.wait_for_timeout(2_500)
            frame = self._auth_frame()
            frame.locator("input[type=email]").first.fill(login)
        else:
            phone_input = select_phone_input(frame)
            phone_value = normalize_phone_input(login, separate_russian_prefix=has_separate_russian_prefix(frame))
            phone_input.fill(phone_value)
        frame.get_by_role("button", name="Войти", exact=True).first.click(timeout=self._browser_ms(0.15))
        self._page.wait_for_timeout(5_000)
        self._require_code_step()
        return login_code_channel(by_mail=by_mail)

    def _require_code_step(self) -> None:
        """Prove Ozon is now asking for the code, or say what it is asking instead."""
        for _ in range(20):
            if any(
                _is_auth_frame(frame.url or "") and urlsplit(frame.url).path == "/otp-lite"
                for frame in self._page.frames
            ):
                return
            for frame in self._page.frames:
                if _is_auth_frame(frame.url or ""):
                    raise_for_phone_format_error(frame)
            self._page.wait_for_timeout(1_000)
        # The form can echo an email, phone or auth token. Keep its text out
        # of caller-visible errors instead of trying to redact every format.
        raise OzonError("Ozon did not move on to the code step; check the login form and request a new code")

    def complete_login(self, code: str) -> bool:
        """Type the one-time code and report whether the account is signed in.

        The code field can arrive ``disabled`` and updates from a React handler
        on that very input, so digits only register if the input is the event
        target: it is enabled and focused first, then real keystrokes are sent.
        """
        with self._lock:
            if not self._logging_in:
                raise OzonError("call start_login() before submitting a code")
            if not re.fullmatch(r"[0-9]{4,8}", code):
                raise OzonError("the login code must contain 4 to 8 ASCII digits")
            frame = self._auth_frame()
            frame.evaluate(
                "() => { const el = document.querySelector('input');"
                " if (el) { el.disabled = false; el.removeAttribute('disabled'); el.focus(); } }"
            )
            self._page.keyboard.type(re.sub(r"\D", "", code), delay=140)
            self._page.wait_for_timeout(1_500)
            with suppress(Exception):
                button = frame.get_by_role("button", name="Войти", exact=True).first
                if button.is_enabled(timeout=self._browser_ms(0.03)):
                    button.click(timeout=self._browser_ms(0.05))
            for _ in range(20):
                self._page.wait_for_timeout(1_000)
                if not any(_is_auth_frame(frame.url or "") for frame in self._page.frames):
                    break
            self._page.goto(HOME_URL, wait_until="domcontentloaded", timeout=self._browser_ms())
            self._page.wait_for_timeout(4_000)
            signed_in = self._browser_is_signed_in()
            if signed_in:
                # Closes the browser, which flushes the new session to the
                # profile; the next call relaunches against it.
                if get_settings().storefront != "public":
                    self.back_up_profile()
                self._http = None
            self._logging_in = not signed_in
            return signed_in

    def probe_public_browser(self) -> None:
        """Check the owned renderer with a constant expression, without reading the site."""
        if get_settings().storefront != "public":
            raise OzonError("Only public mode supports a local browser probe.")
        with self._lock:
            self._ensure_browser()
            self._page.wait_for_function("() => true", polling=50, timeout=2000).dispose()

    def signed_in_user(self) -> str | None:
        """The account id the profile currently holds, if any."""
        with self._lock:
            self._ensure_browser()
            return self._cookie_user()

    def has_backup(self) -> bool:
        return (self._backup / "Default").exists()

    # -- helpers -------------------------------------------------------------
    @staticmethod
    def is_authenticated(data: dict[str, Any]) -> bool:
        """Look for a positive signal.

        The anonymous widgets (``profileMenuAnonymous``, ``loginButton``) ship in
        the payload even for a signed-in account, so their presence proves
        nothing; a personal widget does.
        """
        blob = str(data.get("widgetStates") or {})
        return any(marker in blob for marker in ("myOrdersList", "orderList", "profileMenuUser", "userAdultModal"))

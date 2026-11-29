"""Session state and the two-step interactive login."""

from typing import Annotated

from pydantic import Field

from ozon_mcp.dependencies import run_blocking
from ozon_mcp.mcp_server import mcp
from ozon_mcp.models.session import LoginStep, RuntimeHealth, SessionStatus
from ozon_mcp.services import runtime, session


@mcp.tool()
async def runtime_health() -> RuntimeHealth:
    """Check local runtime dependencies and installed package identity. In public mode this
    can start the configured display and browser and probe the client's owned tab.
    A configured proxy is checked by opening a TCP connection without sending data.
    The probe makes no storefront navigation, authentication or upstream request.
    Use session_status() separately to observe the profile's sign-in cookie and permissions.
    """
    return await runtime.runtime_health()


@mcp.tool()
async def session_status() -> SessionStatus:
    """Start here. Reports whether the stored session still acts as the account
    and what this server is allowed to do: cart_enabled covers cart quantities
    and selection; writes_enabled also covers favorites, lists, checkout
    options, cancellations and existing-order payments; orders_enabled covers
    placing an order independently. These are the operator's permissions and
    no tool can change them — plan around them.
    When signed_in is false, every other tool raises instead of answering,
    because a signed-out session otherwise looks exactly like an empty account:
    no orders, no balances, no explanation. Recovery is start_login() +
    submit_login_code(), and backup_available=true means it will most likely
    recover by itself on the next call.
    Sign-in is observed from the profile's cookie. If the browser cannot report it,
    the call fails and sign-in is unknown. Use runtime_health() to check local dependencies.
    Call session_status() with no arguments. OZON_PUBLIC_DIAGNOSTICS=1 adds
    owned_search, a no-navigation read of the page this process already owns.
    The field is absent unless that flag is set. It does not launch, navigate,
    or read another tab.
    """
    return await run_blocking(session.session_status)


@mcp.tool()
async def start_login(
    login: Annotated[str, Field(description="The account's email or phone, as registered with Ozon.")],
) -> LoginStep:
    """Ask Ozon for a one-time login code for `login` (account email or phone).
    Use this when session_status() reports signed_in=false and the kept profile
    copy did not recover it.
    The code arrives outside this server. The result names email only when the
    email form was submitted. A phone form does not establish push, SMS or a
    call. Ask the account owner for the code they received and pass it to
    submit_login_code().
    """
    return await run_blocking(lambda: session.start_login(login))


@mcp.tool()
async def submit_login_code(
    code: Annotated[str, Field(description="The one-time code Ozon sent; digits only, as received.")],
) -> SessionStatus:
    """Finish the login with the code Ozon sent, and keep a copy of the restored
    profile so the next sign-out costs nobody a code.
    Codes expire and are single-use: if it is refused, call start_login() again.
    """
    return await run_blocking(lambda: session.submit_login_code(code))

***English** · [Русский](README.ru.md)*

# Ozon MCP

An [MCP](https://modelcontextprotocol.io/) server for one **ozon.ru buyer
account**. It reads orders, purchases, returns, the cart, favorites, wishlists,
«Подборки», product cards, catalog search, the Ozon Card balance and points —
and, when explicitly allowed, changes the cart and the lists and runs an order:
forming a checkout, placing it, paying, cancelling it item by item.

None of this has a public API. The server talks to the same internal
`composer-api` / `entrypoint-api` endpoints the site's own frontend uses, under
your authenticated session.

## Requirements

- **A Russian IP.** Ozon blocks datacenter and VPN egress.
- **A real Chromium.** Headless is detected; the image runs it under Xvfb.
- **One interactive login**, performed once against the profile directory.
- `--shm-size=1g`. Chromium crashes on Docker's default 64 MB.

## How it works

The Variti antibot blocks non-browser clients, but a browser only has to pass
the challenge once. A real Chromium starts, passes it, and hands over its
cookies and the exact client-hint header set; from then on every read and write
is a direct HTTP call through [`curl_cffi`](https://github.com/lexiforest/curl_cffi)
with Chrome's TLS fingerprint. No tool renders a page, which is why a call takes
about 0.2 s instead of 15. The browser stays only to own the profile, refresh
the session, and serve as the fallback for one reading — the delivery estimate.

The session lives in a **persistent Chromium profile**, not a cookie snapshot.
OzonID, the auth realm guarding checkout, keeps its state outside cookies and
localStorage, so a Playwright `storage_state` snapshot silently loses it and
checkout falls back to a login prompt. A profile directory keeps everything, so
one login stays valid and the server runs unattended.

Playwright's sync API cannot run inside a live event loop, and its objects
belong to the thread that created them, so tool calls are dispatched to a single
worker thread. They are therefore serialised, and a slow one — a bootstrap, a
login — makes the others wait.

## Tools

**Orders and returns**

| Tool | |
|---|---|
| `list_orders` | Orders (active / archive / all), each with its `order_number`, status, state, pickup point, slot, what is owed on collection and per-item payment state; optionally within an ISO date range |
| `order_products` | Items of one order: sku, title, price paid, variant, seller, and each item's parcel status |
| `purchases` | Everything ever **ordered**, as product tiles; with a query, Ozon's own search over the whole history |
| `bought_items` | What was actually received: the purchase list matched against the orders, with the coverage of the scan |
| `list_returns` | Returns: number, date, status, amount, the products going back |

**Catalog**

| Tool | |
|---|---|
| `search` | Storefront search by text and/or category slug, with sort, facet filters and a depth `limit` |
| `get_search_filters` | Facets available for a query, and the values `search` takes |
| `product_details` | Card: price, variants (each with its own sku), characteristics, photos; description and reviews on request |
| `get_reviews` | Rating, review count, the breakdown per star, and reviews to any depth (`sort="worst"` for the complaints) |
| `get_description` | Description text plus the images embedded in it |
| `delivery_estimate` | When a product would arrive, to which address, from which warehouse |
| `find_cheaper` | The cheapest lots of the same thing: Ozon's own other-seller offers plus a price-sorted search |

**Cart**

| Tool | |
|---|---|
| `get_cart` | The whole cart: items, quantities, ticks, group headings, and the size Ozon declares |
| `set_cart_quantity` | Set the exact quantity. 0 removes the item. |
| `select_cart_items` | Tick what makes up the order — `only` / `add` / `remove` / `all` / `none` |

**Favorites and wishlists**

| Tool | |
|---|---|
| `list_favorites` | Favorites as product tiles |
| `set_favorite` | Add or remove |
| `get_lists` | Wishlists with their ids and sizes; with a sku, whether each holds it |
| `create_list` / `delete_list` | Make a wishlist, or delete one |
| `set_list_membership` | Put a product in a wishlist or take it out |
| `check_favorite_price_drops` | Price changes since the previous call |

**«Подборки»**

| Tool | |
|---|---|
| `list_selections` | Selections with size, status, ids and the share link |
| `get_selection` | One selection in full, including description and visibility |
| `selection_products` | What it holds: sku, title, price, card link |
| `create_selection` | Create one around a product; private by default |
| `add_to_selection` | Add products, keeping the ones already in it |
| `remove_from_selection` | Take products out, keeping the rest |
| `set_selection_items` | Replace the whole list of products |
| `edit_selection` | Rename it, replace its description |
| `set_selection_public` | Publish to the public profile, or unpublish |
| `delete_selection` | Delete it; the products stay |

**Checkout**

| Tool | |
|---|---|
| `get_checkout` | The order being formed: payment methods, pay-on-delivery, destinations, pickup points, shipments, points, totals |
| `configure_checkout` | Set payment, points, pay-on-delivery and pickup point in one call |
| `place_order` | **Spends money.** Submit, waiting until the order exists |
| `pay_order` | Charge an order left unpaid, and report what is left to do |
| `list_cancel_reasons` | Reasons Ozon accepts for cancelling |
| `cancel_order` | Cancel an order, or named items of it, returning them to the cart |

**Session and money**

| Tool | |
|---|---|
| `runtime_health` | Public browser/display responsiveness, configured proxy TCP reachability and installed Git revision |
| `session_status` | Whether the session acts as the account, and which gates are open |
| `start_login` / `submit_login_code` | Restore a dead session with a one-time code |
| `get_finances` | Ozon Card balance and total points |
| `get_points` | Points by type, burning points, per-store seller bonuses |

Changing the account is off by default. `OZON_ENABLE_CART=1` allows only cart
quantity and selection changes. For cart-only access, use:

```dotenv
OZON_ENABLE_CART=1
OZON_ENABLE_WRITES=0
OZON_ENABLE_ORDERS=0
```

`OZON_ENABLE_WRITES=1` remains the broad permission: it allows the cart,
favorites, lists, selections, checkout configuration, cancellations and **payments
for existing orders**. `OZON_ENABLE_ORDERS=1` independently allows `place_order`,
which can spend money immediately. `session_status` reports the effective
`cart_enabled` permission alongside `writes_enabled` and `orders_enabled`.
Reading and pricing a checkout with `get_checkout` remains available with all
flags off; changing its options requires the broad write permission.

## What a caller needs to know

Some of Ozon's behaviour does not follow from a tool's name.

**Pass the total you want.** If the cart already holds one unit,
`set_cart_quantity(sku, 1)` skips the write. The tool reads the cart again
after each write. `ok=true` means the quantity matched at the time of the
check. For `ok=false`, `detail` explains the refusal or reports the observed
quantity. If `detail` says the outcome is unknown, check `get_cart` before
retrying.

An add can take effect late. If the outcome is unknown and the SKU is absent,
`set_cart_quantity` blocks retries in the same local profile for up to 120
seconds from the add, even for zero. A blocked retry reports how long to wait
in `detail`. It does not restart the timer. The tool can act sooner if it sees
the SKU. Otherwise it must read the full cart again after the wait.

If the add completes and the full cart still lacks the SKU, you can retry
immediately. The product may be out of stock or not orderable. For apparel,
use the variant SKU for the chosen size from `product_details`.

**The cart ticks are the order.** `get_checkout` reports nothing orderable until
something is ticked, and it orders exactly what is ticked — so "buy these two"
is `select_cart_items(skus, mode="only")`, whatever else the cart holds. Ozon's
checkout is a snapshot of those ticks taken when checkout is entered, and only an
entry replaces it: unticking an item afterwards changes the cart and not the
order. `get_checkout` and `place_order` therefore enter checkout before reading,
which keeps the options already chosen.

**Two money figures, never interchangeable.** `totals.total` is what Ozon charges
today; `totals.order_total` is what the order costs. On a pay-on-delivery order
today's charge is 0 ₽, so `order_total` is the figure to quote to a person.

Before placing an order, show the user `totals.order_total` and `selected_items`
(SKU to quantity). Pass both back as `place_order(confirm_total=..., confirm_items=...)`.
The server compares them against a fresh checkout and rejects a changed amount or
selection. A zero charge today cannot confirm a deferred order's full cost.

If an order submission times out or returns an unrecognised response, check the
orders list before trying again. A lost response does not prove that the order
failed. Other POST mutations also require reading back account state before retrying.

**An order row has no total.** Ozon prints none on the order list, so a row
carries `amount_due_at_pickup` («К оплате при получении») and, per item, that
item's price and `paid`. The sum owed on collection is not any item's price, and
`paid` is `null` when Ozon says nothing — which is not unpaid.

**«Текущие заказы» is not a list of current orders.** Ozon keeps the recently
received and cancelled ones on that page. `scope="active"` leaves them out;
`state` says which of the three a row is.

**Pay-on-delivery is not all-or-nothing.** Ozon defers payment per shipment, so
an order can be part deferred and part prepaid — an imported item usually has to
be paid up front. `pay_after_receipt.scope` is `full`, `partial` or `none`; on a
partial order `pay_now_items` and `pay_on_receipt_items` name the lines on each
side, as Ozon splits them.

**«Купленные товары» is a list of products, not of outcomes.** It holds
everything ever ordered — including what was refused at the pickup point — and
states no order, no date and no status; its price is today's catalogue price, not
what was paid. On the account this was built against, 17 of 29 items matching one
query had been ordered and never taken home. The outcome lives in the orders: an
order is delivered in parcels with separate fates, so `order_products` reports
`shipment_status` and `received` per item, and `bought_items` matches the
list against the orders to fill them in, and its answer states how far it looked:
each order costs a request, so a bounded scan is partial and says so —
`unresolved` is "never seen in the orders scanned", `provisional` is "seen only
as cancelled, an older order may have been received".

**An order's dates are status dates.** The archive prints only «Получен 11
августа» / «Отменён 12 февраля 2021», so a date range filters on when an order
was received or cancelled — an order placed on 30 June and received on 2 July
lands in July. The archive is a newest-first cursor, so a window is walked down
to: the cost is the depth, not the width. A recent fortnight comes back in half a
second; a month two years back takes tens of seconds.

**A rating is a number Ozon states.** `product_details` carries `rating`,
`reviews_count` and `questions_count`; `get_reviews` adds the per-star breakdown
and walks pages to the depth asked for, reporting `count` (the product's total)
beside `fetched` (what came back) — they are different numbers. Ozon offers no
filter by star, so the one-star reviews are reached with `sort="worst"` and
depth. A card's reviews cover its variants, so each review names the size or
colour it is about, and «Достоинства» / «Недостатки» stay apart from the comment.

**Three prices, and only one of them is charged.** A card states `price` («С
банками» — what the account pays), `price_regular` («С другими банками») and
`price_old` (struck through). Comparing lots on anything but the first calls a
lot cheaper than it is, so `search(sort="cheap")` and `find_cheaper` rank on it.

**Ozon's text search is literal.** A lot whose own title omits the brand is not
returned for a query that includes it — and when nothing matches exactly Ozon
fills the page with "you might also like", which is dropped rather than passed
off as results. So search the model, not brand-plus-model, and confirm what a lot
is with `product_details`: a tile's title is the seller's wording and may name no
model at all. `limit` is depth — pages are walked until it is met, because the
cheapest lot is regularly not on the first one.

**Wishlists and «Подборки» are different things.** A wishlist has a numeric id
and holds anything. A selection has a uuid, a cover, a description and a
visibility; its products come from favorites only, and publishing puts it on the
account owner's public profile after review. Its products are a separate read —
the list states a count — and Ozon has no "add" of its own: the form submits the
whole list, which is what `add_to_selection` / `remove_from_selection` do around
the current contents.

**Cancelling works line by line.** `cancel_order(order, skus=[...])` drops those
items and leaves the rest of the order standing, in as many passes as it has
items.

**A card charge finishes on Ozon's bank domain**, which signs the account in to
the bank. `pay_order` drives the payment to that point and reports what remains:
the amount, how much to top the card up by, and the page to finish at.
Pay-on-delivery avoids the whole thing.

**Errors carry a code as well as a sentence** — `[rate_limited]`,
`[session_expired]`, `[writes_disabled]`, `[orders_disabled]`,
`[total_mismatch]`, `[upstream_unavailable]`. Branch on the code; the sentence is
written to be relayed to a person. A failure never arrives as an empty result: a
502 or a timeout raises, because "no orders" and "Ozon did not answer" are
different answers.

## Configuration

| Variable | Default | |
|---|---|---|
| `OZON_PROFILE_DIR` | `/data/profile` | Persistent Chromium profile holding the session |
| `OZON_PROFILE_BACKUP` | `/data/profile.backup` | Copy of a known-good profile, restored on a sign-out |
| `OZON_STATE_PATH` | `/data/state.json` | Legacy cookie snapshot, imported once to seed a new profile |
| `OZON_BROWSER_CHANNEL` | unset | `chrome` selects installed stable Chrome; unset keeps Playwright's Chromium |
| `OZON_DISPLAY` | `inherited` | Display for the shared public browser. `inherited` uses `DISPLAY`. `private` starts an authenticated, local-only Xvfb screen and requires `Xvfb` on PATH |
| `OZON_STOREFRONT` | `composer` | `public` reads schema.org plus inspected visible product widgets on the owned browser. It is not a composer fallback |
| `OZON_PROXY_URL` | unset | Explicit proxy for the browser and HTTP client. Unset is direct; environment proxies are not used |
| `OZON_PROXY_REMOTE_DNS` | `0` | With `OZON_PROXY_URL`, resolve names at the proxy and exclude only the proxy host |
| `OZON_IMPERSONATE` | `chrome124` | curl_cffi TLS-impersonation profile |
| `OZON_ENABLE_CART` | `0` | Allow only cart quantity and selection changes |
| `OZON_ENABLE_WRITES` | `0` | Allow broad writes: cart, favorites, lists, selections, checkout options, cancellations and existing-order payments |
| `OZON_ENABLE_ORDERS` | `0` | Allow `place_order` — spends money |
| `OZON_MONITOR_STORE` | `/data/price_history.json` | Favorites price-history file |
| `OZON_REQUEST_TIMEOUT` | `30` | Seconds for one HTTP call |
| `OZON_REQUEST_ATTEMPTS` | `3` | Attempts for GET/HEAD reads; POST requests are attempted once |
| `OZON_RETRY_BACKOFF_SECONDS` | `1` | Base wait between attempts, doubled and jittered |
| `OZON_RETRY_CAP_SECONDS` | `20` | Longest wait, including a `Retry-After` Ozon asks for |
| `OZON_BROWSER_TIMEOUT` | `60` | Seconds for a browser navigation or a login step |
| `OZON_PUBLIC_READ_TIMEOUT` | `20` | Shared seconds for one public read: navigation, tile readiness, and the snapshot. Keep it shorter than the MCP client deadline |
| `OZON_PUBLIC_DIAGNOSTICS` | off | `1` adds `owned_search` to `session_status()`. The probe does not launch or navigate. `session_status()` takes no new arguments |
| `OZON_SHUTDOWN_TIMEOUT` | `5` | Seconds to wait for session close. A timeout does not delete profile locks |
| `OZON_SUPERVISOR_REQUEST_TIMEOUT` | `120` | Maximum seconds a dispatched request can go unanswered under the stdio supervisor. Increase for intentionally long operations. |
| `OZON_IDLE_SECONDS` | `600` | Release an idle supervised stdio child. The host pipe stays open and the next request starts a child. |
| `OZON_TRANSPORT` | `stdio` | `stdio` (client spawns the process), `http` (streamable HTTP at `/mcp`) or `sse` (deprecated, `/sse`) |
| `OZON_HOST` / `OZON_PORT` | `127.0.0.1` / `8084` | Bind for the HTTP transports; the same port serves `/metrics` |
| `OZON_AUTH_TOKEN` | unset | Required for HTTP/SSE: at least 32 printable non-space characters; send as `Authorization: Bearer <token>` |
| `OZON_ALLOWED_HOSTS` | `["127.0.0.1:*","localhost:*","[::1]:*"]` | Nonempty Host allowlist; `host:*` allows any port on that host; wildcard hosts are rejected |
| `OZON_ALLOWED_ORIGINS` | `["http://127.0.0.1:*","http://localhost:*","http://[::1]:*"]` | Allowed browser origins; checked when Origin is present; `[]` denies all Origin-bearing requests |

See `env.example`.

Search uses the composer JSON API. A 3xx response is reported and not followed; the public HTML search page is not scraped as a fallback. A signed-in order list does not show that search succeeded. Composer-mode Chrome uses the process `DISPLAY`. Profile backup, sleep/resume, and SIGTERM on a deployed process were not retested here.

With `OZON_DISPLAY=private`, clients that share a profile also share the owner's screen. The screen closes when the owner exits. In inherited mode, an unreachable display produces a launch error. The owner saves the latest startup error for each profile in a mode-0600 `.log` file beside its `.sock` file in `/tmp/ozon-mcp-$(id -u)/`.

See the [reliability review and deployment checklist](docs/reliability-review.md) for failure diagnostics and the install procedure.

## Running

### Stdio hosts without reconnection

Use `ozon-mcp-supervised` or `python -m ozon_mcp.stdio_supervisor` with
`OZON_TRANSPORT=stdio`. The supervisor keeps the host's pipes open when the
Python server exits or a request times out. The next request starts a child.
The supervisor restores MCP initialization before forwarding it. Interrupted requests receive
JSON-RPC error `-32001`. Tool calls are never replayed, because a write may
have completed before its reply was lost.

Set `OZON_SUPERVISOR_LOG` to choose the log file. In a virtual environment,
the default is `logs/stdio-supervisor.log` beside the virtual environment.
Child stderr and restart exit statuses go to that file. Stdout contains only
JSON-RPC. Closing host stdin or sending SIGTERM or SIGINT stops the supervisor
and its child. The shared browser owner retains its independent lease lifetime.
Keep `ozon-mcp` or `python -m ozon_mcp` for HTTP and SSE.

For an existing Python launcher that sets deployment environment variables,
keep those assignments and replace `from ozon_mcp.__main__ import main` with
`from ozon_mcp.stdio_supervisor import main`. Keep its path and arguments.
Installing a package can overwrite console scripts, so back up and restore
custom launchers during upgrades. Replacing an executable cannot revive a
host connection that already closed. That host must create a new MCP client.

To check a deployed public launcher with CART=1, WRITES=0, and ORDERS=0,
run from this checkout:

```bash
python -m scripts.verify_resilient_stdio --check-only /path/to/supervised-launcher
```

The check lists tools, probes local dependencies and reports session permission flags.
It can start the configured public browser. It sends no storefront requests.
Exercise process crashes on disposable profiles with
`uv run pytest tests/server/test_stdio_browser_crashes.py --no-cov`.

```bash
docker build -t ozon-mcp .

# stdio: the client attaches to the container's stdin/stdout
docker run -i --rm --shm-size=1g -v /opt/ozon-mcp:/data ozon-mcp

# http: long-lived service on :8084 (/mcp + /metrics)
# Generate once, store securely, and configure the same token in your MCP client.
export OZON_AUTH_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
docker run -d --name ozon-mcp --shm-size=1g -v /opt/ozon-mcp:/data \
  -e OZON_TRANSPORT=http -e OZON_HOST=0.0.0.0 -e OZON_AUTH_TOKEN \
  -p 127.0.0.1:8084:8084 ozon-mcp
```

`/data` has to be a bind mount. It holds the profile, and Ozon rotates the
session constantly: cookies rotated over HTTP are pushed back into the profile so
the refresh chain survives a restart. On an ephemeral directory the login is lost
on every container recreation.

> **The profile is a credential.** It grants full access to the account —
> orders, addresses, card balance, checkout. Never commit it; back it up
> encrypted.

The server restricts profile and backup directories to `0700` and regular files
to `0600` before browser startup and after closing it. Existing legacy cookie
snapshots receive `0600` too. Keep the mounted data directory private.

Locally, with [uv](https://docs.astral.sh/uv/):

```bash
uv sync
uv run playwright install --with-deps chromium
uv run python -m ozon_mcp   # needs a display or Xvfb
```

Under `http` and `sse` the same port serves Prometheus metrics at `/metrics`: upstream
request outcomes and latency, antibot re-challenges, session bootstraps, browser
state.

HTTP/SSE require `Authorization: Bearer <OZON_AUTH_TOKEN>` on every request,
including `/metrics` and SSE message POSTs. `stdio` requires no HTTP token.
For remote access, use HTTPS, set `OZON_ALLOWED_HOSTS` to the public hostname
(for example `["mcp.example.com"]`), and add the client's browser origin to
`OZON_ALLOWED_ORIGINS` if it sends one. Keep the upstream port private behind
the TLS proxy. Missing tokens or an empty Host allowlist prevent HTTP/SSE startup.

## Session lifetime

A signed-out session looks exactly like an empty account — no orders, no
balances, no explanation — so every tool raises instead of answering,
`session_status` reports the state, and `start_login` / `submit_login_code`
restore it with a one-time code that only the account owner receives.

A profile known to be signed in is copied, and a sign-out is recovered from
that copy automatically, so in most cases nobody is asked for a code.

## Several agents at once

Multiple clients can connect over the HTTP transports, and each gets its own MCP session. They
share one Ozon account and one worker thread, which has two consequences.

Calls are serialised: a second agent waits out the first, including a
13-second browser bootstrap.

More importantly, **the account state is shared**. Cart ticks live on Ozon's
side, not in the MCP session, so two agents composing orders at once overwrite
each other's selection. `place_order` checks the confirmed full total and
SKU quantities against the fresh checkout before submission, but Ozon can still
change account state outside this server. Keep one writer per account.

Every client with the HTTP bearer token shares access to the same account.

## Limitations

- Only saved addresses can be chosen. `configure_checkout` switches between the
  points in the account's address book; adding one from the map is not
  implemented.
- A selection's cover cannot be uploaded; that is a multipart upload and is not
  covered.
- Per-shipment destinations are handled but unverified against a live order Ozon
  actually split across addresses.
- `pay_order` cannot complete a card charge: that happens on Ozon's bank domain
  and needs banking credentials this server does not hold.
- Placing an order spends real money, and is gated separately from every other
  write.

## Development

```bash
make check-all   # ruff format --check, ruff check, ty, pytest with a coverage gate
```

`ty` runs with `all = "error"`, ruff with `select = ["ALL"]` and a curated ignore
list. Tests mirror `src/`; the service layer is driven through a stand-in for
`get_session()` and the transport through a stand-in for the HTTP session, so
nothing in the suite touches the network.

## Disclaimer

Scraping a personal account is against Ozon's Terms of Service. This project is
for personal, low-volume use, and you are responsible for how you use it.

## License

[MIT](LICENSE)


### Public storefront and account operations

With `OZON_STOREFRONT=public`, search reads one rendered public page. Eligible
brand/category redirects are accepted only with the known grid or an explicit
empty-result declaration. A short document settle precedes the snapshot;
structural probes run only on failure, for at most one second, outside the
snapshot reserve. Missing or ambiguous tiles are a read failure, not an empty
catalog. Diagnostics contain title classifications and query key names only.

`cheap` and `expensive` preserve site relevance during navigation, then order
the returned tiles by their displayed price. They do **not** claim the cheapest
products across the entire site. Public product cards can include pack weight,
nutrition and a unique visible seller. Explicit protein per 100 g takes priority;
calculation requires explicit per-serving protein **and** serving grams. The
string records its basis. Pack weight divided by serving count is never used.
Public search returns each tile's delivery badge in `delivery`, for example
«Завтра» or «19 ноября». Both `product_details` and `delivery_estimate` read
`delivery` and `address` from the same product page. The date can appear
under «В корзину» or «В корзине» a few seconds after the button loads.
The address is the courier address or pickup point shown in the destination
bar, including any truncation. Missing or conflicting values are null.

Public catalog mode still supports the connector's existing account operations.
They use same-origin requests in the owned authenticated browser, after ensuring
a healthy HTTPS Ozon document. A cold `about:blank` page is navigated to the
public home first. There is no header-harvesting order-list request, curl
impersonation, profile restore/seed, or cookie transfer in this mode. Browser
redirects are rejected without following or inspecting their destinations.
Commands are not automatically replayed after an uncertain result. Public mode
requires an existing browser profile. On Linux, public MCP processes share one
browser owner for that profile. Each client leases a separate tab and closes
only that tab when it exits. A killed client loses its lease, so the owner also
closes its tab. The owner closes Chrome after 30 seconds with no clients.

The owner holds a cross-process lock for its entire lifetime. It removes a
Chromium Singleton lock only when the recorded local PID is dead. A live or
unrecognized owner is reported without changing its lock. Clients with different
browser or proxy settings cannot share an owner. The local control socket is
private to the current OS user, and Chrome's debugging endpoint binds to loopback.
The existing profile retains the login. No cookie import or profile copy is used.

To verify an installed public runtime with CART=1, WRITES=0, and ORDERS=0:

```bash
uv run python scripts/verify_parallel_stdio.py /path/to/venv/bin/ozon-mcp --product 507239415
```

The script reads status and price from concurrent clients, kills one of its own
clients, checks the survivor, and starts a replacement. It performs no account
writes. Pass a SKU or canonical product URL after resolving any public short link.

The composer mode's existing transport remains separate, with redirects refused
and explicit proxy / `NO_PROXY` control.

Cart mutation is still gated by `OZON_ENABLE_CART`. Checkout configuration and
order/payment actions retain their separate guards. A read-only `get_checkout`
refreshes the quote from the selected cart lines; it does not place or pay for
an order. An upstream refusal is a failure, never a quote inferred from a card.

`scripts/purchase_review.py` provides a narrowly scoped verification routine for
SKU 185618681. Its caller supplies MCP `tools/call` and a durable private
snapshot writer. It requires a complete declared cart, known quantities and
selection, and CART=1 / WRITES=0 / ORDERS=0. It requests one item, reads the
quote, then restores the original quantity/selection and verifies equality.
It never calls checkout configuration, ordering, payment, or cancellation.
Use it only with exclusive ownership of the diagnostic browser profile.

The regression suite includes real offline Chromium fixtures with blocked
network and temporary empty contexts. To run all checks:

```bash
uv sync --frozen
uv run playwright install chromium
uv run ruff format --check src tests scripts
uv run ruff check --no-fix src tests scripts
uv run ty check
uv run pytest
```

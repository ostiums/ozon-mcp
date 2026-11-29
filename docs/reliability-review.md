# Why the Ozon connector repeatedly became unavailable

A single tool call depends on a host pipe, a server worker, a browser owner, a display, and a route to Ozon. The November incidents broke different links in that chain. Each time, another link still looked healthy. Listing tools, finding a Chromium PID, opening a proxy connection and reading a sign-in cookie each answer a different question.

## Findings and changes

### 1. The host connection outlived the server

In November the host retained a dead stdio connection until the connector was re-added. The deployment log records a deliberate child kill and successful reinitialization during verification. No exit status or traceback survived for the original Nov 15 failure. PR #9 put a supervisor between the host pipe and the replaceable child. [PR #9](https://github.com/ostiums/ozon-mcp/pull/9)

The supervisor still waited indefinitely for an ordinary request if the child stayed alive. The browser worker runs Playwright calls serially. One blocked call can stop account and storefront work while the MCP event loop continues answering other requests. A disposable child reproduced that exact distinction.

The supervisor now enforces a deadline per dispatched request from a separate process. On expiry the host receives JSON-RPC `-32001` on the same pipe. The error distinguishes queued work that never reached the child from dispatched work whose outcome is unknown. A fresh request starts a replacement and restores MCP initialization. Dispatched tool calls are never replayed. Server-originated request IDs belong to one child generation, so a late reply cannot reach its replacement.

`OZON_SUPERVISOR_REQUEST_TIMEOUT` defaults to 120 seconds. Public page reads also have their own shorter budget. Allow enough time at the host to receive the supervisor's response.

### 2. An open pipe or socket was treated as active work

Before PR #7, competing MCP processes could launch Chrome against one profile. A failed launch leaked a Playwright manager and the next attempt produced the misleading sync-API error. A shared profile owner and per-client tab leases fixed that collision. Earlier, closing the browser during a manual login check had interrupted the user. [PR #7](https://github.com/ostiums/ozon-mcp/pull/7) · [PR #4](https://github.com/ostiums/ozon-mcp/pull/4)

This review found two supervisors with different live host-daemon parents and open input pipes. Age could not establish which host still wanted its connection. Previously, even a pipe that sent no requests started a worker. An idle worker could keep its tab lease indefinitely.

The supervisor now starts a child on demand and retires it after `OZON_IDLE_SECONDS` of inactivity (default 600), keeping the host pipe open. Outstanding requests prevent retirement. Both startup configuration and incomplete tab handshakes have deadlines. A launcher suspended while sending configuration cannot leave the profile locked behind an owner waiting for more bytes. After the final lease closes, a healthy owner normally exits after 30 seconds. Host pings count as activity. An in-memory interaction such as a pending login ends when the child retires.

### 3. PID existence was mistaken for browser progress

Stopping the owner in a disposable profile made new joins time out, yet a previously attached tab could still execute JavaScript. Stopping Chrome instead left its PID and the owner's socket present while browser work stopped. An exited child awaiting reaping also passed a simple PID-existence check. PR #10 already detected a dead Chrome between calls using a Linux pidfd. [PR #10](https://github.com/ostiums/ozon-mcp/pull/10)

A join now has one elapsed deadline and reports `[profile_owner_timeout]`. An owner-side watchdog measures progress independently of Playwright. It can retire its own verified browser and driver after a sustained stall once all granted clients have disconnected. It uses the configured browser launch timeout, with a five-second minimum, to bound a stall. A cold-start regression delayed two individually healthy stages. The owner now marks progress after each stage and records the stalled stage in its log. The joining client still has one overall deadline. Tests stopped the driver before Chrome's debugging endpoint existed, stopped it after launch, and stopped Chrome itself. An established peer stayed protected. Once clients disconnected, a replacement browser could serve the profile.

On Linux, a signaled pidfd identifies a local exited lock owner even before it is reaped. The previously reported dead PID was absent at inspection. The configured profile lock then belonged to a different, live local process. Live, foreign and unreadable locks remain protected.

### 4. The display and the deployed code were implicit dependencies

The production launcher assigned a transient desktop to headed Chrome. When the X server disappeared, Chrome reported `Missing X server or $DISPLAY`. The client received a generic first line. Later, the platform reassigned the same display number. PR #10 added an authenticated, owner-scoped Xvfb with `OZON_DISPLAY=private`, plus a bounded, credential-redacted launch error for both the client and the private owner log. This review also tested killing a running private Xvfb and recovering on the same public session. Inherited mode retains its configured display. Automatic fallback would silently move an interactive login to an unseen desktop. [PR #10](https://github.com/ostiums/ozon-mcp/pull/10)

At inspection the installed package matched PR #9. Both versions reported 1.5.0. Reinstalling a package can also regenerate the deployment's custom console script with the stock unsupervised entry point. The health tool now reports the installed Git commit when recorded. The deployment procedure preserves the supervisor wrapper separately.

### 5. Upstream failures lost their distinguishing evidence

The Nov 7 diagnostic checked browser revisions and linked libraries. A redirect and a network error page did not identify the failing hop. An earlier cart HTTP 403 was reported and was not reproduced on Nov 28. PR #5 introduced the rendered public storefront. The composer search route's 302 remained an upstream refusal. PR #6 fixed cold public account bootstrap and page readiness. PRs #1 and #3 established authorization and cart-only boundaries. [PR #5](https://github.com/ostiums/ozon-mcp/pull/5) · [PR #6](https://github.com/ostiums/ozon-mcp/pull/6) · [PR #1](https://github.com/ostiums/ozon-mcp/pull/1) · [PR #3](https://github.com/ostiums/ozon-mcp/pull/3)

A real Chromium read of a loopback HTTP 403 previously waited for result tiles and reported a readiness timeout. Public reads now surface the main-document HTTP error before parsing. Recognized Chromium network errors such as `ERR_PROXY_CONNECTION_FAILED` reach the caller without URLs or credentials. A fresh read can succeed on the same browser after the proxy returns.

`runtime_health` checks whether the public session's owned tab responds and whether the configured proxy accepts TCP. It may start the configured browser and display. The TCP probe sends no application data. The composer browser probe is skipped to avoid a startup visit to the site. A browser timeout can mean the session worker is busy or wedged. Concurrent health calls share an outstanding check. The browser probe returns within 25 seconds and the proxy probe within two. A blocked system DNS lookup can continue in one background thread. In a disposable browser, a cookie from an unrelated origin with the same name previously counted as signed in. The composer bootstrap also copied cookies from the entire profile into the Ozon HTTP jar. The sign-in lookup is now scoped to the storefront, and the composer client imports only applicable Ozon cookies. `session_status` reports the permission flags separately. Neither probe tests upstream authorization.

### 6. Tests covered individual components better than their failure boundaries

Earlier parser, authorization and browser-deadline tests could pass even when a frozen worker or half-open lease prevented new work. This review exercised stopped processes as well as exited ones, a single pipe across server generations, loss of a running Xvfb, and successive reads as a local proxy returned. No live account was used.

Historical evidence also included `ozon-runtime-diagnostic-20261107.md`, the `codex-ozon-mcp-always` and `codex-ozon-resilient` incident reports, the Nov 29 display reproduction, and read-only inspection of supervisor logs, deployment backups and process relationships. The prior multi-repository audit concerned earlier snapshots. [Changelog](../CHANGELOG.md)

## Installation and host handoff

Use a stable deployment launcher outside `venv/bin`. For an existing installation, first copy the current custom launcher there with mode 0700. Preserve its venv shebang, deployment settings and `from ozon_mcp.stdio_supervisor import main`. Use this assignment in place of the hardcoded desktop number.

```python
os.environ["OZON_DISPLAY"] = "private"
```

Install the reviewed merge commit with the existing venv interpreter. `RUNTIME` is the deployment directory and `MERGE_SHA` is the full release commit. This update uses the existing installed dependencies.

```sh
uv pip install --python "$RUNTIME/venv/bin/python" --no-deps --reinstall-package ozon-mcp \
  "ozon-mcp @ git+https://github.com/ostiums/ozon-mcp.git@$MERGE_SHA"
```

Point the host at the stable launcher and reconnect once during rollout. If the host command path must stay fixed, restore the preserved custom launcher atomically at that path after installing. A host already holding a closed pipe must open a new one. An existing Python process continues to execute its loaded version until replaced. Coordinate the configuration switch across clients sharing the profile. If a client still holds the older owner with inherited display settings, let that client close its lease and the old owner retire before testing the new configuration. Leave other host sessions and live profile locks alone.

## Installed verification

1. Confirm the host runs the preserved supervisor wrapper and `command -v Xvfb` succeeds in its environment. Keep `OZON_ENABLE_CART=1`, `OZON_ENABLE_WRITES=0`, `OZON_ENABLE_ORDERS=0` and the existing public storefront, Chrome channel, profile and proxy settings.
2. From the checkout at the installed commit, use the deployment interpreter to run the read-only smoke check. Supply the exact launcher configured in the host.

   ```sh
   "$RUNTIME/venv/bin/python" -m scripts.verify_resilient_stdio --check-only "$LAUNCHER"
   ```

3. Compare the reported Git commit with the full merge SHA. Confirm the public owned tab responds on the private display, the configured proxy accepts TCP and the permission flags match the launcher. Check the reported cookie sign-in state against the expected profile. A failed browser check leaves sign-in unknown. This check makes no storefront request. For this deployment, expect `display_mode=private`, `browser_display=ready`, `proxy_tcp=reachable` and `upstream=not_tested`.
4. In the actual host connection, call `tools/list`, then `runtime_health` and `session_status`. The launcher smoke creates its own connection, so only this last check verifies that the host reopened the intended command. Reserve forced-exit tests for a disposable profile and supervisor. Never remove a live lock to make an installation pass.

The supervisor records restarts, timeout reasons and child exit statuses in `OZON_SUPERVISOR_LOG` (by default `logs/stdio-supervisor.log` beside the venv). A launch failure also leaves a credential-redacted per-profile `.log` beside the Unix socket in `/tmp/ozon-mcp-<uid>/`. Compare the log time with the failed request. A file from a previous failed launch can still be present after recovery.

## Remaining limits

- Process recovery requires the supervised stdio launcher. Bare stdio and HTTP/SSE have per-operation budgets, but a wedged native worker or a kernel I/O stall can require service-manager intervention. A supervisor cannot recreate its own lost host pipe.
- A live or suspended process could still have a functioning client. A second client cannot safely evict it on a join timeout. A watchdog cannot run while its own process is suspended. A simultaneous loss of the owner and a frozen driver, or an uninterruptible OS process, may still require operator cleanup. Verify ownership before taking action.
- Proxy TCP reachability cannot establish DNS resolution at the proxy, authentication, TLS negotiation, egress availability, or Ozon authorization. An upstream 302, 403, rate limit, login requirement or changed page remains a possible failure. Restore the dependency or resolve the upstream condition before issuing another read. A write interrupted after dispatch requires checking its outcome.
- The deployment log does not contain the original November child exit. Local fault tests establish behavior under controlled failures. They cannot reconstruct an unrecorded event or predict the site's availability.

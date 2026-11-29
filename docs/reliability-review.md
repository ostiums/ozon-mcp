# Why the Ozon connector repeatedly became unavailable

A tool call depends on a host pipe, a server worker, a browser owner, a display, and a route to Ozon. Each can fail while the preceding layer continues to answer. In the November incidents, the same visible symptom, a tool that stopped answering, had different causes. Counting running processes, listing tools, and reading a sign-in cookie each test a different part of this chain.

## Findings and changes

### The host holds the transport longer than the server lives

After a server exit, the host retained the dead stdio connection. Restarting elsewhere could not reconnect that pipe. The Nov 16 incident report had no exit status or traceback for the original failure. Its controlled reproduction showed that the same host connection could survive a child crash with the supervisor from PR #9. The supervisor log records the deliberate child kill and successful reinitialization. It does not establish what killed the original service. [PR #9](https://github.com/ostiums/ozon-mcp/pull/9)

The original supervisor detected exit and timed out initialization. It had no deadline for an ordinary unanswered request. A disposable child accepted a request and continued running without answering it. Previously the supervisor retained that request indefinitely. The supervised launcher now bounds outstanding work, reports interrupted requests on the original connection and can start a replacement child. A dispatched request may already have committed. On the same pipe the host receives JSON-RPC error `-32001` with the restart reason. The error distinguishes queued work that never reached the child from a dispatched request with unknown outcome. On the next request the supervisor replays initialization, including the initialized notification when appropriate, before forwarding fresh work. It never replays a dispatched tool call. Late replies to the old child cannot be delivered to a new child that reused its request ID.

The deployed worker serializes browser operations on the thread that owns Playwright. A native call stuck on that thread can block later callers, even while the MCP event loop answers discovery. Cancelling the waiting coroutine cannot interrupt the underlying thread. The supervisor enforces the deadline from a separate process.

The outer request deadline, `OZON_SUPERVISOR_REQUEST_TIMEOUT`, defaults to 120 seconds. Public page reads have their own shorter stage budget. A host with a shorter deadline can abandon an individual response before the supervisor detects the stall. Legitimate long workflows need a matching host and supervisor budget.

### Open file descriptors outlive useful work

One profile can legitimately serve several MCP processes. Before PR #7, an in-process lock could not prevent two processes from launching Chrome against the same profile. A failed second launch also left a Playwright manager on the worker, explaining the sync-API error on the next attempt. PR #7 introduced a profile owner, per-client tab leases and cleanup on partial launch. The earlier login-flow fix addressed premature closure during a manual check. [PR #7](https://github.com/ostiums/ozon-mcp/pull/7) · [PR #4](https://github.com/ostiums/ozon-mcp/pull/4)

During this review, two supervisors had different live host-daemon parents and open input pipes. Age alone could not identify an abandoned session. The old supervisor started a child even on a pipe that had sent no request. An initialized but idle worker could retain a browser lease for the life of its host connection. The supervised launcher now starts a child on demand and retires idle children while retaining the host pipe. The default idle interval is 600 seconds. Outstanding requests prevent idle retirement. Each released lease allows the owner to close its tab. After the final lease closes, the owner normally exits after 30 seconds. A supervisor with a still-open host pipe can remain resident without holding a worker, browser or profile. Host requests, including pings, count as activity. In-memory interactions such as a pending login end when a child retires. Allow enough idle time for an interactive login or start the login again.

### A process can exist and still do no work

With a stopped owner in a disposable profile, a new client timed out while a previously attached tab continued to execute JavaScript. With Chromium stopped, its process and the owner socket both still existed. In a separate lock test, an exited child awaiting reaping still answered the OS process-existence check. These cases require different handling. PR #10 already detects a dead Chrome between calls using a Linux pidfd and can reopen a lease. A client-side join timeout alone cannot establish that it is safe to evict the current owner. [PR #10](https://github.com/ostiums/ozon-mcp/pull/10)

A join now has one elapsed deadline and returns `[profile_owner_timeout]` when the owner fails to grant a tab. Incomplete handshakes expire without becoming leases. A watchdog in the owner checks for progress independently of Playwright. Its deadline uses the configured browser launch timeout, with a five-second minimum. Once every granted client has disconnected, a sustained stall allows the owner to retire its own verified driver/browser and release its lock and private display. Tests stopped the driver and Chrome separately, kept an established peer connected, then verified a replacement browser after the final disconnect. On Linux, a signaled pidfd also identifies an exited local lock owner awaiting reaping.

The reported November stale-lock PID was absent at inspection. The lock on the configured profile then belonged to a different live local process. The installation was left running. Foreign, malformed or live locks require investigation before changing the profile.

### Deployment dependencies were implicit

The headed browser inherited a transient desktop. When its X server disappeared, Chrome reported `Missing X server or $DISPLAY`, but the launcher returned Playwright's generic first line. The display number could later be reassigned. PR #10 made a private Xvfb an explicit option, tied its lifetime to the owner and preserved a bounded, credential-redacted launch error in the client and the owner log. The installed package matched PR #9 at the time of this review. PR #9 and PR #10 both reported version 1.5.0, and the installed launcher still selected the old desktop. A version string alone could not verify the rollout. Private mode ignores an inherited display number. The default keeps the configured display and reports a launch error if it disappears. Automatic fallback would silently move an interactive login to an unseen desktop. [PR #10](https://github.com/ostiums/ozon-mcp/pull/10)

The installed launcher also contains deployment settings and imports the stdio supervisor. Its path is a Python package console entry point. Reinstalling the package regenerates that file, and the stock `ozon-mcp` command starts the unsupervised server. Preserve the deployment wrapper at install time.

### An upstream refusal could look like a browser or parsing failure

The Nov 7 diagnostic found matching browser revisions and no missing linked libraries. A redirect and a network error page did not identify a failing hop or prove the upstream reason. The operator reported an earlier cart HTTP 403. The Nov 28 check did not reproduce it. The available evidence does not identify a persistent account-permission or routing defect. The proxy listener accepting TCP, the browser reading local cookies, and Ozon accepting an account request are three separate observations. A successful observation at one layer cannot rule out a failure at the next.

PR #5 added a separate rendered public storefront reader. It did not make the composer route's 302 a successful search. PR #6 corrected cold public account bootstrap on an owned blank page and public-page readiness. The earlier audit and cart-only change established authorization boundaries and conservative handling of uncertain writes. None of these should convert a 403 into success, a timeout into an empty result, or a failed write into an automatic retry. [PR #5](https://github.com/ostiums/ozon-mcp/pull/5) · [PR #6](https://github.com/ostiums/ozon-mcp/pull/6) · [PR #1](https://github.com/ostiums/ozon-mcp/pull/1) · [PR #3](https://github.com/ostiums/ozon-mcp/pull/3)

In a controlled test a real Chromium page received HTTP 403. The old public reader discarded the response status, waited for result tiles and returned a readiness timeout. It now reports the main-document HTTP failure before parsing. A refused local proxy produces Chromium's `ERR_PROXY_CONNECTION_FAILED`. The caller receives that code without the URL or credentials. When the test listener returns, a fresh read on the same browser can succeed. No account request is repeated automatically.

`runtime_health` reports the installed version and the Git commit when package metadata records one. For the public storefront it can start the configured browser and display, then check that an owned tab responds. It independently checks whether the configured proxy accepts a TCP connection. The probe sends no application data to the proxy. It skips the composer browser probe to avoid a cold-start visit to the site. Upstream access remains untested. A browser probe can time out while the session worker is busy or wedged. Concurrent probes share one outstanding check. Use `session_status` separately to check sign-in and permission flags.

### Test counts hid gaps between components

Earlier tests established parser behavior, tool authorization and individual browser deadlines. They could pass with a server frozen after initialization, a half-open lease, a lost display, or a reachable proxy port with no upstream service. Later crash tests exercised forced exits. This review also tests stopped processes that still own resources, one host pipe across worker generations, loss of a running Xvfb and successive reads as a proxy listener becomes available again. These are local fixtures. The test suite does not certify a deployed account or Ozon availability.

Local evidence included `ozon-runtime-diagnostic-20261107.md`, the `codex-ozon-mcp-always` and `codex-ozon-resilient` incident reports, the Nov 29 display reproduction, and read-only inspection of the deployment supervisor log, process relationships and wrapper backups. The first-parent history is linked above. The prior multi-repository audit covered earlier upstream snapshots. Its findings are not a count of current defects. [Changelog](../CHANGELOG.md)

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
- A live or suspended process could still have a functioning client. A second client cannot safely evict it on a join timeout. An uninterruptible OS process can outlast a signal. Preserve the evidence and coordinate with the process owner.
- Proxy TCP reachability cannot establish DNS resolution at the proxy, authentication, TLS negotiation, egress availability, or Ozon authorization. An upstream 302, 403, rate limit, login requirement or changed page remains a possible failure. Restore the dependency or resolve the upstream condition before issuing another read. A write interrupted after dispatch requires checking its outcome.
- The deployment log does not contain the original November child exit. Local fault tests establish behavior under controlled failures. They cannot reconstruct an unrecorded event or predict the site's availability.

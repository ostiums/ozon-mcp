"""A public profile has one browser owner and one socket lease per client tab."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import re
import select
import selectors
import signal
import socket
import stat
import subprocess  # ruff: ignore[suspicious-subprocess-import] - starts this package with the current Python
import sys
import threading
import time
import uuid
from contextlib import ExitStack, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from playwright.sync_api import Error, sync_playwright

from ozon_mcp.errors import OzonError
from ozon_mcp.session.private_display import private_display
from ozon_mcp.session.profile_lock import clear_dead_profile_lock

if TYPE_CHECKING:
    from playwright.sync_api import Browser, BrowserContext, Page, Playwright

_IDLE_SECONDS = 30.0
_PROTOCOL = 1
_MAX_REQUEST_BYTES = 128
_MAX_RESPONSE_BYTES = 4096


@dataclass
class BrowserLease:
    connection: socket.socket
    endpoint: str
    token: str
    owner_pid: int

    _browser_fd: int | None = field(default=None, init=False, repr=False)

    def close(self) -> None:
        self.connection.close()
        if self._browser_fd is not None:
            os.close(self._browser_fd)
            self._browser_fd = None

    def is_alive(self) -> bool:
        if self.connection.fileno() < 0:
            return False
        poll = select.poll()
        try:
            poll.register(self.connection, select.POLLIN)
            if self._browser_fd is not None:
                poll.register(self._browser_fd, select.POLLIN)
            ready = dict(poll.poll(0))
            if self._browser_fd is not None and self._browser_fd in ready:
                return False
            return self.connection.fileno() not in ready or bool(self.connection.recv(1, socket.MSG_PEEK))
        except OSError:
            return False

    def attach(self, playwright: Playwright, timeout: float) -> tuple[BrowserContext, Page]:
        browser = playwright.chromium.connect_over_cdp(self.endpoint, timeout=timeout * 1000)
        context = browser.contexts[0]
        pages = [page for page in context.pages if page.url == f"about:blank#{self.token}"]
        if len(pages) != 1:
            raise OzonError("Shared browser did not provide the client's tab.")
        if self._browser_fd is None:
            self._browser_fd = _browser_pidfd(browser)
        return context, pages[0]


def _browser_pidfd(browser: Browser) -> int | None:
    if not hasattr(os, "pidfd_open"):
        return None
    session = browser.new_browser_cdp_session()
    try:
        processes = session.send("SystemInfo.getProcessInfo")["processInfo"]
    finally:
        session.detach()
    pid = next(process["id"] for process in processes if process["type"] == "browser")
    try:
        return os.pidfd_open(pid)
    except OSError as exc:
        if exc.errno in {errno.ENOSYS, errno.EPERM, errno.EACCES, errno.ENODEV}:
            return None
        raise


def _runtime_dir(profile: Path) -> Path:
    root = Path("/tmp") / f"ozon-mcp-{os.getuid()}"  # ruff: ignore[hardcoded-temp-file] - common across client TMPDIR values
    root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise OzonError("Shared browser runtime directory must be private and owned by this user.")
    key = hashlib.sha256(os.fsencode(profile.resolve())).hexdigest()[:32]
    return root / key


def _fingerprint(options: dict[str, Any]) -> str:
    config = {k: v for k, v in options.items() if k not in {"timeout", "handle_sigterm"}}
    if config.get("display_mode", "inherited") == "inherited":
        config.pop("display_mode", None)
        config["display"] = os.environ.get("DISPLAY")
    config["protocol"] = _PROTOCOL
    return hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()


def acquire_browser(profile: Path, options: dict[str, Any], timeout: float) -> BrowserLease:
    """Acquire an owned tab without taking ownership of the shared context."""
    profile = profile.resolve()
    options = {**options, "user_data_dir": str(profile)}
    base = _runtime_dir(profile)
    address = str(base.with_suffix(".sock"))
    fingerprint = _fingerprint(options)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        connection = socket.socket(socket.AF_UNIX)
        try:
            connection.settimeout(max(0.01, deadline - time.monotonic()))
            connection.connect(address)
            return _request_lease(connection, fingerprint)
        except (ConnectionError, FileNotFoundError):
            connection.close()
            _start_owner(base, options)
            time.sleep(min(0.05, max(0, deadline - time.monotonic())))
        except BaseException:
            connection.close()
            raise
    raise OzonError("Timed out waiting for the shared profile browser.")


def _request_lease(connection: socket.socket, fingerprint: str) -> BrowserLease:
    connection.sendall((fingerprint + "\n").encode())
    response = bytearray()
    while b"\n" not in response and len(response) < _MAX_RESPONSE_BYTES:
        chunk = connection.recv(_MAX_RESPONSE_BYTES)
        if not chunk:
            raise ConnectionError("Browser owner stopped before assigning a tab.")
        response.extend(chunk)
    result = json.loads(response)
    if "error" in result:
        raise OzonError(result["error"])
    return BrowserLease(connection, result["endpoint"], result["token"], result["pid"])


def _start_owner(base: Path, options: dict[str, Any]) -> None:
    fd = os.open(base.with_suffix(".lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        profile = Path(options["user_data_dir"])
        if (profile / "SingletonLock").is_symlink():
            clear_dead_profile_lock(profile)
        elif (profile / "SingletonLock").exists():
            raise OzonError("Chromium profile has an unrecognized lock; it was not removed.")
        process = subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed module, no shell
            [sys.executable, "-m", __name__, str(base), str(fd)],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            pass_fds=(fd,),
        )
        if process.stdin is None:
            raise OzonError("Could not send browser launch configuration.")
        process.stdin.write(json.dumps(options).encode())
        process.stdin.close()
        threading.Thread(target=process.wait, daemon=True, name="ozon-browser-reaper").start()
    finally:
        os.close(fd)


def _endpoint(profile: Path) -> str:
    port, path = (profile / "DevToolsActivePort").read_text().splitlines()[:2]
    if not port.isdigit() or not 0 < int(port) < 65536 or not path.startswith("/devtools/browser/"):
        raise OzonError("Browser did not publish a valid local debugging endpoint.")
    return f"ws://127.0.0.1:{port}{path}"


@dataclass
class _Client:
    connection: socket.socket
    received: bytes = b""
    page: Page | None = None

    def receive(self, context: BrowserContext, endpoint: str, fingerprint: str) -> None:
        data = self.connection.recv(1024)
        if not data or self.page is not None:
            raise ConnectionError("Lease ended.")
        self.received += data
        if len(self.received) > _MAX_REQUEST_BYTES:
            raise ConnectionError("Invalid lease request.")
        if b"\n" not in self.received:
            return
        if self.received.decode().strip() != fingerprint:
            self.connection.sendall(b'{"error":"Profile browser configuration differs from this client."}\n')
            raise ConnectionError("Configuration mismatch.")
        token = uuid.uuid4().hex
        self.page = context.new_page()
        self.page.goto(f"about:blank#{token}")
        reply = {"endpoint": endpoint, "token": token, "pid": os.getpid()}
        self.connection.sendall((json.dumps(reply) + "\n").encode())

    def close(self) -> None:
        if self.page is not None:
            with suppress(Error):
                self.page.close()
        self.connection.close()


def _serve(base: Path, options: dict[str, Any], stop: threading.Event) -> None:
    address = base.with_suffix(".sock")
    fingerprint = _fingerprint(options)
    address.unlink(missing_ok=True)
    with socket.socket(socket.AF_UNIX) as listener, selectors.DefaultSelector() as selector:
        listener.bind(str(address))
        address.chmod(0o600)
        listener.listen()
        listener.settimeout(0)
        selector.register(listener, selectors.EVENT_READ)
        options = {
            **options,
            "args": [*options.get("args", []), "--remote-debugging-port=0", "--remote-debugging-address=127.0.0.1"],
        }
        with ExitStack() as stack:
            try:
                if options.pop("display_mode", "inherited") == "private" and not options.get("headless", True):
                    options["env"] = stack.enter_context(private_display(base, options.get("env")))
                playwright = stack.enter_context(sync_playwright())
                context = playwright.chromium.launch_persistent_context(**options)
            except (Error, OzonError) as error:
                _report_startup_failure(listener, base, error, options)
                return
            try:
                endpoint = _endpoint(Path(options["user_data_dir"]))
                _serve_clients(listener, selector, context, endpoint, fingerprint, stop)
            finally:
                context.close()
    address.unlink(missing_ok=True)


def _startup_detail(error: Exception, options: dict[str, Any]) -> str:
    lines = str(error).splitlines()
    causes = [match[1] for line in lines if (match := re.match(r"\s*(?:-\s*)?\[pid=\d+\]\[err\] (.+)", line))]
    causes = sorted(
        dict.fromkeys(causes), key=lambda line: not re.search(r"fatal|error|failed|missing", line, re.IGNORECASE)
    )
    detail = "\n".join(causes) or next(iter(lines), "Browser startup failed.")
    detail = re.sub(r"\b[\w+.-]+://\S+", "[url]", detail)
    detail = re.sub(
        r"(?i)\b(authorization|cookie|(?:x-)?api[-_]key|password|token|secret)['\"]?\s*[:=].*", "[redacted]", detail
    )
    detail = re.sub(r"(?:--[\w-]+|\b[A-Za-z_]\w*=).*", " [redacted]", detail, flags=re.MULTILINE)
    for secret in sorted(filter(None, (options.get("proxy") or {}).values()), key=len, reverse=True):
        for value in (secret, quote(secret, safe="")):
            detail = detail.replace(value, "[proxy]")
    return " | ".join(line[:512] for line in detail.splitlines())


def _startup_message(detail: str) -> bytes:
    detail = detail[:_MAX_RESPONSE_BYTES]
    while True:
        frame = (json.dumps({"error": f"Shared browser launch failed: {detail}"}) + "\n").encode()
        if len(frame) <= _MAX_RESPONSE_BYTES:
            return frame
        detail = detail[: len(detail) * 3 // 4] + "…"


def _report_startup_failure(listener: socket.socket, base: Path, error: Exception, options: dict[str, Any]) -> None:
    detail = _startup_detail(error, options)
    message = _startup_message(detail)
    try:
        fd = os.open(base.with_suffix(".log"), os.O_CREAT | os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as log:
            os.fchmod(fd, 0o600)
            log.write(message)
    except OSError:
        message = _startup_message("Could not write owner log. " + detail)
    deadline = time.monotonic() + 0.5
    listener.settimeout(0.5)
    with ExitStack() as stack:
        pending = []
        with suppress(TimeoutError, BlockingIOError):
            while time.monotonic() < deadline:
                connection, _address = listener.accept()
                pending.append(stack.enter_context(connection))
                listener.settimeout(0)
        for connection in pending:
            with suppress(OSError):
                _send_startup_failure(connection, message, deadline)


def _send_startup_failure(connection: socket.socket, message: bytes, deadline: float) -> None:
    request = bytearray()
    while len(request) < _MAX_REQUEST_BYTES:
        connection.settimeout(max(0, deadline - time.monotonic()))
        chunk = connection.recv(_MAX_REQUEST_BYTES - len(request))
        if not chunk:
            return
        request.extend(chunk)
        if b"\n" in request:
            connection.sendall(message)
            return


def _serve_clients(
    listener: socket.socket,
    selector: selectors.BaseSelector,
    context: BrowserContext,
    endpoint: str,
    fingerprint: str,
    stop: threading.Event,
) -> None:
    clients: dict[socket.socket, _Client] = {}
    idle_since = time.monotonic()
    heartbeat = context.pages[0] if context.pages else context.new_page()
    try:
        while not stop.is_set() and (clients or time.monotonic() - idle_since < _IDLE_SECONDS):
            heartbeat.wait_for_timeout(50)
            for key, _events in selector.select(0):
                if key.fileobj is listener:
                    connection, _address = listener.accept()
                    connection.settimeout(0)
                    clients[connection] = _Client(connection)
                    selector.register(connection, selectors.EVENT_READ, clients[connection])
                    continue
                client = key.data
                try:
                    client.receive(context, endpoint, fingerprint)
                except (OSError, UnicodeError, Error):
                    selector.unregister(client.connection)
                    clients.pop(client.connection)
                    client.close()
                    idle_since = time.monotonic()
    finally:
        for client in clients.values():
            client.close()


def main() -> None:
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda _signum, _frame: stop.set())
    base = Path(sys.argv[1])
    lock_fd = int(sys.argv[2])
    options = json.load(sys.stdin)
    try:
        _serve(base, options, stop)
    finally:
        base.with_suffix(".sock").unlink(missing_ok=True)
        os.close(lock_fd)


if __name__ == "__main__":
    main()

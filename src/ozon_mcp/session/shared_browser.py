"""A public profile has one browser owner and one socket lease per client tab."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import math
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
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from playwright.sync_api import Error, sync_playwright

from ozon_mcp.errors import OzonError, ProfileOwnerTimeoutError
from ozon_mcp.session.private_display import private_display
from ozon_mcp.session.profile_lock import clear_dead_profile_lock, pidfd_exited

if TYPE_CHECKING:
    from collections.abc import Iterator

    from playwright.sync_api import Browser, BrowserContext, Page, Playwright

_IDLE_SECONDS = 30.0
_CONFIG_SECONDS = 3.0
_MAX_CONFIG_BYTES = 4 * 1024 * 1024
_HANDSHAKE_SECONDS = 3.0
_STALL_SECONDS = 5.0
_PROTOCOL = 1
_MAX_REQUEST_BYTES = 128
_MAX_RESPONSE_BYTES = 4096
_RUNTIME_PARENT = Path("/tmp")  # ruff: ignore[hardcoded-temp-file] - common across client TMPDIR values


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
        if self._browser_fd is None and hasattr(os, "pidfd_open"):
            self._browser_fd = _pidfd(_browser_pid(browser))
        return context, pages[0]


def _browser_pid(browser: Browser) -> int:
    session = browser.new_browser_cdp_session()
    try:
        processes = session.send("SystemInfo.getProcessInfo")["processInfo"]
    finally:
        session.detach()
    return int(next(process["id"] for process in processes if process["type"] == "browser"))


def _pidfd(pid: int) -> int | None:
    try:
        return os.pidfd_open(pid)
    except OSError as exc:
        if exc.errno in {errno.ENOSYS, errno.EPERM, errno.EACCES, errno.ENODEV}:
            return None
        raise


def _runtime_dir(profile: Path) -> Path:
    root = _RUNTIME_PARENT / f"ozon-mcp-{os.getuid()}"
    root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise OzonError("Shared browser runtime directory must be private and owned by this user.")
    key = hashlib.sha256(os.fsencode(profile.resolve())).hexdigest()[:32]
    return root / key


@contextmanager
def cart_lock(profile: Path) -> Iterator[Path | None]:
    """Keep the cart lock separate from the long-lived browser owner lock.

    Yields:
        The profile's runtime prefix while locked, or None if another writer holds it.

    """
    base = _runtime_dir(profile)
    path = base.with_suffix(".cart.lock")
    with os.fdopen(os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
        else:
            yield base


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
            return _request_lease(connection, fingerprint, deadline)
        except TimeoutError as exc:
            connection.close()
            raise ProfileOwnerTimeoutError from exc
        except (BlockingIOError, ConnectionError, FileNotFoundError):
            connection.close()
            _start_owner(base, options, deadline)
            time.sleep(min(0.05, max(0, deadline - time.monotonic())))
        except BaseException:
            connection.close()
            raise
    raise ProfileOwnerTimeoutError


def _request_lease(connection: socket.socket, fingerprint: str, deadline: float) -> BrowserLease:
    connection.sendall((fingerprint + "\n").encode())
    response = bytearray()
    while b"\n" not in response and len(response) < _MAX_RESPONSE_BYTES:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        connection.settimeout(remaining)
        chunk = connection.recv(_MAX_RESPONSE_BYTES - len(response))
        if not chunk:
            raise ConnectionError("Browser owner stopped before assigning a tab.")
        response.extend(chunk)
    result = json.loads(response)
    if "error" in result:
        raise OzonError(result["error"])
    return BrowserLease(connection, result["endpoint"], result["token"], result["pid"])


def _start_owner(base: Path, options: dict[str, Any], deadline: float) -> None:
    path = base.with_suffix(".lock")
    with os.fdopen(os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "rb") as lock:
        fd = lock.fileno()
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        profile = Path(options["user_data_dir"])
        if (profile / "SingletonLock").is_symlink():
            clear_dead_profile_lock(profile)
        elif (profile / "SingletonLock").exists():
            raise OzonError("Chromium profile has an unrecognized lock; it was not removed.")
        config = json.dumps(options).encode()
        if len(config) > _MAX_CONFIG_BYTES:
            raise OzonError("Shared browser launch configuration exceeds the size limit.")
        sender, receiver = socket.socketpair()
        with sender, receiver:
            process = subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed module
                [sys.executable, "-m", __name__, str(base), str(fd)],
                stdin=receiver.fileno(),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                pass_fds=(fd,),
            )
            lock.close()
            receiver.close()
            threading.Thread(target=process.wait, daemon=True, name="ozon-browser-reaper").start()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ProfileOwnerTimeoutError
            sender.settimeout(remaining)
            try:
                sender.sendall(config)
            except TimeoutError as exc:
                raise ProfileOwnerTimeoutError from exc
            except BrokenPipeError as exc:
                raise OzonError("Local profile owner stopped before receiving its launch configuration.") from exc


def _endpoint(profile: Path) -> str:
    try:
        port, path = (profile / "DevToolsActivePort").read_text().removesuffix("\n").split("\n")
    except (OSError, ValueError) as exc:
        raise OzonError("Browser did not publish a valid local debugging endpoint.") from exc
    if (
        not re.fullmatch(r"[0-9]{1,5}", port)
        or not 0 < int(port) < 65536
        or not re.fullmatch(r"/devtools/browser/[A-Za-z0-9_-]+", path)
    ):
        raise OzonError("Browser did not publish a valid local debugging endpoint.")
    return f"ws://127.0.0.1:{port}{path}"


@dataclass
class _Client:
    connection: socket.socket
    deadline: float = field(default_factory=lambda: time.monotonic() + _HANDSHAKE_SECONDS)
    received: bytes = b""
    page: Page | None = None

    def receive(self, context: BrowserContext, endpoint: str, fingerprint: str, watchdog: _OwnerWatchdog) -> None:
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
        watchdog.grant(self.connection)
        self.connection.sendall((json.dumps(reply) + "\n").encode())

    def close(self) -> None:
        if self.page is not None:
            with suppress(Error):
                self.page.close()
        self.connection.close()


def _children(parent: int) -> list[int]:
    return [int(pid) for pid in Path(f"/proc/{parent}/task/{parent}/children").read_bytes().split()]


def _pinned_children(parent: int, stack: ExitStack) -> Iterator[tuple[int, int, bytes]]:
    for pid in _children(parent):
        with suppress(FileNotFoundError, ProcessLookupError):
            fd = os.pidfd_open(pid)
            stack.callback(os.close, fd)
            if pid in _children(parent):
                yield pid, fd, Path(f"/proc/{pid}/cmdline").read_bytes()


def _matches_browser(pid: int, args: bytes, launch_marker: bytes, known_browser: tuple[int, int] | None) -> bool:
    if known_browser is not None:
        browser_pid, browser_fd = known_browser
        return pid == browser_pid and not pidfd_exited(browser_fd)
    # Chrome flattens argv. This per-launch random switch is independent of all caller-supplied arguments.
    return launch_marker in args.replace(b"\0", b" ").split()


def _retire_driver(launch_marker: bytes, known_browser: tuple[int, int] | None) -> None:
    """Signal only verified children of this owner's dedicated Playwright driver."""
    if not hasattr(os, "pidfd_open"):
        return
    with ExitStack() as stack:
        for pid, driver, args in _pinned_children(os.getpid(), stack):
            if not args.endswith(b"\0run-driver\0"):
                continue
            with suppress(FileNotFoundError, ProcessLookupError):
                for child, browser, browser_args in _pinned_children(pid, stack):
                    if pidfd_exited(driver):
                        break
                    if not _matches_browser(child, browser_args, launch_marker, known_browser):
                        continue
                    with suppress(ProcessLookupError):
                        signal.pidfd_send_signal(browser, signal.SIGKILL)
                        pidfd_exited(browser, 1000)
                signal.pidfd_send_signal(driver, signal.SIGKILL)


class _OwnerWatchdog:
    """Retire a stalled owner only after every granted lease socket disconnects."""

    def __init__(self, base: Path, timeout: float) -> None:
        self.base = base
        self.launch_marker = f"--ozon-mcp-owner={uuid.uuid4().hex}"
        self.browser: tuple[int, int] | None = None
        self.timeout = timeout
        self.lock = threading.Lock()
        self.progress = time.monotonic()
        self.phase = "start_owner"
        self.leases: set[socket.socket] = set()
        self.finished = threading.Event()

    @contextmanager
    def watching(self) -> Iterator[None]:
        thread = threading.Thread(target=self.run, daemon=True, name="ozon-owner-watchdog")
        thread.start()
        try:
            yield
        finally:
            self.finished.set()
            thread.join()
            if self.browser is not None:
                os.close(self.browser[1])

    def run(self) -> None:
        while not self.finished.wait(0.25):
            with self.lock:
                if time.monotonic() - self.progress < self.timeout:
                    continue
                poll = select.poll()
                for lease in self.leases:
                    poll.register(lease, select.POLLHUP)
                if len(poll.poll(0)) < len(self.leases):
                    continue
                self.retire()

    def retire(self) -> None:
        try:
            _retire_driver(self.launch_marker.encode(), self.browser)
        finally:
            try:
                log = threading.Thread(target=self.record_stall, daemon=True)
                log.start()
                log.join(0.1)
            finally:
                # Exit releases the profile flock and the private display lifetime pipe.
                os._exit(1)

    def record_stall(self) -> None:
        message = {"error": "Retired stalled local browser owner after all leases closed.", "phase": self.phase}
        with suppress(OSError):
            _write_owner_log(self.base, (json.dumps(message) + "\n").encode())

    def pin_browser(self, browser: Browser | None) -> None:
        if browser is None or not hasattr(os, "pidfd_open"):
            return
        pid = _browser_pid(browser)
        fd = _pidfd(pid)
        if fd is not None:
            with self.lock:
                self.browser = (pid, fd)

    def refresh(self, phase: str) -> None:
        with self.lock:
            self.phase = phase
            self.progress = time.monotonic()

    def grant(self, connection: socket.socket) -> None:
        with self.lock:
            self.progress = time.monotonic()
            self.leases.add(connection)

    def drop(self, connection: socket.socket) -> None:
        with self.lock:
            self.leases.discard(connection)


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
        watchdog = _OwnerWatchdog(base, max(_STALL_SECONDS, (options.get("timeout") or 30000) / 1000))
        options = {
            **options,
            "args": [
                *options.get("args", []),
                "--remote-debugging-port=0",
                "--remote-debugging-address=127.0.0.1",
                watchdog.launch_marker,
            ],
        }
        profile = Path(options["user_data_dir"])
        with watchdog.watching(), ExitStack() as stack:
            try:  # ruff: ignore[too-many-statements-in-try-clause] - single startup reporting boundary
                if options.pop("display_mode", "inherited") == "private" and not options.get("headless", True):
                    watchdog.refresh("start_display")
                    options["env"] = stack.enter_context(private_display(base, options.get("env")))
                watchdog.refresh("start_driver")
                playwright = stack.enter_context(sync_playwright())
                watchdog.refresh("launch_browser")
                context = stack.enter_context(playwright.chromium.launch_persistent_context(**options))
                watchdog.refresh("identify_browser")
                watchdog.pin_browser(context.browser)
                endpoint = _endpoint(profile)
            except (Error, OSError, OzonError) as error:
                watchdog.refresh("handle_launch_failure")
                _report_startup_failure(listener, base, error, options)
                return
            watchdog.refresh("serve_tabs")
            try:
                _serve_clients(listener, selector, context, endpoint, fingerprint, stop, watchdog)
            finally:
                watchdog.refresh("close_browser")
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


def _write_owner_log(base: Path, message: bytes) -> None:
    flags = os.O_CREAT | os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(base.with_suffix(".log"), flags, 0o600)
    with os.fdopen(fd, "wb") as log:
        os.fchmod(fd, 0o600)
        log.write(message)


def _report_startup_failure(listener: socket.socket, base: Path, error: Exception, options: dict[str, Any]) -> None:
    detail = _startup_detail(error, options)
    message = _startup_message(detail)
    try:
        _write_owner_log(base, message)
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
    watchdog: _OwnerWatchdog,
) -> None:
    clients: dict[socket.socket, _Client] = {}
    idle_since = time.monotonic()
    heartbeat = context.pages[0] if context.pages else context.new_page()
    try:
        while not stop.is_set() and (watchdog.leases or time.monotonic() - idle_since < _IDLE_SECONDS):
            watchdog.refresh("serve_tabs")
            heartbeat.wait_for_timeout(50)
            for connection, client in list(clients.items()):
                if client.page is None and time.monotonic() >= client.deadline:
                    selector.unregister(connection)
                    clients.pop(connection)
                    client.close()
            for key, _events in selector.select(0):
                if key.fileobj is listener:
                    connection, _address = listener.accept()
                    connection.settimeout(0)
                    clients[connection] = _Client(connection)
                    selector.register(connection, selectors.EVENT_READ, clients[connection])
                    continue
                client = key.data
                try:
                    client.receive(context, endpoint, fingerprint, watchdog)
                except (OSError, UnicodeError, Error):
                    selector.unregister(client.connection)
                    clients.pop(client.connection)
                    watchdog.drop(client.connection)
                    client.close()
                    if client.page is not None:
                        idle_since = time.monotonic()
    finally:
        for client in clients.values():
            watchdog.drop(client.connection)
            client.close()


def _read_launch_configuration(fd: int) -> dict[str, Any]:
    deadline = time.monotonic() + _CONFIG_SECONDS
    poll = select.poll()
    poll.register(fd, select.POLLIN)
    data = bytearray()
    while len(data) <= _MAX_CONFIG_BYTES:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not poll.poll(math.ceil(remaining * 1000)):
            break
        chunk = os.read(fd, min(65536, _MAX_CONFIG_BYTES + 1 - len(data)))
        if not chunk:
            options = json.loads(data)
            if isinstance(options, dict) and isinstance(options.get("user_data_dir"), str):
                return options
            break
        data.extend(chunk)
    raise ValueError("Incomplete or invalid launch configuration.")


def main() -> None:
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda _signum, _frame: stop.set())
    base = Path(sys.argv[1])
    lock_fd = int(sys.argv[2])
    with ExitStack() as cleanup:
        cleanup.callback(os.close, lock_fd)
        # An interrupted launcher can still hold a duplicate of this flock.
        cleanup.callback(fcntl.flock, lock_fd, fcntl.LOCK_UN)
        cleanup.callback(base.with_suffix(".sock").unlink, missing_ok=True)
        try:
            options = _read_launch_configuration(sys.stdin.fileno())
        except (OSError, RecursionError, ValueError):
            raise SystemExit("Local browser owner did not receive a valid launch configuration.") from None
        _serve(base, options, stop)


if __name__ == "__main__":
    main()

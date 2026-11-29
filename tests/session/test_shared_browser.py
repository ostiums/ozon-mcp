"""Real browser clients share a profile but own independent tab lifetimes."""

from __future__ import annotations

import errno
import fcntl
import json
import multiprocessing
import os
import select
import signal
import socket
import subprocess  # ruff: ignore[suspicious-subprocess-import] - disposable owner process
import sys
import tempfile
import threading
import time
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from playwright.sync_api import BrowserType, sync_playwright

from ozon_mcp.errors import OzonError
from ozon_mcp.session import shared_browser, transport
from ozon_mcp.session.private_display import private_display
from ozon_mcp.session.shared_browser import _matches_browser, _report_startup_failure, _runtime_dir, acquire_browser
from ozon_mcp.settings import OzonSettings

if TYPE_CHECKING:
    from multiprocessing.connection import Connection

    from playwright.sync_api import Browser, BrowserContext


def _client(pipe: Connection, profile: str) -> None:

    path = Path(profile)
    options = {"user_data_dir": profile, "headless": True, "args": ["--no-sandbox"], "timeout": 10000}
    lease = acquire_browser(path, options, 15)
    try:
        with sync_playwright() as playwright:
            context, page = lease.attach(playwright, 10)
            page.set_content(f"<h1>{lease.token}</h1>")
            pipe.send((lease.owner_pid, lease.token))
            while (command := pipe.recv()) != "quit":
                if command == "read":
                    pipe.send(page.locator("h1").inner_text())
                elif command == "tabs":
                    page.wait_for_timeout(150)
                    pipe.send(len(context.pages))
    finally:
        lease.close()
        pipe.close()


def _receive(pipe: Connection) -> Any:
    assert pipe.poll(20), "Browser client did not reply."
    return pipe.recv()


def _stop_owner(pid: int, profile: Path) -> None:
    os.kill(pid, signal.SIGTERM)
    with _runtime_dir(profile).with_suffix(".lock").open("rb") as lock:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                time.sleep(0.05)
            else:
                return
        pytest.fail("Browser owner did not release the profile.")


def test_concurrent_clients_survive_peer_kill_and_restart(tmp_path: Path) -> None:
    ctx = multiprocessing.get_context("spawn")
    clients = []
    owner = None
    try:
        for _ in range(2):
            parent, child = ctx.Pipe()
            process = ctx.Process(target=_client, args=(child, str(tmp_path)))
            process.start()
            child.close()
            clients.append((process, parent))
        first_owner, first_token = _receive(clients[0][1])
        second_owner, second_token = _receive(clients[1][1])
        owner = first_owner
        assert first_owner == second_owner
        assert first_token != second_token
        clients[0][0].kill()
        clients[0][0].join(10)
        survivor = clients[1][1]
        survivor.send("read")
        assert _receive(survivor) == second_token
        survivor.send("tabs")
        assert _receive(survivor) == 2
        parent, child = ctx.Pipe()
        replacement = ctx.Process(target=_client, args=(child, str(tmp_path)))
        replacement.start()
        child.close()
        clients.append((replacement, parent))
        replacement_owner, replacement_token = _receive(parent)
        assert replacement_owner == owner
        assert replacement_token not in {first_token, second_token}
        survivor.send("read")
        assert _receive(survivor) == second_token
        parent.send("read")
        assert _receive(parent) == replacement_token
    finally:
        for process, pipe in clients:
            if process.is_alive():
                pipe.send("quit")
                process.join(10)
            if process.is_alive():
                process.kill()
                process.join(10)
            pipe.close()
        if owner is not None:
            _stop_owner(owner, tmp_path)


def test_configuration_mismatch_does_not_change_owner(tmp_path: Path) -> None:
    options = {"user_data_dir": str(tmp_path), "headless": True, "args": ["--no-sandbox"], "timeout": 10000}
    lease = acquire_browser(tmp_path, options, 15)
    try:
        with pytest.raises(OzonError, match="configuration differs"):
            acquire_browser(tmp_path, {**options, "locale": "ru-RU"}, 10)
        with sync_playwright() as playwright:
            _context, page = lease.attach(playwright, 10)
            assert page.evaluate("2 + 2") == 4
    finally:
        lease.close()
        _stop_owner(lease.owner_pid, tmp_path)


def test_live_profile_owner_is_not_disturbed(tmp_path: Path) -> None:

    target = f"{socket.gethostname()}-{os.getpid()}"
    lock = tmp_path / "SingletonLock"
    lock.symlink_to(target)
    with pytest.raises(OzonError, match="live process"):
        acquire_browser(tmp_path, {"user_data_dir": str(tmp_path)}, 1)
    assert str(lock.readlink()) == target


def test_dead_profile_owner_is_cleaned_before_start(tmp_path: Path) -> None:

    process = multiprocessing.get_context("spawn").Process(target=time.time)
    process.start()
    pid = process.pid
    process.join(10)
    (tmp_path / "SingletonLock").symlink_to(f"{socket.gethostname()}-{pid}")
    options = {"user_data_dir": str(tmp_path), "headless": True, "args": ["--no-sandbox"], "timeout": 10000}
    lease = acquire_browser(tmp_path, options, 15)
    try:
        lock = tmp_path / "SingletonLock"
        assert not lock.is_symlink() or str(lock.readlink()) != f"{socket.gethostname()}-{pid}"
        assert _runtime_dir(tmp_path).with_suffix(".sock").stat().st_mode & 0o777 == 0o600
    finally:
        lease.close()
        _stop_owner(lease.owner_pid, tmp_path)


def test_failed_launch_reports_cause_and_allows_retry(tmp_path: Path) -> None:
    options = {"user_data_dir": str(tmp_path), "headless": True, "args": ["--no-sandbox"], "timeout": 10000}
    log = _runtime_dir(tmp_path).with_suffix(".log")
    log.symlink_to(tmp_path)
    with pytest.raises(OzonError, match=r"Could not write owner log.*executable doesn't exist"):
        acquire_browser(tmp_path, {**options, "executable_path": str(tmp_path / "missing-browser")}, 10)
    log.unlink()
    lease = acquire_browser(tmp_path, options, 15)
    try:
        with sync_playwright() as playwright:
            _context, page = lease.attach(playwright, 10)
            assert page.evaluate("2 + 2") == 4
    finally:
        lease.close()
        _stop_owner(lease.owner_pid, tmp_path)


def test_invalid_display_reports_chromium_cause_and_allows_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DISPLAY", ":65432")
    options = {"headless": False, "args": ["--no-sandbox"], "timeout": 10000}
    with pytest.raises(OzonError, match=r"Missing X server or \$DISPLAY") as failure:
        acquire_browser(tmp_path, options, 10)
    log = _runtime_dir(tmp_path).with_suffix(".log")
    assert log.stat().st_mode & 0o777 == 0o600
    assert json.loads(log.read_bytes())["error"] == str(failure.value).removeprefix("[ozon_error] ")
    lock = tmp_path / "SingletonLock"
    if not lock.is_symlink():
        lock.symlink_to(f"{socket.gethostname()}-2147483647")
    lease = acquire_browser(tmp_path, {**options, "headless": True}, 15)
    lease.close()
    _stop_owner(lease.owner_pid, tmp_path)


def test_launch_stderr_is_bounded_and_scrubbed_on_both_channels(tmp_path: Path) -> None:
    executable = tmp_path / "browser"
    noise = "界" * 3000 + "\n" + '"\\' * 3000
    executable.write_text(
        "#!/bin/sh\ncat >&2 <<'STDERR'\n"
        f"{noise}\nGPU startup failed for fake-user fake/pass fake%2Fpass ENV_KEY=env-only\n"
        "failed with [--argument argv-only]\nfailed X-API-Key: header-only\n"
        """failed {"password": "json-only"}\nfailed {'token': 'repr-only'}\n"""
        "STDERR\nexit 1\n"
    )
    executable.chmod(0o700)
    options = {
        "executable_path": str(executable),
        "args": ["--unrelated-secret=argv-only"],
        "proxy": {"server": "http://localhost:12345", "username": "fake-user", "password": "fake/pass"},
    }
    with pytest.raises(OzonError, match="GPU startup failed") as failure:
        acquire_browser(tmp_path, options, 10)
    frame = _runtime_dir(tmp_path).with_suffix(".log").read_bytes()
    assert frame.endswith(b"\n")
    assert len(frame) <= 4096
    assert json.loads(frame)["error"] == str(failure.value).removeprefix("[ozon_error] ")
    assert all(
        secret not in frame
        for secret in (
            b"fake-user",
            b"fake/pass",
            b"fake%2Fpass",
            b"json-only",
            b"repr-only",
            b"argv-only",
            b"env-only",
            b"header-only",
        )
    )


def test_disconnected_peer_does_not_hide_failure_from_queued_clients(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    base = tmp_path / "owner"
    address = "owner.sock"
    with socket.socket(socket.AF_UNIX) as listener, socket.socket(socket.AF_UNIX) as waiting:
        listener.bind(address)
        listener.listen()
        with socket.socket(socket.AF_UNIX) as abandoned:
            abandoned.connect(address)
        waiting.connect(address)
        waiting.sendall(b"fingerprint\n")
        _report_startup_failure(listener, base, RuntimeError("missing executable"), {})
        waiting.settimeout(1)
        assert "missing executable" in json.loads(waiting.recv(4096))["error"]


def test_profile_alias_uses_the_same_owner_address(tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    profile.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(profile, target_is_directory=True)
    assert _runtime_dir(alias) == _runtime_dir(profile)


def test_client_temp_directories_do_not_split_profile_ownership(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "first-client").mkdir()
    (tmp_path / "second-client").mkdir()
    monkeypatch.setenv("TMPDIR", str(tmp_path / "first-client"))
    monkeypatch.setattr(tempfile, "tempdir", None)
    first = _runtime_dir(tmp_path)
    monkeypatch.setenv("TMPDIR", str(tmp_path / "second-client"))
    monkeypatch.setattr(tempfile, "tempdir", None)
    assert _runtime_dir(tmp_path) == first


@pytest.mark.parametrize("recover", ["signed_in_user", "_launch_browser"])
def test_first_call_after_owner_exit_reconnects(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, recover: str) -> None:
    (tmp_path / "Default").mkdir()
    monkeypatch.setattr(transport, "get_settings", lambda: OzonSettings(storefront="public"))

    def headless(profile: Path, options: dict[str, Any], timeout: float) -> Any:
        return acquire_browser(profile, {**options, "headless": True}, timeout)

    monkeypatch.setattr(transport, "acquire_browser", headless)
    session = transport.OzonSession(profile_dir=tmp_path)
    owner = None
    try:
        session._launch_browser()
        assert session._browser_lease is not None
        old_owner = session._browser_lease.owner_pid
        _stop_owner(old_owner, tmp_path)
        assert getattr(session, recover)() is None
        assert session._browser_lease is not None
        owner = session._browser_lease.owner_pid
        assert owner != old_owner
    finally:
        session.close()
        if owner is not None:
            _stop_owner(owner, tmp_path)


def _children(pid: int) -> list[int]:
    return [int(child) for child in Path(f"/proc/{pid}/task/{pid}/children").read_text(encoding="utf-8").split()]


def _display_pid(owner: int) -> int:
    (display,) = (
        pid
        for child in _children(owner)
        for pid in _children(child)
        if Path(f"/proc/{pid}/comm").read_text(encoding="utf-8").strip() == "Xvfb"
    )
    return display


@pytest.mark.parametrize("stop_signal", [signal.SIGTERM, signal.SIGKILL])
def test_private_display_lifetime(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stop_signal: signal.Signals) -> None:
    monkeypatch.setenv("DISPLAY", ":65534")
    options = {"display_mode": "private", "headless": False, "timeout": 10000}
    lease = acquire_browser(tmp_path, options, 15)
    try:
        monkeypatch.setenv("DISPLAY", ":65533")
        second = acquire_browser(tmp_path, options, 10)
        try:
            assert second.owner_pid == lease.owner_pid
            with sync_playwright() as playwright:
                _context, page = second.attach(playwright, 10)
                assert page.evaluate("location.hash") == f"#{second.token}"
        finally:
            second.close()
        base = _runtime_dir(tmp_path)
        (auth,) = base.parent.glob(f"{base.name}.*.Xauthority")
        assert auth.stat().st_mode & 0o077 == 0
        server_fd = os.pidfd_open(_display_pid(lease.owner_pid))
    finally:
        lease.close()
        os.kill(lease.owner_pid, stop_signal)
    try:
        assert select.select([server_fd], [], [], 10)[0]
    finally:
        os.close(server_fd)
    deadline = time.monotonic() + 10
    while auth.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not auth.exists()


def test_private_x_server_requires_cookie_and_releases_socket(tmp_path: Path) -> None:
    with private_display(tmp_path / "browser", {"CUSTOM": "retained", "WAYLAND_DISPLAY": "old"}) as environment:
        assert environment["CUSTOM"] == "retained"
        assert "WAYLAND_DISPLAY" not in environment
        number = environment["DISPLAY"][1:]
        x_socket = Path("/tmp/.X11-unix") / f"X{number}"  # ruff: ignore[hardcoded-temp-file] - X11 socket
        with socket.socket(socket.AF_UNIX) as unauthenticated:
            unauthenticated.settimeout(2)
            unauthenticated.connect(str(x_socket))
            # Little-endian X11 setup request with empty authentication fields.
            unauthenticated.sendall(bytes.fromhex("6c 00 0b 00 00 00 00 00 00 00 00 00"))
            assert unauthenticated.recv(1) == b"\x00"
    assert not x_socket.exists()


def _kill_display(pid: int) -> None:
    fd = os.pidfd_open(pid)
    try:
        signal.pidfd_send_signal(fd, signal.SIGKILL)
        assert select.select([fd], [], [], 5)[0]
    finally:
        os.close(fd)


def _require_pidfds() -> None:
    if not hasattr(os, "pidfd_open"):
        pytest.skip("pidfd_open unavailable")
    try:
        os.close(os.pidfd_open(os.getpid()))
    except OSError as exc:
        if exc.errno in {errno.ENOSYS, errno.EPERM, errno.EACCES, errno.ENODEV}:
            pytest.skip(f"pidfd_open unavailable: {exc}")
        raise


@pytest.mark.parametrize(
    ("socket_only", "fault"),
    [(False, "browser"), (True, "browser"), (False, "display")],
    ids=["native", "socket-only", "display"],
)
def test_public_session_reconnects_after_private_browser_crash(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, socket_only: bool, fault: str
) -> None:
    if socket_only:
        monkeypatch.setattr(shared_browser, "_pidfd", lambda _pid: None)
    else:
        _require_pidfds()
    (tmp_path / "Default").mkdir()
    monkeypatch.setenv("DISPLAY", ":65534")
    monkeypatch.setattr(transport, "get_settings", lambda: OzonSettings(storefront="public", display="private"))
    session = transport.OzonSession(profile_dir=tmp_path)
    old_lease = None
    try:
        session._launch_browser()
        old_lease = session._browser_lease
        assert old_lease is not None
        browser_pid = int((tmp_path / "SingletonLock").readlink().name.rsplit("-", 1)[1])
        display_pid = _display_pid(old_lease.owner_pid)
        if fault == "display":
            assert old_lease._browser_fd is not None
            _kill_display(display_pid)
            assert select.select([old_lease._browser_fd], [], [], 10)[0]
            assert not old_lease.is_alive()
        elif socket_only:
            assert old_lease._browser_fd is None
            os.kill(browser_pid, signal.SIGKILL)
            assert select.select([old_lease.connection], [], [], 10)[0]
            assert not old_lease.is_alive()
        else:
            assert old_lease._browser_fd is not None
            os.kill(old_lease.owner_pid, signal.SIGSTOP)
            try:
                os.kill(browser_pid, signal.SIGKILL)
                assert select.select([old_lease._browser_fd], [], [], 10)[0]
                assert not select.select([old_lease.connection], [], [], 0)[0]
                assert not old_lease.is_alive()
            finally:
                os.kill(old_lease.owner_pid, signal.SIGCONT)
        session._launch_browser()
        assert session._browser_lease is not None
        assert session._browser_lease.owner_pid != old_lease.owner_pid
        assert _display_pid(session._browser_lease.owner_pid) != display_pid
        assert session._page.evaluate("location.hash") == f"#{session._browser_lease.token}"
    finally:
        lease = session._browser_lease
        session.close()
        if lease is not None and lease is not old_lease:
            _stop_owner(lease.owner_pid, tmp_path)


def _start_blocked_display(base: Path) -> None:
    with private_display(base):
        raise AssertionError("The stalled Xvfb reported readiness.")


def test_killed_owner_during_display_startup_reaps_server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    executable = tmp_path / "Xvfb"
    pidfile = tmp_path / "starting-server"
    executable.write_text(
        '#!/bin/sh\necho "$$" > "$PIDFILE.tmp"\n/bin/mv "$PIDFILE.tmp" "$PIDFILE"\nexec /bin/sleep 60\n'
    )
    executable.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("PIDFILE", str(pidfile))
    owner = multiprocessing.get_context("spawn").Process(target=_start_blocked_display, args=(tmp_path / "browser",))
    owner.start()
    try:
        deadline = time.monotonic() + 4
        while not pidfile.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        pid = int(pidfile.read_text())
    finally:
        owner.kill()
        owner.join(5)
    deadline = time.monotonic() + 5
    while Path(f"/proc/{pid}").exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not Path(f"/proc/{pid}").exists()
    assert not list(tmp_path.glob("*.Xauthority"))


@pytest.mark.parametrize("installed", [True, False])
def test_private_display_startup_cause_reaches_client_and_log(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, installed: bool
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    if installed:
        executable = tmp_path / "Xvfb"
        executable.write_text(
            "#!/bin/sh\n/usr/bin/head -c 131072 /dev/zero >&2\n"
            "echo >&2\necho 'Fatal server error: no available display sockets token=private-value' >&2\nexit 1\n"
        )
        executable.chmod(0o700)
    expected = "no available display sockets" if installed else "requires Xvfb on PATH"
    with pytest.raises(OzonError, match=expected) as failure:
        acquire_browser(tmp_path, {"display_mode": "private", "headless": False}, 10)
    frame = _runtime_dir(tmp_path).with_suffix(".log").read_bytes()
    assert len(frame) <= 4096
    assert b"private-value" not in frame
    assert json.loads(frame)["error"] == str(failure.value).removeprefix("[ozon_error] ")


def test_private_display_drains_post_ready_stderr_without_disk_growth(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    executable = tmp_path / "Xvfb"
    executable.write_text(
        "#!/bin/sh\necho 22\n/usr/bin/head -c 1048576 /dev/zero >&2\n"
        '/usr/bin/readlink /proc/self/fd/2 > "$STDERR_TARGET"\nexec /bin/sleep 60\n'
    )
    executable.chmod(0o700)
    output = tmp_path / "target"
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("STDERR_TARGET", str(output))
    with private_display(tmp_path / "browser"):
        deadline = time.monotonic() + 4
        while not (output.exists() and output.stat().st_size) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert output.read_text().startswith("pipe:")


def test_suspended_owner_reports_local_timeout_and_preserves_peer(tmp_path: Path) -> None:
    options = {"headless": True, "timeout": 10000}
    lease = acquire_browser(tmp_path, options, 15)
    try:
        with sync_playwright() as playwright:
            _context, page = lease.attach(playwright, 10)
            os.kill(lease.owner_pid, signal.SIGSTOP)
            try:
                with pytest.raises(OzonError, match="profile_owner_timeout"):
                    acquire_browser(tmp_path, options, 0.3)
                assert page.evaluate("21 * 2") == 42
            finally:
                os.kill(lease.owner_pid, signal.SIGCONT)
    finally:
        lease.close()
        _stop_owner(lease.owner_pid, tmp_path)


@pytest.mark.parametrize("stalled", ["browser", "driver"])
def test_stalled_browser_owner_releases_profile_after_last_disconnect(tmp_path: Path, stalled: str) -> None:
    options = {"headless": False, "display_mode": "private", "timeout": 4000}
    lease = acquire_browser(tmp_path, options, 15)
    base = _runtime_dir(tmp_path)
    (authority,) = base.parent.glob(f"{base.name}.*.Xauthority")
    (driver,) = (
        pid for pid in _children(lease.owner_pid) if b"run-driver" in Path(f"/proc/{pid}/cmdline").read_bytes()
    )
    (browser,) = (pid for pid in _children(driver) if b"--user-data-dir=" in Path(f"/proc/{pid}/cmdline").read_bytes())
    with ExitStack() as stack:
        fds = [os.pidfd_open(pid) for pid in (lease.owner_pid, driver, browser)]
        for fd in fds:
            stack.callback(os.close, fd)
        target = fds[2 if stalled == "browser" else 1]
        signal.pidfd_send_signal(target, signal.SIGSTOP)
        try:
            with pytest.raises(OzonError, match="profile_owner_timeout"):
                acquire_browser(tmp_path, options, 6)
            assert not select.select(fds, [], [], 0)[0]
            lease.close()
            replacement = acquire_browser(tmp_path, options, 15)
            try:
                assert replacement.owner_pid != lease.owner_pid
                with sync_playwright() as playwright:
                    _context, page = replacement.attach(playwright, 5)
                    assert page.evaluate("location.hash") == f"#{replacement.token}"
                assert all(select.select([fd], [], [], 2)[0] for fd in fds)
                assert not authority.exists()
                diagnostic = json.loads(base.with_suffix(".log").read_bytes())
                assert diagnostic["error"].startswith("Retired stalled")
                assert diagnostic["phase"] == "serve_tabs"
            finally:
                replacement.close()
                _stop_owner(replacement.owner_pid, tmp_path)
        finally:
            lease.close()
            if not select.select([target], [], [], 0)[0]:
                signal.pidfd_send_signal(target, signal.SIGCONT)
            if not select.select([fds[0]], [], [], 0)[0]:
                _stop_owner(lease.owner_pid, tmp_path)


def test_partial_handshake_expires_while_peer_remains_attached(tmp_path: Path) -> None:
    options = {"headless": True, "timeout": 10000}
    lease = acquire_browser(tmp_path, options, 15)
    try:
        with socket.socket(socket.AF_UNIX) as partial:
            partial.connect(str(_runtime_dir(tmp_path).with_suffix(".sock")))
            partial.sendall(b"unfinished")
            partial.settimeout(6)
            assert partial.recv(1) == b""
        with sync_playwright() as playwright:
            _context, page = lease.attach(playwright, 5)
            assert page.evaluate("location.hash") == f"#{lease.token}"
    finally:
        lease.close()
        _stop_owner(lease.owner_pid, tmp_path)


def test_slow_owner_reply_has_one_elapsed_deadline(tmp_path: Path) -> None:
    address = str(_runtime_dir(tmp_path).with_suffix(".sock"))
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(address)
        listener.listen()

        def delayed_reply() -> None:
            connection, _address = listener.accept()
            with connection:
                connection.recv(1024)
                for _ in range(30):
                    try:
                        connection.sendall(b" ")
                    except BrokenPipeError:
                        return
                    time.sleep(0.05)

        thread = threading.Thread(target=delayed_reply)
        thread.start()
        try:
            start = time.monotonic()
            with pytest.raises(OzonError, match="profile_owner_timeout"):
                acquire_browser(tmp_path, {}, 0.3)
            assert time.monotonic() - start < 1.0
        finally:
            thread.join()
            Path(address).unlink()


def test_prelaunch_browser_match_requires_its_launch_marker(tmp_path: Path) -> None:
    marker = b"--ozon-mcp-owner=fresh-random-value"
    profile_arg = b"--user-data-dir=" + os.fsencode(tmp_path)
    assert _matches_browser(1, b"chrome " + profile_arg + b" " + marker + b" ", marker, None)
    assert _matches_browser(1, b"chrome\0" + profile_arg + b"\0" + marker + b"\0", marker, None)
    assert not _matches_browser(1, b"chrome\0" + profile_arg + b" other\0", marker, None)
    assert not _matches_browser(1, b"chrome\0--flag=x " + profile_arg + b" x\0", marker, None)
    assert not _matches_browser(1, b"chrome " + marker + b"-other ", marker, None)


@pytest.mark.parametrize(
    "suffix", ["", "two/parts", "id with space", "id\x00control", "id?query", "id#fragment", "id\nextra", "id\v"]
)
def test_endpoint_requires_single_browser_id(tmp_path: Path, suffix: str) -> None:
    (tmp_path / "DevToolsActivePort").write_text("9222\n/devtools/browser/" + suffix)
    with pytest.raises(OzonError, match="valid local debugging endpoint"):
        shared_browser._endpoint(tmp_path)


def _short_idle_owner(profile: Path) -> None:
    shared_browser._IDLE_SECONDS = 0.5
    shared_browser._HANDSHAKE_SECONDS = 20
    shared_browser._serve(
        _runtime_dir(profile), {"headless": True, "user_data_dir": str(profile), "timeout": 10000}, threading.Event()
    )


def test_partial_handshake_does_not_extend_unleased_owner_idle_lifetime(tmp_path: Path) -> None:
    owner = multiprocessing.get_context("spawn").Process(target=_short_idle_owner, args=(tmp_path,))
    owner.start()
    try:
        address = _runtime_dir(tmp_path).with_suffix(".sock")
        deadline = time.monotonic() + 10
        while not address.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        with socket.socket(socket.AF_UNIX) as partial:
            partial.connect(str(address))
            partial.sendall(b"unfinished")
            owner.join(10)
            assert owner.exitcode == 0
            assert partial.recv(1) == b""
    finally:
        if owner.is_alive():
            owner.terminate()
            owner.join(5)


def test_stalled_driver_during_launch_releases_its_chrome_before_cdp(tmp_path: Path) -> None:
    started = tmp_path / "starting"
    proceed = tmp_path / "proceed"
    wrapper = tmp_path / "launch"
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        executable = playwright.chromium.executable_path
        wrapper.write_text(
            f"#!{sys.executable}\n"
            "import os, sys, time\nfrom pathlib import Path\n"
            f"Path({str(started)!r}).write_text(f'{{os.getpid()}} {{os.getppid()}}')\n"
            f"while not Path({str(proceed)!r}).exists(): time.sleep(0.02)\n"
            f"os.execv({executable!r}, [{executable!r}, *sys.argv[1:]])\n"
        )
        wrapper.chmod(0o700)
        options = {"headless": True, "executable_path": str(wrapper), "timeout": 4000}
        with pytest.raises(OzonError, match="profile_owner_timeout"):
            acquire_browser(tmp_path, options, 1)
        browser, driver = map(int, started.read_text().split())
        assert browser in _children(driver)
        browser_fd = os.pidfd_open(browser)
        stack.callback(os.close, browser_fd)
        driver_fd = os.pidfd_open(driver)
        stack.callback(os.close, driver_fd)
        signal.pidfd_send_signal(driver_fd, signal.SIGSTOP)
        try:
            proceed.touch()
            deadline = time.monotonic() + 3
            while not (tmp_path / "DevToolsActivePort").exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert (tmp_path / "DevToolsActivePort").exists()
            replacement = acquire_browser(tmp_path, options, 15)
            try:
                _context, page = replacement.attach(playwright, 5)
                assert page.evaluate("location.hash") == f"#{replacement.token}"
                assert select.select([browser_fd], [], [], 0)[0]
                assert select.select([driver_fd], [], [], 0)[0]
                assert json.loads(_runtime_dir(tmp_path).with_suffix(".log").read_bytes())["phase"] == "launch_browser"
            finally:
                replacement.close()
                _stop_owner(replacement.owner_pid, tmp_path)
        finally:
            if not select.select([driver_fd], [], [], 0)[0]:
                signal.pidfd_send_signal(driver_fd, signal.SIGCONT)


def test_watchdog_recognizes_browser_with_high_numbered_pidfd() -> None:
    fd = os.pidfd_open(os.getpid())
    try:
        try:
            high_fd = fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 1024)
        except OSError as exc:
            if exc.errno in {errno.EINVAL, errno.EMFILE}:
                pytest.skip("fd limit below FD_SETSIZE")
            raise
        try:
            assert _matches_browser(os.getpid(), b"", b"marker", (os.getpid(), high_fd))
        finally:
            os.close(high_fd)
    finally:
        os.close(fd)


def test_incomplete_launch_configuration_releases_inherited_flock(tmp_path: Path) -> None:
    base = _runtime_dir(tmp_path)
    sender, receiver = socket.socketpair()
    with sender, receiver, base.with_suffix(".lock").open("a+b") as inherited:
        fcntl.flock(inherited, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed package module
            [sys.executable, "-m", shared_browser.__name__, str(base), str(inherited.fileno())],
            stdin=receiver.fileno(),
            stderr=subprocess.PIPE,
            pass_fds=(inherited.fileno(),),
        ) as owner:
            try:
                sender.sendall(b'{"proxy":{"password":"test-secret')
                _, error = owner.communicate(timeout=7)
                assert owner.returncode != 0
                assert b"launch configuration" in error
                assert b"test-secret" not in error
            finally:
                if owner.poll() is None:
                    owner.kill()
        # The suspended launcher can still hold its copy of both descriptors.
        lease = acquire_browser(tmp_path, {"headless": True, "timeout": 10000}, 10)
        try:
            with sync_playwright() as playwright:
                _context, page = lease.attach(playwright, 5)
                assert page.evaluate("location.hash") == f"#{lease.token}"
        finally:
            lease.close()
            _stop_owner(lease.owner_pid, tmp_path)


def test_launch_configuration_size_limit_includes_all_bytes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    options = {"user_data_dir": str(tmp_path)}
    frame = json.dumps(options).encode()
    monkeypatch.setattr(shared_browser, "_MAX_CONFIG_BYTES", len(frame))
    with tempfile.TemporaryFile() as stream:
        stream.write(frame)
        stream.seek(0)
        assert shared_browser._read_launch_configuration(stream.fileno()) == options
        stream.write(b" ")
        stream.seek(0)
        with pytest.raises(ValueError, match="configuration"):
            shared_browser._read_launch_configuration(stream.fileno())
    with pytest.raises(OzonError, match="size limit"):
        acquire_browser(tmp_path, {"locale": "en"}, 3)
    assert not _runtime_dir(tmp_path).with_suffix(".sock").exists()


def _slow_startup_owner(profile: Path) -> None:
    launch = BrowserType.launch_persistent_context
    pin = shared_browser._OwnerWatchdog.pin_browser

    def slow_launch(browser_type: BrowserType, **options: Any) -> BrowserContext:
        time.sleep(2.8)
        return launch(browser_type, **options)

    def slow_pin(watchdog: shared_browser._OwnerWatchdog, browser: Browser | None) -> None:
        time.sleep(2.8)
        pin(watchdog, browser)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(BrowserType, "launch_persistent_context", slow_launch)
        patch.setattr(shared_browser._OwnerWatchdog, "pin_browser", slow_pin)
        patch.setattr(shared_browser, "_IDLE_SECONDS", 0.5)
        shared_browser._serve(
            _runtime_dir(profile), {"headless": True, "user_data_dir": str(profile), "timeout": 5000}, threading.Event()
        )


def test_successful_launch_progress_resets_the_unleased_watchdog(tmp_path: Path) -> None:
    owner = multiprocessing.get_context("spawn").Process(target=_slow_startup_owner, args=(tmp_path,))
    owner.start()
    try:
        owner.join(15)
        assert owner.exitcode == 0
    finally:
        if owner.is_alive():
            owner.terminate()
            owner.join(5)

"""Authenticated local X server scoped to one shared browser owner."""

from __future__ import annotations

import os
import secrets
import select
import shutil
import subprocess  # ruff: ignore[suspicious-subprocess-import] - runs Xvfb and this module
import sys
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from ozon_mcp.errors import OzonError

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping
    from typing import BinaryIO


_STDERR_LIMIT = 8192


def _drain_stderr(stderr: BinaryIO, tail: bytearray) -> None:
    while chunk := stderr.read(_STDERR_LIMIT):
        tail.extend(chunk)
        del tail[: -(_STDERR_LIMIT + 1)]


def _startup_failure(tail: bytearray, message: str) -> OzonError:
    if len(tail) > _STDERR_LIMIT:
        # A partial first line could begin inside a credential.
        tail = tail.partition(b"\n")[2]
    lines = [line.strip() for line in tail.decode(errors="replace").splitlines() if line.strip()]
    detail = " ".join(lines[-6:])
    return OzonError(f"{message} {detail}" if detail else message)


@contextmanager
def private_display(base: Path, environment: Mapping[str, str] | None = None) -> Iterator[dict[str, str]]:
    executable = shutil.which("Xvfb")
    if executable is None:
        raise OzonError("Private display requires Xvfb on PATH.")
    authority = base.with_suffix(f".{uuid.uuid4().hex}.Xauthority")
    tail = bytearray()
    with subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed module
        [sys.executable, "-m", __name__, str(authority), executable],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    ) as helper:
        if helper.stdout is None or helper.stdin is None or helper.stderr is None:
            raise OzonError("Could not create the private Xvfb display pipes.")
        reader = threading.Thread(
            target=_drain_stderr, args=(helper.stderr, tail), daemon=True, name="ozon-xvfb-stderr"
        )
        reader.start()
        try:
            if select.select([helper.stdout], [], [], 5)[0]:
                number = os.read(helper.stdout.fileno(), 32).strip()
                if number.isdigit():
                    launch_env = dict(os.environ if environment is None else environment)
                    launch_env.pop("WAYLAND_DISPLAY", None)
                    launch_env.update(
                        DISPLAY=f":{number.decode('ascii')}", XAUTHORITY=str(authority), XDG_SESSION_TYPE="x11"
                    )
                    yield launch_env
                    return
                message = "Private Xvfb display failed to start."
            else:
                message = "Private Xvfb display did not start within five seconds."
        finally:
            helper.stdin.close()
            helper.wait()
            reader.join(timeout=2)
    raise _startup_failure(tail, message)


def _supervise(authority: Path, executable: str) -> None:
    # FamilyWild matches the display number that Xvfb will allocate with -displayfd.
    fields = (b"", b"", b"MIT-MAGIC-COOKIE-1", secrets.token_bytes(16))
    record = b"\xff\xff" + b"".join(len(field).to_bytes(2, "big") + field for field in fields)
    with os.fdopen(os.open(authority, os.O_WRONLY | os.O_EXCL | os.O_CREAT, 0o600), "wb") as auth:
        try:
            auth.write(record)
            auth.flush()
            with subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed Xvfb arguments
                [
                    executable,
                    "-displayfd",
                    "1",
                    "-auth",
                    str(authority),
                    "-nolisten",
                    "tcp",
                    "-screen",
                    "0",
                    "1920x1080x24",
                ],
                stdin=subprocess.DEVNULL,
            ) as server:
                # Xvfb holds stdout until exit. Close our copy so a failed startup signals EOF.
                os.close(sys.stdout.fileno())
                try:
                    sys.stdin.buffer.read(1)
                finally:
                    server.terminate()
                    try:
                        server.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        server.kill()
        finally:
            authority.unlink(missing_ok=True)


if __name__ == "__main__":
    _supervise(Path(sys.argv[1]), sys.argv[2])

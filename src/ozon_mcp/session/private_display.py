"""Authenticated local X server scoped to one shared browser owner."""

from __future__ import annotations

import os
import secrets
import select
import shutil
import subprocess  # ruff: ignore[suspicious-subprocess-import] - runs Xvfb and this module
import sys
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from ozon_mcp.errors import OzonError

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping
    from typing import BinaryIO


def _startup_failure(stderr: BinaryIO, message: str) -> OzonError:
    end = os.fstat(stderr.fileno()).st_size
    start = max(0, end - 8192)
    tail = os.pread(stderr.fileno(), end - start, start)
    if start:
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
    with (
        tempfile.TemporaryFile(dir=base.parent) as stderr,
        subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed module
            [sys.executable, "-m", __name__, str(authority), executable],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr,
        ) as helper,
    ):
        if helper.stdout is None or helper.stdin is None:
            raise OzonError("Could not create the private Xvfb display pipes.")
        try:
            if not select.select([helper.stdout], [], [], 5)[0]:
                raise _startup_failure(stderr, "Private Xvfb display did not start within five seconds.")
            number = os.read(helper.stdout.fileno(), 32).strip()
            if not number.isdigit():
                raise _startup_failure(stderr, "Private Xvfb display failed to start.")
            launch_env = dict(os.environ if environment is None else environment)
            launch_env.pop("WAYLAND_DISPLAY", None)
            launch_env.update(DISPLAY=f":{number.decode('ascii')}", XAUTHORITY=str(authority), XDG_SESSION_TYPE="x11")
            yield launch_env
        finally:
            helper.stdin.close()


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

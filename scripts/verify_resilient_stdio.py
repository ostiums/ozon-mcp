"""Check an installed launcher's public runtime or exercise supervised child recovery."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import signal
import sys
import tempfile
from pathlib import Path
from typing import Any

from scripts.verify_parallel_stdio import Client


def _child_pid(supervisor_pid: int) -> int | None:
    children = Path(f"/proc/{supervisor_pid}/task/{supervisor_pid}/children").read_text(encoding="utf-8").split()
    if len(children) != 1:
        return None
    child = int(children[0])
    command = Path(f"/proc/{child}/cmdline").read_bytes().split(b"\0")
    if command[1:3] != [b"-m", b"ozon_mcp"]:
        raise RuntimeError("Launcher child is not the expected Python MCP server")
    return child


async def _wait_for_reap(supervisor_pid: int, child: int) -> None:
    children = Path(f"/proc/{supervisor_pid}/task/{supervisor_pid}/children")
    async with asyncio.timeout(20):
        while True:
            pids = await asyncio.to_thread(children.read_text, encoding="utf-8")
            if str(child) not in pids.split():
                return
            await asyncio.sleep(0.05)


def _validated_health(health: dict[str, Any]) -> dict[str, Any]:
    if health.get("storefront") != "public":
        raise RuntimeError("Check-only verification requires public mode")
    if health.get("display_mode") not in {"private", "inherited"}:
        raise RuntimeError("Unexpected configured display mode")
    if health.get("browser_display") != "ready":
        reason = health.get("browser_error")
        safe = {"browser_launch_failed", "browser_probe_failed", "browser_probe_timeout", "profile_owner_timeout"}
        raise RuntimeError("Public browser/display probe failed: " + (reason if reason in safe else "unavailable"))
    if health.get("proxy_tcp") not in {"reachable", "not_configured"}:
        raise RuntimeError("Configured proxy TCP listener is unreachable or timed out")
    if health.get("upstream") != "not_tested":
        raise RuntimeError("Unexpected upstream probe result")
    version, commit = health.get("package_version"), health.get("git_commit")
    if version is not None and not (isinstance(version, str) and re.fullmatch(r"[0-9][0-9a-zA-Z.!+_-]{0,95}", version)):
        raise RuntimeError("Unexpected installed package version")
    if commit is not None and not (isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", commit)):
        raise RuntimeError("Unexpected installed Git revision")
    keys = ("display_mode", "browser_display", "proxy_tcp", "upstream", "package_version", "git_commit")
    return {name: health.get(name) for name in keys}


async def _check_only(client: Client) -> dict[str, Any]:
    try:
        await client.start()  # Includes tools/list.
        health = await client.call("runtime_health")
    except (RuntimeError, ValueError, KeyError, OSError, TimeoutError):
        raise RuntimeError("Launcher initialization or runtime_health failed. Check the installed revision.") from None
    local = _validated_health(health)
    try:
        status = await client.call("session_status")
    except (RuntimeError, ValueError, KeyError, OSError, TimeoutError):
        raise RuntimeError("session_status failed. Sign-in is unknown.") from None
    if (
        status.get("cart_enabled") is not True
        or status.get("writes_enabled") is not False
        or status.get("orders_enabled") is not False
    ):
        raise RuntimeError("Expected CART=1 WRITES=0 ORDERS=0")
    if not isinstance(status.get("signed_in"), bool):
        raise TypeError("session_status did not report the sign-in cookie")
    fields = {name: status[name] for name in ("signed_in", "cart_enabled", "writes_enabled", "orders_enabled")}
    return {"result": "PASS", **local, **fields}


async def verify(launcher: str, *, check_only: bool = False) -> None:
    with tempfile.TemporaryDirectory(prefix="ozon-resilience-check-") as directory:
        client = Client(launcher, "installed", Path(directory))
        if check_only:
            try:
                report = await _check_only(client)
            finally:
                await client.close(kill_on_timeout=False)
            if client.process is None or client.process.returncode != 0:
                raise RuntimeError("Verification launcher exited unsuccessfully")
            sys.stdout.write(json.dumps(report) + "\n")
            return
        try:
            await client.start()
            before = await client.call("session_status")
            if client.process is None:
                raise RuntimeError("Launcher did not start")
            supervisor_pid = client.process.pid
            child = _child_pid(supervisor_pid)
            if child is None:
                raise RuntimeError("Launcher does not have exactly one MCP child")
            descriptor = os.pidfd_open(child)
            try:
                signal.pidfd_send_signal(descriptor, signal.SIGKILL)
            finally:
                os.close(descriptor)
            await _wait_for_reap(supervisor_pid, child)
            listed = await client.request("tools/list", {})
            replacement = _child_pid(supervisor_pid)
            if replacement is None or replacement == child:
                raise RuntimeError("Request did not start a replacement MCP child")
            after = await client.call("session_status")
            for name in ("signed_in", "cart_enabled", "writes_enabled", "orders_enabled"):
                if after[name] != before[name]:
                    raise RuntimeError(f"Session field changed after child restart: {name}")
            if not after["cart_enabled"] or after["writes_enabled"] or after["orders_enabled"]:
                raise RuntimeError("Expected CART=1 WRITES=0 ORDERS=0")
            launcher_bytes = await asyncio.to_thread(Path(launcher).read_bytes)
            sys.stdout.write(
                json.dumps({
                    "result": "PASS",
                    "supervisor_pid": supervisor_pid,
                    "killed_child": child,
                    "replacement_child": replacement,
                    "tools": len(listed["tools"]),
                    "signed_in": after["signed_in"],
                    "cart_enabled": after["cart_enabled"],
                    "writes_enabled": after["writes_enabled"],
                    "orders_enabled": after["orders_enabled"],
                    "launcher_sha256": hashlib.sha256(launcher_bytes).hexdigest(),
                })
                + "\n"
            )
        finally:
            await client.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("launcher")
    parser.add_argument("--check-only", action="store_true", help="Check local public runtime without fault injection")
    args = parser.parse_args()
    asyncio.run(verify(args.launcher, check_only=args.check_only))


if __name__ == "__main__":
    main()

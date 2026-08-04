#!/usr/bin/env python3
"""Read and report Codex's current weekly rate-limit window."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator, Mapping
from datetime import datetime, timezone
from typing import Any


WEEKLY_WINDOW_MINS = 10080
REQUEST_TIMEOUT_SECONDS = 30
CODEX_BUNDLED_PATHS = (
    "/Applications/ChatGPT.app/Contents/Resources/codex",
)


def find_codex_executable() -> str:
    codex_on_path = shutil.which("codex")
    if codex_on_path:
        return codex_on_path

    if sys.platform == "darwin":
        for candidate in CODEX_BUNDLED_PATHS:
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate

        checked_paths = ", ".join(CODEX_BUNDLED_PATHS)
        raise RuntimeError(
            "Could not find the 'codex' executable on PATH or at the bundled "
            f"macOS ChatGPT path: {checked_paths}"
        )

    raise RuntimeError("Could not find the 'codex' executable on PATH")


def send_message(process: subprocess.Popen[str], message: Mapping[str, Any]) -> None:
    process.stdin.write(json.dumps(message, separators=(",", ":")) + "\n")
    process.stdin.flush()


def read_response(process: subprocess.Popen[str], request_id: int) -> dict[str, Any]:
    """Read JSON-RPC messages until the response for request_id arrives."""
    while True:
        line = process.stdout.readline()
        if not line:
            stderr = process.stderr.read().strip()
            detail = f" stderr: {stderr}" if stderr else ""
            raise RuntimeError(
                f"codex app-server exited before responding to request {request_id}.{detail}"
            )

        try:
            message = json.loads(line)
        except json.JSONDecodeError as error:
            raise RuntimeError(f"Invalid JSON from codex app-server: {line!r}") from error

        if message.get("id") != request_id:
            continue

        if "error" in message:
            raise RuntimeError(f"JSON-RPC request {request_id} failed: {message['error']}")
        if "result" not in message:
            raise RuntimeError(f"JSON-RPC response {request_id} has no result: {message}")
        return message["result"]


def mappings(value: Any) -> Iterator[Mapping[str, Any]]:
    if isinstance(value, Mapping):
        yield value
        for child in value.values():
            yield from mappings(child)
    elif isinstance(value, list):
        for child in value:
            yield from mappings(child)


def find_weekly_window(rate_limits_result: Any) -> Mapping[str, Any]:
    for candidate in mappings(rate_limits_result):
        if candidate.get("windowDurationMins") == WEEKLY_WINDOW_MINS:
            return candidate
    raise RuntimeError(
        "Weekly rate-limit window not found: no windowDurationMins=10080 was returned"
    )


def first_present(window: Mapping[str, Any], *names: str) -> Any:
    for name in names:
        if name in window:
            return window[name]
    names_text = ", ".join(names)
    raise RuntimeError(f"Weekly rate-limit window is missing required field(s): {names_text}")


def format_reset_time(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(value, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, str):
        return value
    raise RuntimeError(f"Weekly reset time is not a supported value: {value!r}")


def main() -> int:
    process = None

    try:
        codex_executable = find_codex_executable()
        process = subprocess.Popen(
            [codex_executable, "app-server", "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )

        send_message(
            process,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "clientInfo": {
                        "name": "codex-weekly-limit-checker",
                        "title": "Codex Weekly Limit Checker",
                        "version": "1.0.0",
                    },
                    "capabilities": {"experimentalApi": True},
                },
            },
        )
        read_response(process, 1)

        send_message(
            process,
            {"jsonrpc": "2.0", "method": "initialized", "params": {}},
        )

        send_message(
            process,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "account/rateLimits/read",
                "params": {},
            },
        )
        result = read_response(process, 2)
        weekly_window = find_weekly_window(result)

        used_percent = first_present(weekly_window, "usedPercent", "used_percent")
        resets_at = first_present(weekly_window, "resetsAt", "resets_at")
        if not isinstance(used_percent, (int, float)) or isinstance(used_percent, bool):
            raise RuntimeError(f"Weekly used percent is not numeric: {used_percent!r}")

        remaining_percent = 100 - used_percent
        print("Codex weekly rate limit (7 days):")
        print(f"- used_percent: {used_percent:g}%")
        print(f"- remaining_percent: {remaining_percent:g}%")
        print(f"- resets_at: {format_reset_time(resets_at)}")
        return 0
    except (BrokenPipeError, OSError, RuntimeError, ValueError, TypeError) as error:
        print(f"ERROR: unable to retrieve Codex weekly rate limit: {error}", file=sys.stderr)
        return 1
    finally:
        if process is not None:
            if process.stdin:
                process.stdin.close()
            try:
                process.terminate()
                process.wait(timeout=REQUEST_TIMEOUT_SECONDS)
            except (OSError, subprocess.TimeoutExpired):
                process.kill()
                process.wait()


if __name__ == "__main__":
    raise SystemExit(main())

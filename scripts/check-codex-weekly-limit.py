#!/usr/bin/env python3
"""Check Codex weekly usage and enforce the optional project guard."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Sequence, TextIO


WEEKLY_WINDOW_MINS = 10080
REQUEST_TIMEOUT_SECONDS = 30
DEFAULT_CHECK_INTERVAL_SECONDS = 300
LOCK_TIMEOUT_SECONDS = 5
STALE_LOCK_SECONDS = 60
CONFIG_RELATIVE_PATH = Path(".codex") / "codex-weekly-limit-guard.json"
CACHE_FILENAME = "weekly-rate-limit-cache.json"
LOCK_FILENAME = "weekly-rate-limit-cache.lock"
STATE_DIRECTORY = "paused-sessions"
CODEX_BUNDLED_PATHS = (
    "/Applications/ChatGPT.app/Contents/Resources/codex",
)


class CheckerError(RuntimeError):
    """Base error for safe, user-visible checker failures."""


class ConfigurationError(CheckerError):
    """Raised when the project guard configuration is invalid."""


class RetrievalError(CheckerError):
    """Raised when current Codex usage cannot be retrieved."""


class GuardConfig:
    """Validated project-local guard settings."""

    def __init__(
        self,
        enabled: bool,
        threshold: Optional[float],
        check_interval_seconds: float,
        path: Optional[Path],
    ) -> None:
        self.enabled = enabled
        self.threshold = threshold
        self.check_interval_seconds = check_interval_seconds
        self.path = path


def is_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def clean_number(value: float) -> Any:
    rounded = round(float(value), 10)
    if rounded.is_integer():
        return int(rounded)
    return rounded


def validate_percentage(value: Any, label: str) -> Any:
    if not is_number(value) or not 0 <= float(value) <= 100:
        raise CheckerError("%s must be a number from 0 through 100" % label)
    return clean_number(float(value))


def find_codex_executable(
    which: Callable[[str], Optional[str]] = shutil.which,
    platform: str = sys.platform,
    isfile: Callable[[str], bool] = os.path.isfile,
    access: Callable[[str, int], bool] = os.access,
) -> str:
    codex_on_path = which("codex")
    if codex_on_path:
        return codex_on_path

    if platform == "darwin":
        for candidate in CODEX_BUNDLED_PATHS:
            if isfile(candidate) and access(candidate, os.X_OK):
                return candidate
        raise RetrievalError(
            "Codex was not found on PATH or in the standard ChatGPT app location"
        )

    raise RetrievalError("Codex was not found on PATH")


def build_codex_command(codex_executable: str) -> Sequence[str]:
    return [codex_executable, "app-server", "--stdio"]


def send_message(process: Any, message: Mapping[str, Any]) -> None:
    if process.stdin is None:
        raise RetrievalError("Codex app-server did not provide a writable input stream")
    process.stdin.write(json.dumps(message, separators=(",", ":")) + "\n")
    process.stdin.flush()


def readline_with_timeout(stream: TextIO, timeout: float) -> str:
    result_queue = queue.Queue()  # type: queue.Queue

    def read_line() -> None:
        try:
            result_queue.put((True, stream.readline()))
        except BaseException as error:  # The reader must always notify the waiting thread.
            result_queue.put((False, error))

    reader = threading.Thread(target=read_line)
    reader.daemon = True
    reader.start()
    try:
        succeeded, result = result_queue.get(timeout=timeout)
    except queue.Empty:
        raise RetrievalError("Codex app-server did not respond within %s seconds" % timeout)
    if not succeeded:
        raise RetrievalError("Codex app-server output could not be read")
    return result


def read_response(process: Any, request_id: int) -> Any:
    """Read JSON-RPC messages until the response for request_id arrives."""
    if process.stdout is None:
        raise RetrievalError("Codex app-server did not provide a readable output stream")

    while True:
        line = readline_with_timeout(process.stdout, REQUEST_TIMEOUT_SECONDS)
        if not line:
            raise RetrievalError(
                "Codex app-server exited before responding to request %s" % request_id
            )
        try:
            message = json.loads(line)
        except (TypeError, ValueError):
            raise RetrievalError("Codex app-server returned invalid JSON")
        if not isinstance(message, Mapping) or message.get("id") != request_id:
            continue
        if "error" in message:
            raise RetrievalError(
                "Codex app-server reported an error for request %s" % request_id
            )
        if "result" not in message:
            raise RetrievalError(
                "Codex app-server response %s did not include a result" % request_id
            )
        return message["result"]


def mappings(value: Any) -> Iterator[Mapping[str, Any]]:
    if isinstance(value, Mapping):
        yield value
        for child in value.values():
            for nested in mappings(child):
                yield nested
    elif isinstance(value, list):
        for child in value:
            for nested in mappings(child):
                yield nested


def find_weekly_window(rate_limits_result: Any) -> Mapping[str, Any]:
    for candidate in mappings(rate_limits_result):
        duration = candidate.get(
            "windowDurationMins", candidate.get("window_duration_mins")
        )
        if duration == WEEKLY_WINDOW_MINS:
            return candidate
    raise CheckerError(
        "The Codex response did not include the seven-day weekly usage window"
    )


def first_present(window: Mapping[str, Any], *names: str) -> Any:
    for name in names:
        if name in window:
            return window[name]
    raise CheckerError(
        "The weekly usage window is missing the required %s field"
        % " or ".join(names)
    )


def format_reset_time(value: Any) -> str:
    if is_number(value):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
        except (OverflowError, OSError, ValueError):
            raise CheckerError("The weekly reset time is outside the supported range")
    if isinstance(value, str) and value.strip():
        return value.strip()
    raise CheckerError("The weekly reset time is missing or malformed")


def utc_timestamp(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def usage_from_window(
    weekly_window: Mapping[str, Any],
    checked_at_epoch: Optional[float] = None,
    source: str = "fresh",
) -> Dict[str, Any]:
    used = validate_percentage(
        first_present(weekly_window, "usedPercent", "used_percent"),
        "Weekly used percentage",
    )
    reset = format_reset_time(first_present(weekly_window, "resetsAt", "resets_at"))
    checked_epoch = time.time() if checked_at_epoch is None else checked_at_epoch
    return {
        "status": "success",
        "used_percent": used,
        "remaining_percent": clean_number(100 - float(used)),
        "resets_at": reset,
        "checked_at": utc_timestamp(checked_epoch),
        "checked_at_epoch": checked_epoch,
        "source": source,
    }


def close_process(process: Any) -> None:
    try:
        if process.stdin is not None:
            process.stdin.close()
    except OSError:
        pass

    try:
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=REQUEST_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired):
        try:
            process.kill()
            process.wait(timeout=REQUEST_TIMEOUT_SECONDS)
        except (OSError, subprocess.TimeoutExpired):
            pass


def retrieve_weekly_usage(
    codex_executable: Optional[str] = None,
    popen_factory: Callable[..., Any] = subprocess.Popen,
    now_fn: Callable[[], float] = time.time,
) -> Dict[str, Any]:
    process = None
    try:
        executable = codex_executable or find_codex_executable()
        process = popen_factory(
            build_codex_command(executable),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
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
                        "title": "Codex Weekly Limit Guard",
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
        return usage_from_window(
            find_weekly_window(result), checked_at_epoch=now_fn(), source="fresh"
        )
    except CheckerError:
        raise
    except (BrokenPipeError, OSError, TypeError, ValueError) as error:
        raise RetrievalError("Codex usage could not be retrieved: %s" % error)
    finally:
        if process is not None:
            close_process(process)


def find_guard_config_path(cwd: str) -> Optional[Path]:
    try:
        current = Path(cwd).expanduser().resolve()
    except (OSError, RuntimeError):
        raise ConfigurationError("The current project directory could not be resolved")
    if not current.is_dir():
        current = current.parent

    try:
        home = Path.home().resolve()
    except (OSError, RuntimeError):
        home = None

    while True:
        if home is not None and current == home:
            return None
        candidate = current / CONFIG_RELATIVE_PATH
        if candidate.is_file():
            return candidate
        if (current / ".git").exists() or current.parent == current:
            return None
        current = current.parent


def load_guard_config(cwd: str) -> GuardConfig:
    config_path = find_guard_config_path(cwd)
    if config_path is None:
        return GuardConfig(False, None, DEFAULT_CHECK_INTERVAL_SECONDS, None)
    try:
        with config_path.open("r", encoding="utf-8") as config_file:
            payload = json.load(config_file)
    except (OSError, TypeError, ValueError):
        raise ConfigurationError(
            "The project guard file is not readable valid JSON"
        )
    if not isinstance(payload, Mapping):
        raise ConfigurationError("The project guard file must contain a JSON object")

    enabled = payload.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ConfigurationError("'enabled' must be true or false")

    if not enabled:
        disabled_threshold = payload.get("remaining_threshold_percent")
        if not is_number(disabled_threshold) or not 0 <= float(disabled_threshold) <= 100:
            disabled_threshold = None
        else:
            disabled_threshold = clean_number(float(disabled_threshold))
        disabled_interval = payload.get(
            "check_interval_seconds", DEFAULT_CHECK_INTERVAL_SECONDS
        )
        if not is_number(disabled_interval) or float(disabled_interval) <= 0:
            disabled_interval = DEFAULT_CHECK_INTERVAL_SECONDS
        return GuardConfig(
            False,
            disabled_threshold,
            float(disabled_interval),
            config_path,
        )

    threshold_value = payload.get("remaining_threshold_percent")
    threshold = None
    if threshold_value is not None:
        try:
            threshold = validate_percentage(
                threshold_value, "'remaining_threshold_percent'"
            )
        except CheckerError as error:
            raise ConfigurationError(str(error))
    if enabled and threshold is None:
        raise ConfigurationError(
            "'remaining_threshold_percent' is required when protection is enabled"
        )

    interval = payload.get(
        "check_interval_seconds", DEFAULT_CHECK_INTERVAL_SECONDS
    )
    if not is_number(interval) or float(interval) <= 0:
        raise ConfigurationError("'check_interval_seconds' must be greater than zero")
    return GuardConfig(
        enabled,
        threshold,
        float(interval),
        config_path,
    )


class FileLock:
    """Small cross-platform lock based on exclusive file creation."""

    def __init__(
        self,
        path: Path,
        timeout: float = LOCK_TIMEOUT_SECONDS,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self.path = path
        self.timeout = timeout
        self.now_fn = now_fn
        self.file_descriptor = None  # type: Optional[int]

    def __enter__(self) -> "FileLock":
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                self.file_descriptor = os.open(
                    str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600
                )
                try:
                    os.write(
                        self.file_descriptor,
                        ("%s %.6f\n" % (os.getpid(), self.now_fn())).encode("ascii"),
                    )
                except OSError:
                    os.close(self.file_descriptor)
                    self.file_descriptor = None
                    try:
                        self.path.unlink()
                    except OSError:
                        pass
                    raise
                return self
            except FileExistsError:
                try:
                    age = self.now_fn() - self.path.stat().st_mtime
                    if age > STALE_LOCK_SECONDS:
                        self.path.unlink()
                        continue
                except FileNotFoundError:
                    continue
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    raise RetrievalError(
                        "Another weekly usage check did not release the cache lock"
                    )
                time.sleep(0.05)
            except OSError as error:
                raise RetrievalError("The usage cache could not be locked: %s" % error)

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        if self.file_descriptor is not None:
            try:
                os.close(self.file_descriptor)
            except OSError:
                pass
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass


def atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    file_descriptor, temporary_name = tempfile.mkstemp(
        prefix=".%s." % path.name,
        suffix=".tmp",
        dir=str(path.parent),
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(file_descriptor, "w", encoding="utf-8") as output_file:
            json.dump(
                payload,
                output_file,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
            output_file.write("\n")
            output_file.flush()
            os.fsync(output_file.fileno())
        os.replace(str(temporary_path), str(path))
    except BaseException:
        try:
            temporary_path.unlink()
        except (FileNotFoundError, OSError):
            pass
        raise


def read_json_object(path: Path) -> Optional[Dict[str, Any]]:
    try:
        with path.open("r", encoding="utf-8") as input_file:
            payload = json.load(input_file)
    except (FileNotFoundError, OSError, TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    return payload


def valid_cached_usage(payload: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(payload, Mapping) or payload.get("status") != "success":
        return None
    try:
        used = validate_percentage(payload.get("used_percent"), "Cached used percentage")
        remaining = validate_percentage(
            payload.get("remaining_percent"), "Cached remaining percentage"
        )
        reset = format_reset_time(payload.get("resets_at"))
    except CheckerError:
        return None
    if abs((float(used) + float(remaining)) - 100) > 0.000001:
        return None
    checked_at = payload.get("checked_at")
    checked_epoch = payload.get("checked_at_epoch")
    if not isinstance(checked_at, str) or not is_number(checked_epoch):
        return None
    return {
        "status": "success",
        "used_percent": used,
        "remaining_percent": remaining,
        "resets_at": reset,
        "checked_at": checked_at,
        "checked_at_epoch": float(checked_epoch),
        "source": payload.get("source", "cache"),
    }


def cached_usage(
    cache_payload: Optional[Mapping[str, Any]],
    interval_seconds: float,
    now_epoch: float,
) -> Optional[Dict[str, Any]]:
    if not isinstance(cache_payload, Mapping):
        return None
    usage = valid_cached_usage(cache_payload.get("usage"))
    checked_epoch = cache_payload.get("checked_at_epoch")
    if usage is None or not is_number(checked_epoch):
        return None
    age = now_epoch - float(checked_epoch)
    if age < 0 or age > interval_seconds:
        return None
    usage["source"] = "cache"
    return usage


def stale_cached_usage(
    cache_payload: Optional[Mapping[str, Any]],
) -> Optional[Dict[str, Any]]:
    if not isinstance(cache_payload, Mapping):
        return None
    usage = valid_cached_usage(cache_payload.get("usage"))
    if usage is not None:
        usage["source"] = "stale_cache"
    return usage


def require_plugin_data(plugin_data: Optional[str]) -> Path:
    if not plugin_data:
        raise RetrievalError("Codex did not provide the plugin data directory")
    data_path = Path(plugin_data).expanduser()
    try:
        data_path.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise RetrievalError("The plugin data directory is not writable: %s" % error)
    return data_path


def usage_for_hook(
    config: GuardConfig,
    plugin_data: Path,
    retriever: Callable[[], Dict[str, Any]],
    now_fn: Callable[[], float] = time.time,
) -> Dict[str, Any]:
    cache_path = plugin_data / CACHE_FILENAME
    lock_path = plugin_data / LOCK_FILENAME
    with FileLock(lock_path, now_fn=now_fn):
        now_epoch = now_fn()
        cache_payload = read_json_object(cache_path)
        fresh_cache = cached_usage(
            cache_payload, config.check_interval_seconds, now_epoch
        )
        if fresh_cache is not None:
            return fresh_cache
        stale_usage = stale_cached_usage(cache_payload)
        try:
            usage = valid_cached_usage(retriever())
            if usage is None:
                raise RetrievalError("The checker returned malformed usage data")
            usage["source"] = "fresh"
            cache_document = {
                "schema_version": 1,
                "checked_at_epoch": usage["checked_at_epoch"],
                "usage": usage,
            }
            atomic_write_json(cache_path, cache_document)
            return usage
        except CheckerError as error:
            return {
                "status": "retrieval_error",
                "error": str(error),
                "last_known": stale_usage,
            }
        except (OSError, TypeError, ValueError) as error:
            return {
                "status": "retrieval_error",
                "error": "Codex usage could not be retrieved: %s" % error,
                "last_known": stale_usage,
            }


def evaluate_guard_outcome(
    outcome: Mapping[str, Any], threshold: Any
) -> Dict[str, Any]:
    """Distinguish success, threshold, and retrieval outcomes."""
    evaluated = dict(outcome)
    if evaluated.get("status") != "success":
        return evaluated
    if float(evaluated["remaining_percent"]) <= float(threshold):
        evaluated["status"] = "threshold_reached"
        evaluated["remaining_threshold_percent"] = threshold
    return evaluated


def session_state_path(plugin_data: Path, session_id: str) -> Path:
    session_hash = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
    return plugin_data / STATE_DIRECTORY / (session_hash + ".json")


def read_pause_state(plugin_data: Path, session_id: str) -> Optional[Dict[str, Any]]:
    return read_json_object(session_state_path(plugin_data, session_id))


def write_pause_state(plugin_data: Path, session_id: str, reason: str) -> None:
    atomic_write_json(
        session_state_path(plugin_data, session_id),
        {"paused": True, "reason": reason, "paused_at_epoch": time.time()},
    )


def clear_pause_state(plugin_data: Path, session_id: str) -> None:
    try:
        session_state_path(plugin_data, session_id).unlink()
    except (FileNotFoundError, OSError):
        pass


def display_percent(value: Any) -> str:
    return "%g" % float(value)


def threshold_reason(usage: Mapping[str, Any], threshold: Any) -> str:
    return (
        "Codex weekly usage protection stopped work: %s%% remains, at or below "
        "the configured %s%% threshold. The weekly limit resets at %s. Stop work "
        "and report the situation."
        % (
            display_percent(usage["remaining_percent"]),
            display_percent(threshold),
            usage["resets_at"],
        )
    )


def retrieval_error_reason(outcome: Mapping[str, Any], threshold: Any) -> str:
    detail = (
        "Codex weekly usage protection stopped work because the current usage "
        "check failed while the configured %s%% remaining threshold is enabled: %s."
        % (display_percent(threshold), outcome.get("error", "unknown checker error"))
    )
    last_known = outcome.get("last_known")
    if isinstance(last_known, Mapping):
        detail += (
            " The stale last-known value was %s%% remaining and its reset time was %s; "
            "it was not used as a successful current check."
            % (
                display_percent(last_known.get("remaining_percent")),
                last_known.get("resets_at"),
            )
        )
    return detail + " Stop work and report the checker failure."


def configuration_error_reason(error: BaseException) -> str:
    return (
        "Codex weekly usage protection stopped work because its project "
        "configuration is invalid: %s. The configured threshold could not be "
        "validated. Stop work and report the configuration problem."
        % error
    )


def stopped_hook_response(event_name: str, reason: str) -> Dict[str, Any]:
    if event_name == "PreToolUse":
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        }
    if event_name in ("SessionStart", "Stop"):
        return {
            "continue": False,
            "stopReason": reason,
            "systemMessage": reason,
        }
    return {}


def active_context_response(usage: Mapping[str, Any], threshold: Any) -> Dict[str, Any]:
    source_text = "fresh data" if usage.get("source") == "fresh" else "valid cached data"
    context = (
        "Codex weekly usage protection is active. %s%% remains; the stop threshold "
        "is %s%%. The weekly limit resets at %s. This safe-boundary check used %s."
        % (
            display_percent(usage["remaining_percent"]),
            display_percent(threshold),
            usage["resets_at"],
            source_text,
        )
    )
    return {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": context,
        }
    }


def handle_hook_event(
    event: Mapping[str, Any],
    plugin_data_value: Optional[str],
    retriever: Callable[[], Dict[str, Any]] = retrieve_weekly_usage,
    now_fn: Callable[[], float] = time.time,
) -> Dict[str, Any]:
    event_name = event.get("hook_event_name")
    if event_name not in ("SessionStart", "PreToolUse", "Stop"):
        return {}
    cwd = event.get("cwd")
    if not isinstance(cwd, str) or not cwd:
        return stopped_hook_response(
            event_name,
            configuration_error_reason(
                ConfigurationError("The hook event did not include a project directory")
            ),
        )
    session_id = event.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return stopped_hook_response(
            event_name,
            configuration_error_reason(
                ConfigurationError("The hook event did not include a session id")
            ),
        )

    try:
        config = load_guard_config(cwd)
    except ConfigurationError as error:
        return stopped_hook_response(event_name, configuration_error_reason(error))
    if not config.enabled:
        if plugin_data_value:
            clear_pause_state(Path(plugin_data_value), session_id)
        return {}

    try:
        plugin_data = require_plugin_data(plugin_data_value)
    except RetrievalError as error:
        reason = retrieval_error_reason(
            {"status": "retrieval_error", "error": str(error)}, config.threshold
        )
        return stopped_hook_response(event_name, reason)

    if event_name == "Stop":
        pause_state = read_pause_state(plugin_data, session_id)
        if pause_state and pause_state.get("paused"):
            reason = pause_state.get("reason")
            if isinstance(reason, str) and reason:
                return stopped_hook_response(event_name, reason)
        return {}

    try:
        outcome = usage_for_hook(config, plugin_data, retriever, now_fn=now_fn)
    except CheckerError as error:
        outcome = {"status": "retrieval_error", "error": str(error)}

    if outcome.get("status") != "success":
        reason = retrieval_error_reason(outcome, config.threshold)
        try:
            write_pause_state(plugin_data, session_id, reason)
        except OSError:
            reason += " The per-session pause state could not be saved."
        return stopped_hook_response(event_name, reason)

    outcome = evaluate_guard_outcome(outcome, config.threshold)
    if outcome.get("status") == "threshold_reached":
        reason = threshold_reason(outcome, config.threshold)
        try:
            write_pause_state(plugin_data, session_id, reason)
        except OSError:
            reason += " The per-session pause state could not be saved."
        return stopped_hook_response(event_name, reason)

    clear_pause_state(plugin_data, session_id)
    if event_name == "SessionStart":
        return active_context_response(outcome, config.threshold)
    return {}


def friendly_reset_time(value: str) -> str:
    try:
        parse_value = value[:-1] + "+00:00" if value.endswith("Z") else value
        parsed = datetime.fromisoformat(parse_value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        parsed = parsed.astimezone(timezone.utc)
        months = (
            "Jan",
            "Feb",
            "Mar",
            "Apr",
            "May",
            "Jun",
            "Jul",
            "Aug",
            "Sep",
            "Oct",
            "Nov",
            "Dec",
        )
        return "%s %s, %s at %s UTC" % (
            months[parsed.month - 1],
            parsed.day,
            parsed.year,
            parsed.strftime("%H:%M"),
        )
    except (TypeError, ValueError):
        return value


def public_usage(usage: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "status": usage["status"],
        "used_percent": usage["used_percent"],
        "remaining_percent": usage["remaining_percent"],
        "resets_at": usage["resets_at"],
        "checked_at": usage["checked_at"],
    }


def print_human_usage(usage: Mapping[str, Any], stdout: TextIO) -> None:
    stdout.write("Codex weekly usage\n")
    stdout.write("Used: %s%%\n" % display_percent(usage["used_percent"]))
    stdout.write("Remaining: %s%%\n" % display_percent(usage["remaining_percent"]))
    stdout.write("Resets: %s\n" % friendly_reset_time(usage["resets_at"]))


def parse_args(argv: Optional[Sequence[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Check Codex weekly usage and run the optional lifecycle guard."
    )
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--json", action="store_true", help="print machine-readable JSON")
    modes.add_argument(
        "--hook", action="store_true", help="read a Codex hook event from standard input"
    )
    return parser.parse_args(argv)


def main(
    argv: Optional[Sequence[str]] = None,
    stdin: TextIO = sys.stdin,
    stdout: TextIO = sys.stdout,
    stderr: TextIO = sys.stderr,
    retriever: Callable[[], Dict[str, Any]] = retrieve_weekly_usage,
    environ: Mapping[str, str] = os.environ,
) -> int:
    args = parse_args(argv)
    if args.hook:
        try:
            event = json.load(stdin)
            if not isinstance(event, Mapping):
                raise ValueError("hook input must be a JSON object")
            response = handle_hook_event(
                event,
                environ.get("PLUGIN_DATA"),
                retriever=retriever,
            )
        except (OSError, TypeError, ValueError) as error:
            stderr.write("Weekly usage hook input error: %s\n" % error)
            response = {}
        stdout.write(json.dumps(response, sort_keys=True, separators=(",", ":")) + "\n")
        return 0

    try:
        usage = retriever()
        validated_usage = valid_cached_usage(usage)
        if validated_usage is None:
            raise RetrievalError("The checker returned malformed usage data")
        validated_usage["source"] = "fresh"
        if args.json:
            stdout.write(
                json.dumps(public_usage(validated_usage), sort_keys=True) + "\n"
            )
        else:
            print_human_usage(validated_usage, stdout)
        return 0
    except (CheckerError, OSError, TypeError, ValueError) as error:
        if args.json:
            stdout.write(
                json.dumps(
                    {"status": "retrieval_error", "error": str(error)},
                    sort_keys=True,
                )
                + "\n"
            )
        else:
            stderr.write(
                "I couldn't read the current Codex weekly usage: %s\n" % error
            )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

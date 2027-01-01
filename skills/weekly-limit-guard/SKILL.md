---
name: weekly-limit-guard
description: Check current Codex weekly usage and reset time, enable or disable project-local long-task protection, set or change a remaining-usage threshold, and run long work with a weekly usage safety margin. Use when users ask how much Codex weekly usage remains, when the weekly limit resets, to protect or pause a task at a percentage, to change or disable that protection, or to keep a long task within a usage margin.
---

# Weekly Limit Guard

Use natural language with the user. Do not require them to know helper commands or configuration paths.

## Locate the bundled helper

Resolve the plugin root as the parent of the `skills` directory that contains this file. The helper is at `scripts/check-codex-weekly-limit.py` inside that root. Resolve it to an absolute path before running it.

Use `python3 <absolute-helper-path> --json` on macOS and Linux. Use `py -3 <absolute-helper-path> --json` on Windows.

## Check current usage

Run the helper every time the user explicitly asks for current usage or the current reset time. This path always requests fresh data and does not use the hook cache.

On success, report only the used percentage, remaining percentage, and reset time in clear prose. On failure, say that the current check did not succeed and explain the helper's plain-language error. Never present old values as current and never claim a successful check without a successful helper result.

## Configure long-task protection

Store protection settings in `.codex/codex-weekly-limit-guard.json` at the project root. Find the project root with `git rev-parse --show-toplevel` when available; otherwise use the active workspace root. Do not write this file into the plugin directory.

Before editing the file, tell the user in one sentence exactly what will change. The file contains no secrets and may be committed when a team wants shared behavior.

Use this shape:

```json
{
  "enabled": true,
  "remaining_threshold_percent": 20,
  "check_interval_seconds": 300
}
```

Follow these rules:

- Ask for a threshold only when the user did not provide one.
- Accept a threshold only when it is a number from 0 through 100, inclusive.
- Use a five-minute check interval unless the user asks for another positive interval.
- When enabling protection, write `enabled: true`, the effective threshold, and the effective interval.
- When changing a threshold or interval, preserve the current enabled state unless the user also asks to change it.
- When disabling protection, set `enabled` to `false` and preserve valid threshold and interval values. If the file is absent, explain that protection is already off and do not create it.
- After any change, confirm the effective enabled state, threshold, and check interval.

After enabling protection, run one fresh usage check. If remaining usage is already at or below the threshold, stop immediately at this safe boundary and report the remaining percentage and reset time.

## Respond when protection stops work

Treat a hook denial or a guard pause as a safe-boundary stop. Do not describe it as suspending a running command, killing a process, or creating a resumable paused process.

When the threshold is reached:

1. Stop further supported tool actions.
2. State the remaining percentage, configured threshold, and reset time.
3. Summarize completed work and clearly list remaining work.
4. Leave unfinished goals or tasks unfinished. Never mark them complete merely because the guard stopped work.

When the checker fails while protection is enabled, stop by default. Explain that no fresh or valid cached value was available, summarize completed and remaining work, and do not invent a remaining percentage or reset time.

## Guardrail limits

Explain when relevant that hooks run at Codex lifecycle boundaries. They do not interrupt a command that is already running. Hosted tools and some specialized tool paths may bypass local tool hooks, so protection is a strong guardrail, not a security boundary.

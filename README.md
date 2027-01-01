# Codex Weekly Limit Guard

Codex Weekly Limit Guard is a small Codex plugin that answers questions about your current weekly usage and can stop protected long-running work before the remaining allowance falls below a limit you choose.

Ask naturally:

> How much Codex weekly usage do I have left?

or:

> Protect this task and stop when I have 20% remaining.

The plugin reports the used percentage, remaining percentage, and reset time without exposing account responses, credentials, tokens, or transcripts.

## Requirements

- Python 3.7 or newer
- A signed-in Codex installation
- The ChatGPT desktop app with Codex and local plugins available
- `codex` on `PATH`, or the standard bundled Codex executable in the macOS ChatGPT app

The helper supports macOS, Linux, and Windows. The macOS bundled executable is used only when `codex` is not on `PATH`.

## Install and enable

This repository is already the plugin folder. A beginner-friendly local installation is:

1. Download or clone this repository and keep the folder named `codex-weekly-limit-checker`.
2. Open Codex in the ChatGPT desktop app.
3. Give Codex this exact prompt, replacing the example path with the absolute path to this folder:

   > Use $plugin-creator to add the existing local plugin at /absolute/path/codex-weekly-limit-checker to my personal marketplace. Do not change the plugin files.

4. Refresh or restart the ChatGPT desktop app.
5. Open Plugins, choose the personal marketplace, install `Codex Weekly Limit Guard`, and make sure it is enabled.
6. Start a new Codex task so the bundled skill and hooks are loaded.

The repository itself does not modify your personal marketplace or install anything globally.

## Review and trust the hooks

The plugin includes command hooks, so Codex requires explicit review before they can run. Installing or enabling the plugin does not automatically trust them.

In the new task:

1. Enter `/hooks`.
2. Review the `SessionStart`, `PreToolUse`, and `Stop` commands from this plugin.
3. Confirm that each command runs only `scripts/check-codex-weekly-limit.py --hook` with Python.
4. Trust the definitions if they match this repository.

Codex records trust against the hook definition. A changed hook is skipped until it is reviewed again.

## Check weekly usage

Try either prompt:

> How much Codex weekly usage do I have left?

> When does my Codex weekly limit reset?

An explicit current-usage request always performs a fresh check. A successful response is concise:

```text
Codex weekly usage
Used: 37%
Remaining: 63%
Resets: Aug 15, 2026 at 09:35 UTC
```

## Protect a long task

Start with a natural-language request:

> Protect this task and stop when I have 20% remaining.

Codex explains the project setting it will change, enables protection, confirms a 20% threshold and the default five-minute interval, then performs a fresh check.

Protection is project-local. Its non-secret setting is stored in:

```text
.codex/codex-weekly-limit-guard.json
```

The file may be committed when a team wants the same behavior. Protection is off when the file is absent or its `enabled` value is `false`.

## Change or disable protection

Try:

> Change the protection threshold to 30% remaining.

> Check at most every 10 minutes while protection is enabled.

> Disable weekly usage protection for this project.

Codex confirms the effective threshold and check interval after every change. A threshold must be from 0 through 100.

## What a pause means

This plugin stops at safe Codex lifecycle boundaries:

- `SessionStart` checks guarded work when a task starts, resumes, or continues after compaction.
- `PreToolUse` checks before supported local tool actions and uses a short cache to avoid excessive account queries.
- `Stop` prevents automatic continuation after the guard has paused the session.

It does not suspend or kill a command that is already running, run a daemon, or create a magically resumable process. The stopped response explains why work stopped and asks Codex to summarize completed and remaining work.

Hosted tools and some specialized tool paths are not covered by local tool hooks. Treat the plugin as a strong guardrail, not a security boundary.

## Troubleshooting

### The plugin answers, but protection does not run

Use `/hooks` and confirm the bundled hooks are listed and trusted. Changed hook definitions require another review. Also confirm the plugin is enabled and start a new task after installation or update.

### Codex cannot be found

Make sure the signed-in `codex` executable is on `PATH`. On macOS, the helper also checks `/Applications/ChatGPT.app/Contents/Resources/codex`.

### The current check fails

Confirm Codex is signed in and that `codex app-server --stdio` is available. The guard fails closed while enabled: if neither fresh nor valid cached data can be obtained, protected work stops and reports the checker failure.

### The weekly window is missing

The helper requires the seven-day window where `windowDurationMins` is `10080`. It reports an explicit error instead of guessing when the window or required fields are absent.

### The project setting is invalid

Use natural language to ask Codex to enable, disable, or reset protection. The plugin validates the threshold and interval before editing the project file.

## Uninstall

1. Open Plugins in the ChatGPT desktop app.
2. Find `Codex Weekly Limit Guard` under installed plugins.
3. Disable or uninstall it.
4. Optionally remove the local plugin entry from your personal marketplace and delete the cloned repository.
5. Delete `.codex/codex-weekly-limit-guard.json` from projects where you no longer want the shared setting.

Uninstalling the plugin removes its active hooks. Project setting files are intentionally left for you to remove or keep.

## Advanced manual usage

Run a fresh friendly check from the repository root:

```bash
python3 scripts/check-codex-weekly-limit.py
```

Get machine-readable JSON:

```bash
python3 scripts/check-codex-weekly-limit.py --json
```

On Windows PowerShell, replace `python3` with `py -3`.

The helper starts `codex app-server --stdio`, performs the JSON-RPC initialization handshake, calls `account/rateLimits/read`, selects `windowDurationMins=10080`, and exits. Automated tests use a fake app-server and do not require a signed-in account.

Transient cache and session pause state live only under Codex's `PLUGIN_DATA` directory. Cache writes are locked and atomically replaced so concurrent hook processes cannot leave a partial cache document.

## License

[MIT License](LICENSE)

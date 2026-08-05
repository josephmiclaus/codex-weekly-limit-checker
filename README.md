# codex-weekly-limit-checker

A helper that reads the current Codex weekly rate-limit window and reports its usage, remaining percentage and reset time.

![Example output](docs/example-output.jpeg)

## Supported platforms

The helper is designed to work on macOS, Linux and Windows when Python 3.7 or newer, a signed-in Codex installation and `codex app-server --stdio` are available.

The helper checks whether `codex` is available on `PATH` on every supported platform. On macOS, it also checks the standard ChatGPT app path as a fallback.

## What it does

The helper:

1. Starts `codex app-server --stdio`.
2. Performs the `initialize` and `initialized` JSON-RPC handshake.
3. Calls `account/rateLimits/read`.
4. Selects the window whose `windowDurationMins` is `10080` (7 days).
5. Prints `used_percent`, `remaining_percent` and `resets_at`.

It fails explicitly if the weekly window is not returned.

## Requirements

- Python 3.7 or newer
- A signed-in Codex installation
- A `codex` executable available on `PATH`

## Installation

This helper is installed directly from the GitHub repository. Clone the repository then run the commands below from the cloned repository directory. No release package is required.

### macOS and Linux

```bash
git clone https://github.com/josephmiclaus/codex-weekly-limit-checker.git
cd codex-weekly-limit-checker
mkdir -p ~/.local/bin
cp scripts/check-codex-weekly-limit.py ~/.local/bin/codex-weekly-limit-checker.py
chmod 755 ~/.local/bin/codex-weekly-limit-checker.py
~/.local/bin/codex-weekly-limit-checker.py
```

### Windows PowerShell

```powershell
git clone https://github.com/josephmiclaus/codex-weekly-limit-checker.git
Set-Location .\codex-weekly-limit-checker
New-Item -ItemType Directory -Force "$HOME\.local\bin" | Out-Null
Copy-Item .\scripts\check-codex-weekly-limit.py "$HOME\.local\bin\codex-weekly-limit-checker.py"
python "$HOME\.local\bin\codex-weekly-limit-checker.py"
```

## Usage

After installation, run it from any directory.

macOS/Linux:

```bash
~/.local/bin/codex-weekly-limit-checker.py
```

Windows PowerShell:

```powershell
python "$HOME\.local\bin\codex-weekly-limit-checker.py"
```

Example output:

```text
Codex weekly rate limit (7 days):
- used_percent: 37%
- remaining_percent: 63%
- resets_at: 2026-08-08T09:35:54Z
```

## Example: AI agent workflow

Give an AI agent this additional instruction:

> Split the task into subtasks. Immediately before each subtask, run `~/.local/bin/codex-weekly-limit-checker.py` and inspect fresh output. Proceed only when `remaining_percent > 20`. Otherwise save all current work, summarize what is complete, report the exact remaining percentage and `resets_at` and wait for further instructions. Pause if the helper fails and explain why it failed. Never claim the limit was checked unless the helper returned fresh output. Run the task with the needed permissions for this to work.

## License

[MIT License](LICENSE)

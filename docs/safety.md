# Safety

- **Auto-run**: bolt button; separate switches for Tools, Python and Bash (Controls tab).
- **Held for review**: Bash/Python lines matching `BASH_RISK` / `PYTHON_RISK` (rm -r, sudo, find -delete, ssh, curl | sh, writes to /etc, open(..., "w"), ...).
- **Never runs**: `CATASTROPHIC` (rm -rf /, --no-preserve-root, fork bomb, mkfs/dd to a disk); the model gets a witty refusal.
- **Status**: a collapsed Aurora shows *Review needed* while a command waits.
- **MCP tools**: auto-run when Tools is on; their annotations are hints only.
- **Unknown programs**: the system prompt tells the model to read UTF-8 source in full (in parts if long) and to run binaries with `--help` first, never `cat` (`RUN_UNKNOWN_RULE`).
- **Not covered**: the local API has no origin check; any page in a browser can reach 127.0.0.1:8765.

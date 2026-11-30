# Claude Code tools

Slash commands and scripts for [Claude Code](https://claude.com/claude-code).
Each lives in its own subdir with a README and install notes.

| Dir | What | Install as |
|-----|------|------------|
| [`cost/`](cost/) | `claude-usage` script + `/cost` command: per-session view of the Max-plan 5-hour rolling quota (which open session is burning the most). | `claude-usage` on `$PATH`, `/cost` |
| [`codex/`](codex/) | `/codex` command: run the OpenAI Codex CLI on a task and review its output as a second opinion. | `/codex` |
| [`handover/`](handover/) | `/handover` command: save a handover note so a fresh session (e.g. after a model switch) can continue the work. | `/handover` |
| [`reviewprs/`](reviewprs/) | pointer to `/reviewprs`, the AI PR review system, which lives in [ArduPilot/APReview](https://github.com/ArduPilot/APReview). | |

The `/shepherd` skill and the push gate are in [`../Shepherd`](../Shepherd).

## Slash commands

Drop a `*.md` command file into `~/.claude/commands/` (user-global) or a
project's `.claude/commands/`; it then appears as `/<name>` in Claude Code. Each
subdir's README gives the exact install command.

`claude-usage` only reads local transcripts under `projects/` and
caches quota data in `usage-quota.json`, both relative to `$CLAUDE_CONFIG_DIR`
(default `~/.claude`). `/handover` writes local
files. `/codex` sends its task, and whatever files Codex reads, to OpenAI's Codex
service, as any Codex CLI use does.

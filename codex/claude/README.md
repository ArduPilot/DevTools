# Claude reviewer for Codex

A Codex skill that asks the Claude Code CLI for an independent review or second
opinion, then brings its findings back into the Codex conversation. It retains
one Claude conversation per working directory and identified Claude account. When the CLI
cannot identify the account, the wrapper starts a fresh review.

## Install

Requires an authenticated `claude` CLI on `PATH`, Bash, Python 3, and the Linux utilities
`flock`, `sha256sum`, `timeout`, and `uuidgen`. Authenticate Claude in your own
terminal before using the skill.

From the root of this repository:

```sh
mkdir -p ~/.agents/skills/claude
cp -a codex/claude/. ~/.agents/skills/claude/
```

The directory includes `SKILL.md`, Codex UI metadata in `agents/openai.yaml`, and
the executable `scripts/claude-session` wrapper. Keep these together; the skill
locates its wrapper relative to `SKILL.md`.

## Usage

Ask Codex to use the skill, for example:

```text
$claude review the current staged and unstaged changes
$claude review PR #123 for regressions in error handling
$claude check whether the proposed fix handles an empty input
```

With no more specific scope, a review covers staged and unstaged changes. Claude
runs in plan and safe modes with editing and delegation tools disabled. Codex
checks important findings before relying on them; implementing fixes is a
separate request.

To start a fresh conversation or reset the current directory's thread, run the
wrapper directly from that directory:

```sh
~/.agents/skills/claude/scripts/claude-session --new "Review the staged changes" </dev/null
~/.agents/skills/claude/scripts/claude-session --new </dev/null
```

## Configuration

The wrapper accepts these environment variables:

| Variable | Default | Purpose |
| --- | --- | --- |
| `CLAUDE_SESSION_MODEL` | `sonnet` | Claude model |
| `CLAUDE_SESSION_EFFORT` | `low` | Claude effort level |
| `CLAUDE_SESSION_TIMEOUT_SECONDS` | `300` | Time limit per Claude invocation |
| `CLAUDE_SESSION_STATUS_INTERVAL_SECONDS` | `30` | Progress message interval |
| `CLAUDE_SESSION_CLAUDE_BIN` | `claude` | Claude executable |
| `CLAUDE_SESSION_STATE_DIR` | `${CODEX_HOME:-$HOME/.codex}/.claude-threads` | Session IDs, locks, and saved review context |

Timeout and status interval must be positive integers. A stale session is retried
once with a new conversation. If the state directory is shared or read-only, the wrapper
falls back to a per-user directory under `${TMPDIR:-/tmp}`. If Claude's config directory is
read-only, it creates a writable overlay and reuses the existing credentials.

Reviews send the requested context to Claude through your Claude Code account.
Session state and review responses stay in the wrapper's state directory; they
are not part of this published skill.

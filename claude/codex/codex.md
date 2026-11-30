---
description: Run OpenAI Codex CLI on the given task and review its output (retains context across /codex calls)
argument-hint: <task for codex, e.g. "check foo.doc for accuracy"> | --new <task to start a fresh thread>
allowed-tools: Bash(codex-session:*), Bash(codex:*), Bash(codex), Read, Write, Glob, Grep
---

Run the OpenAI Codex CLI non-interactively with this task:

> $ARGUMENTS

Pass the task verbatim on stdin. When the task mentions both git and push, or the
push gate denies the heredoc, create a private temporary file with `mktemp`, use
Write to put the task in it, and run `codex-session < "FILE"` with the returned
path. Remove the file after the call.

Otherwise use the Bash tool and choose a heredoc delimiter
that does not occur on a line by itself anywhere in the task. Start with
`CODEX_PROMPT_EOF` and append underscores until that condition holds. Use the
chosen delimiter in single quotes after `codex-session <<`, followed by the task
on the next line and the unquoted delimiter on its own final line. Capture full
stdout and stderr. A leading `--new` inside the
text is recognised by the wrapper.

`codex-session` (a wrapper at `~/bin/codex-session`) threads context across calls:
it keeps a per-directory Codex session id and `codex exec resume`s it, so each
`/codex` call in the same working directory continues the previous conversation
instead of starting cold. It prints a `>> [codex] resuming session <id>` (or
`starting new session`) line first so you can see which it did. To deliberately
drop prior context and begin a fresh thread, the user passes `--new` as the first
word (e.g. `/codex --new review this file`); `/codex --new` on its own just resets
the thread for the current directory. (The wrapper passes `--skip-git-repo-check`
so it works outside a git tree, and passes the prompt to codex on stdin.)

When it finishes:

1. **Summarize Codex's findings** in a few bullets — what it inspected, what it concluded, and any concrete issues it raised.
2. **Surface anything actionable**: file:line citations for problems it flagged, suggested edits, or commands to run.
3. If Codex made claims that contradict what I (Claude) had previously asserted in this session, **flag the disagreement explicitly** rather than silently agreeing — that's a key reason for invoking Codex as a second opinion.
4. Wait for the user to decide whether to apply suggestions; don't auto-apply changes.

Notes:
- Codex runs agentically and may take a while on bigger tasks. That's expected.
- If Codex returns an authentication error, the user needs to run `codex login` once in their own terminal.
- If a thread gets long/stale or you want a clean slate, start with `--new`.

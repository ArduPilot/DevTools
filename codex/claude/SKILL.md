---
name: claude
description: Run Claude Code CLI as a persistent independent reviewer and return its output to Codex. Use when the user asks Codex to ask or get Claude to review, consult Claude, obtain a Claude second opinion, or explicitly invokes /claude or $claude, including reviews of current changes, diffs, branches, files, or a PR number. Do not use merely because the user mentions Claude or Anthropic without asking to delegate work to Claude.
---

# Claude reviewer

Delegate the requested review or second-opinion task to Claude Code, keep one
Claude conversation per working directory, and bring the response back into
the current Codex conversation.

## Run Claude

1. Convert the user's request into a self-contained task for Claude. Preserve
   PR numbers, paths, comparison bases, constraints, and the requested review
   scope. If the user gives no scope beyond asking for a review, ask Claude to
   review only the current unstaged and staged changes. Do not describe this as
   a repository review.
2. Locate `scripts/claude-session` relative to this `SKILL.md` and run:

   ```bash
   /absolute/path/to/this-skill/scripts/claude-session "<task>" </dev/null
   ```

   Capture complete stdout and stderr. Do not launch a second direct `claude`
   command: the wrapper owns session continuity.
3. Allow the command time to finish. Claude runs non-interactively and inspects
   only the requested diff or targets with read-only tools. For current-change
   reviews, the unstaged and staged diff is the complete scope; directly
   relevant definitions or callers may be opened only as needed to judge a
   changed hunk. The wrapper emits periodic status lines and bounds a review to
   five minutes by default. If it times out, narrow the requested scope or set
   `CLAUDE_SESSION_TIMEOUT_SECONDS` to a larger value for the next wrapper call.
4. Read Claude's complete response, then:

   - summarize what Claude inspected and concluded;
   - surface actionable findings with file and line references;
   - verify important findings against the repository before relying on them;
   - flag disagreements between Claude and Codex explicitly;
   - treat Claude's response as advisory, not automatically authoritative.

For a review-only request, do not modify files. If the user separately asks to
implement or fix accepted findings, act on the verified findings normally.

## Session control

The wrapper resumes a per-directory Claude session so follow-up consultations
retain context. Pass `--new` before the task to deliberately start over:

```bash
/absolute/path/to/this-skill/scripts/claude-session --new "<task>" </dev/null
```

Run it with `--new` and no task to reset the current directory's thread. Tell
the user whether the wrapper reported that it resumed, started, or reset a
thread.

If Claude reports an authentication error, tell the user to run `claude auth login`
in their own terminal. If a stored session is stale, the wrapper automatically
starts a new one and retries the task. The wrapper also falls back to a
per-user directory under `${TMPDIR:-/tmp}` when its normal state directory is read-only.
When Claude's own config directory is read-only, it uses a private writable
runtime overlay while reusing the existing Claude credentials. Reviews run in
safe mode so project hooks and plugins cannot interfere with bounded review.

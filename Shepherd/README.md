# /shepherd

A Claude Code and Codex skill that takes one of your draft PRs to "ready for review" with
no supervision. It loops until a single head commit has all four of:

1. a clean local Claude review (a fresh subagent with no prior context);
2. a clean local Codex review (a fresh Codex thread);
3. `Verdict: ACCEPT` from the AP-Review bot at that head;
4. green CI.

It fixes the findings, rebases and re-reviews locally. It pushes only once both
local reviews pass at the head that will go out, then waits for AP-Review and
CI. It never changes the PR's draft state, labels or comments; marking the PR
ready is left to you.

## Files

| File | What |
|---|---|
| `SKILL.md` | the skill: commands, the tick procedure, and when to stop and ask |
| `shepherd.py` | state and status helper the skill calls for every fact (PR state, checkout, goals, rounds); prints JSON by default. `status` prints a table unless run with `--all --json` |
| `codex-session` | runs the Codex CLI with a thread per directory; shepherd uses it for Codex reviews and fixes |
| [`push-gate/`](push-gate/) | `claude-push-gate` hook and `git-allow-push`: Claude may only push to branches you have allowed |

## Install

From this directory:

    mkdir -p ~/.claude/skills/shepherd
    ln -s $PWD/SKILL.md $PWD/shepherd.py ~/.claude/skills/shepherd/
    ln -s $PWD/codex-session ~/bin/

For Codex, install the same skill:

    mkdir -p ~/.agents/skills
    ln -s "$PWD" ~/.agents/skills/shepherd

In a fresh Codex terminal use `$shepherd status all`. Use the same arguments as
`/shepherd` in Claude Code, including `resume`, `stop` and `coder`.
The Codex host needs a signed-in Claude CLI for reviews and fixes, a Codex CLI
with `codex queue --thread`, and a running systemd user manager. Its one
transient timer per thread queues ticks at :07 and :37 and retires after the
thread exits. Run `$shepherd status` after resuming to restore the timer.

Then install the push gate as described in [`push-gate/README.md`](push-gate/README.md).

Requirements:
- `gh`, logged in;
- the `codex` CLI, logged in (`codex login`), with `sandbox_mode = "workspace-write"`
  in `~/.codex/config.toml`. `codex-session` doesn't pass a sandbox, and in Codex's
  default read-only sandbox Codex can review but can't write fixes;
- Claude Code with cron jobs (`CronCreate`) for the 30-minute loop.

Codex-hosted Shepherd uses the gate’s explicit `--shepherd` command for its reviewed push. The Claude hook only sees commands that Claude runs. Commands Codex runs while
writing a fix are not checked; its prompt tells it not to push, commit or rebase,
and Codex's own sandbox and approval settings are what enforce that.

Set `SHEPHERD_SCRATCH` to a directory on disk for scratch clones and prompt
files. The default is `~/.cache/shepherd`; `/tmp` is avoided because it may be
RAM.

## Use

    /shepherd 34131                  start on a PR (also owner/repo#N, or a PR URL)
    /shepherd status                 this session's PRs
    /shepherd status all             every live session's PRs, plus draft PRs nobody is driving
    /shepherd resume 34131 <answer>  answer a question and carry on
    /shepherd stop 34131
    /shepherd coder 34131 [claude|codex]

`shepherd.py add` refuses a PR unless:
- it is a draft;
- it has the `AIReview` label;
- its branch has a `git-allow-push` entry;
- no other live session is already shepherding it.

The checkout is found from the allow list, so a session started in another repo
still works in the right directory and branch.

One scheduled job per session sends `/shepherd tick` at :07 and :37. A PR stops and
asks when only you can decide, for example:
- a rebase conflict;
- unknown local changes;
- a denied push;
- a dismissed High finding;
- repeated CI flakiness;
- no convergence.

The other PRs keep going.

Each tick, and `/shepherd status`, first checks GitHub for this session's PRs, and
marks one you have merged as `merged`, or closed as `stopped`, so you never need to
stop a PR after merging it. The loop keeps running while any PR is active or
blocked, and `/shepherd status` restarts it if it is missing, so that check still
happens; this costs a tick every 30 minutes, so stop a blocked PR you no longer want
watched. When a tick or status check finds no active or blocked PRs left, it removes
the loop. A session with only done or stopped PRs has no loop, so their merges are
noticed at the next `/shepherd status`; the PR_Status page drops merged PRs anyway.

## Who writes the fixes

Both LLMs always review. The coder is the one that edits the code:
- It starts as Claude.
- After 4 fix rounds it switches to Codex automatically. This usually breaks a
  deadlock in which one LLM keeps fixing and the other keeps finding new problems.
- Codex edits a detached worktree. The host checks the diff and dismissals, then builds, tests and commits there.
  Shepherd discards failed rounds there and rechecks the PR checkout before fast-forwarding it to a tested fix.
- It asks after 8 rounds, or 4 rounds after the switch if the switch came late.
- `/shepherd coder` sets the coder by hand and turns the automatic switch off.

## codex-session

Plain `codex exec` starts cold every time. `codex-session` keeps a Codex session
id per directory and resumes it, so successive calls form one conversation.

    codex-session [--new] <prompt>        or the prompt on stdin
    CODEX_THREAD=name codex-session ...   a separate named thread in the same directory

- `--new` starts a fresh thread. `--new` alone just resets the directory's thread.
- After each run it stores the id from the `session id:` line Codex printed, and
  resumes only a session recorded in the same directory (symlinks included).
- If a resume fails as a multi-agent sub-agent (`multi-agent v2 sub-agents`,
  `turn/start failed` or `-32600`), it starts a fresh session.
- The prompt goes to Codex on stdin, avoiding Linux's 128 KB limit on one argument.
- Concurrent calls on the same thread wait for the thread lock. Shepherd gives its
  reviews and fixes their own `CODEX_THREAD` names.

The `/codex` command in [`../claude/codex`](../claude/codex) is built on it.

## State

`~/.claude/shepherd/<session id>.json`. It is per session and survives
compaction. Each session only ever writes its own file. `shepherd.py` refuses to
touch state without a host session identity. Existing Claude filenames use
`CLAUDE_CODE_SESSION_ID`. Codex uses `codex-<CODEX_THREAD_ID>.json` (falling
back to `CODEX_SESSION_ID`) in the same directory. Status identifies the host,
uses the Codex thread writer lock for liveness when available, and supplies
the corresponding resume command. `add` takes a lock, so two
sessions can't both claim the same PR, or two PRs from the same checkout and
branch. `status all` labels each row with the PR's branch, falling back to
`CLAUDE_BUFFER_NAME` (set by the claude-code.el Emacs package) and then the
session's working directory. `status --all --json` gives the same rows as JSON
without the candidates, plus where to find each session: its title, Emacs buffer,
terminal, directory, claude.ai link and session id, read from its state and
transcript. The resume command uses the recorded Claude profile and the first
working directory in the transcript. It unsets `CLAUDE_CONFIG_DIR` for the default
profile and sets it for a custom profile. JSON status leaves session state untouched
and caches transcript metadata under `$XDG_CACHE_HOME/shepherd/transcripts`
(default `~/.cache/shepherd/transcripts`) so refreshes read only new records.
JSON status prunes cache entries last written more than 30 days ago.
If the cache is unavailable, status reads the transcript directly.
The JSON last-check time includes the recorded UTC offset and is null for checks
made before Shepherd recorded offsets. With `--cached`, status makes no GitHub
calls. The [PR_Status](../PR_Status) page uses it that way for its Shepherd tab.

If the PR branch moves on GitHub after shepherd has rebased locally, shepherd
asks before pushing. Its force-pushes use a lease pinned to the PR head it last
saw, so a push from elsewhere makes the push fail instead of being overwritten.

## Limits

- CI counts as green when every check passes, is skipped or is neutral. A PR
  with no checks at all never counts as green, so it can't finish.
- The local dirty check ignores untracked files, because build trees are
  usually untracked.
- A commit you add on top of shepherd's unpushed rebase looks like shepherd's
  own, and goes out with its next push. Don't commit to a branch while shepherd
  is working on it; stop it first.
- A bare PR number is looked up among your own PRs; an `owner/repo#N` or URL can
  name anyone's PR. Shepherd still needs a git-allow-push entry for its branch.
- The candidate list in `status all` shows at most 100 PRs.

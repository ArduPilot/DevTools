# /shepherd

A Claude Code and Codex skill that takes one of your draft PRs to "ready for review" with
no supervision. It loops until a single head commit has all four of:

1. a clean local Claude review (a fresh agent or CLI session);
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
| `codex-session` | keeps a Codex thread per directory for fixes and for reviews launched from Claude Code |
| [`push-gate/`](push-gate/) | `claude-push-gate` hook and `git-allow-push`: Claude may only push to branches you have allowed |

## Install

From this directory:

    mkdir -p ~/.claude/skills/shepherd
    ln -s $PWD/SKILL.md $PWD/shepherd.py ~/.claude/skills/shepherd/
    ln -s $PWD/codex-session ~/bin/

For Codex, install the same skill:

    mkdir -p ~/.agents/skills
    ln -s "$PWD" ~/.agents/skills/shepherd
    install -Dm644 shepherd.py ~/.codex/hooks/shepherd-timer.py

Install a fresh copy of the reviewed timer helper when upgrading Shepherd.
The timer runs the installed helper with the system Python and invokes
`~/.local/bin/codex` with `PATH=/usr/local/bin:/usr/bin:/bin`. If your Codex CLI
is installed elsewhere, link that trusted installation to `~/.local/bin/codex`.

Start Shepherd directly in your Codex terminal. Use `$shepherd client` to
check the terminal without claiming a PR. Use `$shepherd status all` to see
active sessions and available drafts. Codex accepts the same arguments as
`/shepherd` in Claude Code, including `resume`, `stop` and `coder`.
The Codex host needs a signed-in Claude CLI for reviews and fixes, a Codex CLI
with `codex queue --thread`, and a running systemd user manager. Its one
transient timer per thread queues ticks at :07 and :37 while any watched claim is live.

Each new Codex claim requires an individual client. On a shared app-server,
Shepherd names the thread in a progress message and matches the complete message
and its timestamp in the current turn's rollout and the trace being written by
the terminal. The message must be less than ten minutes old. Only the client
identity and buffer are saved. Later checks use the recorded process lifetime.
If these logs are unavailable, use `codex resume THREAD_ID` or start a fresh
`codex --no-daemon` terminal, which owns its writer lock directly. Common options
such as `codex --no-alt-screen resume THREAD_ID` work too.
If several clients match the thread, set `SHEPHERD_CODEX_PID`
to the intended client's PID. Run the helper with host process visibility so it can verify the
executable, thread and process lifetime. Shepherd recognizes the native executable on PATH,
standalone release directories and the Linux npm package's bundled executable. For a custom
launcher, put the native `codex` binary's directory first on the helper's PATH. The claim expires when that client
exits. Use `$shepherd resume NNNN` with a verified client to reclaim it.
An active or blocked claim reserves its checkout when its owner is live or unverifiable.
Claude launchers can export `CLAUDE_PID` with the Claude client's PID for Shepherd
to record. PID checks require a matching PID namespace and, on Linux, a matching
boot ID. A changed boot ID on the recorded Linux machine expires the Claude PID claim. Without a verifiable PID, Claude ownership can remain unknown. Legacy
Codex claims can also have unknown thread liveness. Transcript silence alone
never expires a claim. After an upgrade, these records can reappear
in `status --all` and need individual release before the checkout can be reclaimed.
From another session, use
`$shepherd release SESSION OWNER/REPO#NNNN` in Codex or
`/shepherd release SESSION OWNER/REPO#NNNN` in Claude Code. Use the session ID
and exact key from the claim refusal. Check the returned session, PR and branch.
Once you have independently confirmed that the owner exited, repeat the command
with `--confirm TOKEN` using the returned token. Shepherd checks liveness again
under the claim lock. A held Codex writer lock or recent transcript activity vetoes
release, and a changed state requires fresh confirmation. Release applies only to
legacy claims without a process-bound owner and preserves the other PRs and the
released checkout’s claim history.

Existing active and blocked legacy claims retain their thread liveness check,
including on status and resume. If another session takes over an expired claim,
reopening the old thread leaves that claim expired. Reclaim it with a verified
client once the new owner releases it. A shared daemon can keep legacy claims live until
it releases the thread lock. Shepherd treats a missing thread lock as evidence of
exit only when it previously verified a writer for that thread and home on this
machine. A new lock directory alone provides no evidence about older threads.
For process-bound claims, a boot change proves exit only on the recorded machine.
Adding another PR, changing checkout or branch, or
reactivating a released claim requires a verified client.

Then install the push gate as described in [`push-gate/README.md`](push-gate/README.md).

Requirements:
- `gh`, logged in;
- for a Codex-hosted Shepherd, Git 2.38 or later (for `git merge-tree --write-tree`);
- the `codex` CLI, logged in (`codex login`), with `sandbox_mode = "workspace-write"`
  in `~/.codex/config.toml`. `codex-session` doesn't pass a sandbox, and in Codex's
  default read-only sandbox Codex can review but can't write fixes;
- for a Claude-hosted Shepherd, Claude Code with cron jobs (`CronCreate`) for the
  30-minute loop. A Codex-hosted one uses the systemd timer described above.

Codex-hosted Shepherd uses Bash hooks for the reviewed push. Install and trust both
hooks using the [push gate instructions](push-gate/README.md#codex). An eligible
push can then pass normal shell escalation without an interactive approval.
Without those Codex hooks, as in a Claude-hosted Shepherd that has only the Claude
hook, the commands Codex runs while writing a fix are not checked by the push gate.

Set `SHEPHERD_SCRATCH` to a directory on disk for scratch clones and prompt
files. The default is `~/.cache/shepherd`; `/tmp` is avoided because it may be
RAM.

## Use

In Codex replace `/shepherd` with `$shepherd`.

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

At :07 and :37 Claude sends `/shepherd tick` and Codex queues `$shepherd tick <delivery-id>`.
If the first attempt definitely failed, Codex retries at the next timer fire.
For queued or uncertain deliveries, Codex retries after one hour without acknowledgement,
doubling the delay up to one day with one minute of scheduling tolerance.
A failed retry keeps this backoff because an earlier attempt may have queued the tick. A PR stops and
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
stop a PR after merging it. Even a single blocked PR keeps the loop running at a
cost of one tick every 30 minutes. Stopping a blocked PR ends the loop only when
no other PR is active or blocked. The sweep still checks stopped and done PRs on
every remaining tick and whenever you run `/shepherd status`, and reports any
GitHub lookup failures. The sweep skips records bound to an exited or unverifiable Codex client until reclaimed.
If a live active or blocked claim has no loop, status restarts it.
When a tick or status check finds no active or blocked PRs left, it removes
the loop. A session with only done or stopped PRs has no loop, so their merges are
noticed at the next `/shepherd status`; the PR_Status page drops merged PRs anyway.

## Local reviews

In Codex, `shepherd.py review KEY claude --head SHA` and its `codex` counterpart
run independent reviews of the local commit relative to the PR's merge-base.
Shepherd checks the claim and checkout, fetches a missing base commit by ID
and sends the range, title and review instructions on stdin. Claude runs in
plan mode with customizations and persistence disabled. Codex uses an ephemeral
read-only thread. Neither review replaces your working conversation.

The helper returns the report, verdict, reviewed range and a single-use `review_id`.
In Codex, pass that ID to `record` with `--review-id`. Starting another review of the
same kind supersedes the previous ID. A failed command,
missing verdict, changed checkout or changed PR record invalidates the result.
Shepherd judges the findings before recording a pass or failure.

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
compaction. Each session writes only its own file, except that a confirmed
`release` removes the claim from the orphaned session's file. `shepherd.py` refuses to
touch state without a host session identity. Existing Claude filenames use
`CLAUDE_CODE_SESSION_ID`. Codex uses `codex-<CODEX_THREAD_ID>.json` (falling
back to `CODEX_SESSION_ID`) in the same directory. Status identifies the host,
tracks a verified Codex CLI process when available, and supplies
the corresponding resume command. `add` takes a lock, so two
sessions can't both claim the same PR, or two PRs from the same checkout and
branch. `status all` labels each row with the PR's branch, falling back to
the client's Emacs buffer and then the session's working directory. Codex records
`CODEX_BUFFER_NAME` from the verified client for each claim and looks up that
client's terminal while it is live. Claude uses `CLAUDE_BUFFER_NAME` from
claude-code.el. `status --all --json` gives the same rows as JSON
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

If the PR branch moves on GitHub after a local rebase, Shepherd can still
push the reviewed commit if the update is a fast-forward. Otherwise it stops
and asks. Force-pushes use a lease pinned to the PR head from the latest
snapshot, so a later change on GitHub makes the push fail.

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

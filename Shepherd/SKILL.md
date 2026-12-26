---
name: shepherd
description: Shepherd one of the user's draft AIReview PRs to done — clean local Claude review, clean local Codex review, AP-Review ACCEPT on the PR, and green CI, all at the same head — fixing and pushing in a loop that re-checks every 30 minutes. Use when the user invokes $shepherd in Codex, /shepherd NNNN, /shepherd status, /shepherd resume|stop|coder NNNN, /shepherd release SESSION OWNER/REPO#NNNN, or when the loop's own "/shepherd tick" fires.
---

# /shepherd — take a draft PR to "ready"

The goal for each PR is that **one head commit** has all four of:

1. **claude** — a clean local Claude review (fresh agent or CLI session)
2. **codex** — a clean local Codex review (fresh Codex thread)
3. **apreview** — `Verdict: ACCEPT` from the AP-Review bot, reviewed at that head
4. **ci** — every check green

Any new commit makes all four stale, so fix in batches and push as rarely as possible.

Use the `shepherd.py` beside this skill as `H`. Set `SHEPHERD_HOST=claude` or
`SHEPHERD_HOST=codex` for helper calls according to the session running the skill.
Both use the same state directory and claim lock. Commands print JSON. `status`
prints a table unless run with `--all --json`.

When reporting commands, use `$shepherd` in Codex and `/shepherd` in Claude Code.
In Codex, run helper commands that verify clients or change state with host process
visibility and access to shared state. Use the normal approval flow when needed.
Before `client`, `add` or `resume` in Codex, read `CODEX_THREAD_ID` (falling back
to `CODEX_SESSION_ID`). Include the full ID in a short progress message to the user
in this turn, e.g. “I’m checking PR #4 in Codex thread `<id>`.” This lets Shepherd
identify a fresh terminal connected to a shared app-server. Run the helper promptly.

## Dispatch on the arguments

| argument | action |
|---|---|
| `NNNN`, `owner/repo#NNNN` or a PR URL (`https://github.com/ArduPilot/ardupilot/pull/34131`, any repo; the URL is the unambiguous form for multi-repo work) | **start**: see below. In `resume`/`stop`, a bare number, `owner/repo#NNNN` or the URL's `owner/repo#NNNN` all work. |
| `help` | show the user the command list from this table and the four goals, briefly. Do nothing else. |
| `client` (Codex) | Run `H client` with host process visibility. Show the thread, PID, terminal and buffer, or the helper's recovery instructions. This checks eligibility for a new claim without changing state. |
| `status` (or nothing) | run `H sweep`, reconcile the loop as in Start step 2, then run `H status` and show its table verbatim. List any PRs the sweep marked `unchecked` and say their GitHub lookup failed. Add one line per blocked PR repeating its question. Do nothing else. |
| `status all` | run `H status --all`, which shows every live Claude or Codex session's shepherded PRs, read-only, with a branch column. It also lists every open draft AIReview PR of the user's that no live session is driving, as `candidate` rows, with live AP-Review and CI status and what is needed before shepherd can start (usually a git-allow-push entry). Show the table verbatim and add the blocked questions. Pass `--stale` to include sessions that have exited, and `--done` to include finished, merged or stopped PRs. Do nothing else; never act on another session's PR. |
| `tick [delivery-id]` | Run the loop body below. The Codex timer includes a delivery ID. |
| `resume NNNN [answer…]` | run `H set NNNN active` to confirm ownership, then apply the user's answer, make sure the loop exists, then run a tick for that PR now |
| `stop NNNN` | `H set NNNN stopped --note "stopped by user"`. If no active or blocked PRs remain (`active_left` and `blocked_left` in its output), remove the loop as in Start step 2. |
| `release SESSION OWNER/REPO#NNNN [--confirm TOKEN]` | From either host, run `H release SESSION OWNER/REPO#NNNN` to inspect one unverifiable legacy Claude or Codex claim. Show the session, PR, branch and token. Wait for the user to affirm that this specific owner exited and the claim should be released. On confirmation, pass the preview token to `H release SESSION OWNER/REPO#NNNN --confirm TOKEN`. If the helper reports a changed claim, preview again and obtain fresh confirmation. |
| `coder NNNN [claude\|codex]` | show, or set, which LLM writes the fixes for that PR (`H coder NNNN [who]`). Setting it by hand turns off the automatic switch for that PR. |

## Start

1. Run `H add SPEC`. If it exits 2 (`refused`), **stop**. Tell the user each reason verbatim.
   - The helper refuses PRs that are not drafts, PRs without the `AIReview` label, and PRs
     with no git-allow-push entry for the PR branch.
   - If the allow-list entry is missing, give the exact command for the user to run in the
     checkout: `git-allow-push --dir <checkout> --branch <branch> --remote <remote whose
     push URL is github.com:<head owner>/<repo>>`. Start from a known clone of the target repo (ask the user for its path if needed).
     Find the checkout with `git -C <clone> worktree list` and matching remote names with `H remotes DIR HEAD_OWNER/REPO --push`.
     Do not add the entry yourself or edit `~/.claude/push_allow_list.jsonl`.
   - The helper also refuses a PR that another live session is already shepherding.
     Tell the user which session has it. Never edit or delete another session's state file
     in `~/.claude/shepherd/`. For an orphaned legacy claim, use the `release`
     command above. A held Codex writer lock or recent transcript activity vetoes
     release. Process-bound Codex claims retain their recorded owner.
   - New Codex claims require a verified individual client. Shepherd recognises a
     terminal holding its own writer lock, a client that explicitly resumed this
     thread or a shared-server terminal that just displayed this thread's progress message.
     If several match, select its PID with `SHEPHERD_CODEX_PID`. Ask the user when the
     client cannot be verified. Existing active or blocked legacy claims can resume
     without a PID. After a bound client exits, use `resume` to acquire its PR again.
   - Never work around a refusal. For example, do not convert the PR to a draft or add the
     label yourself.
2. Ensure the loop exists:
   - **Codex:** run `H loop ensure` on start, status, resume, stop and at the end of each
     tick. It creates or repairs the session's half-hourly systemd user timer when any
     active or blocked claim is live, and removes it after all watched claims expire or end.
     An unverifiable owner requires host process visibility. Report timer errors to the user. If the
     sandbox cannot reach the user bus or write shared state, use the normal approval flow.
   - **Claude:** run `H cron`. With active or blocked PRs, if the stored id is missing from
     `CronList`, use `CronCreate` (cron `"7,37 * * * *"`, prompt `"/shepherd tick"`, recurring)
     and store it with `H cron <id>`. Claude jobs expire after seven days. On a tick, if
     the stored `epoch` is over six days old, delete the job, create a new one with the
     same settings and store its id with `H cron <id>`. With no
     active or blocked PRs, delete the session's job if present and run `H cron none`.
3. Run a tick for this PR straight away, then report what you did and the next check time.

## Tick

For a Codex tick carrying a delivery ID, run `H loop ack <delivery-id>` first.
Proceed only if it returns `{"accepted": true}`. End a duplicate or expired delivery immediately.
Start the PR checks with `H sweep`. It marks this session's PRs that were merged on GitHub as
`merged`, and those closed without merging as `stopped`. It skips records bound to exited or
unverifiable Codex clients. Mention any it changed, and any it lists as
`unchecked` (GitHub lookup failed), in the end-of-tick message.

Then, for each PR whose state is `active`, run `H snapshot KEY`. Then work through the steps
below in order. If the error says another live session has claimed a PR, run
`H set KEY stopped --note "Another live session owns this PR"` for the PR it names. If that
is a different PR of this session, retry the snapshot, otherwise move on.
If a snapshot exits 1 with any other error, skip this PR for this tick. Ask if the error persists. Continue only with a successful, active snapshot.

### 1. Gate

- If `pr.errors` includes `PR is MERGED`, run `H set KEY merged --note "merged on GitHub"`,
  tell the user, and move on to the next PR.
- If `pr.errors` is non-empty, run `H set KEY stopped --note "<errors>"`, tell the user why,
  and move on to the next PR.
  - This catches a PR that has been closed, has been marked ready for review, or has lost
    its `AIReview` label. The user may have done any of these on purpose.
  - The exception is when the only error is that the checkout does not have the branch
    checked out. The user may have switched branches for a moment, so **ask** instead of
    stopping.
- If `pr.local.dirty` is true, or `pr.local.relation` is `behind N`, `diverged` or
  `unknown`, **ask** (see Questions).
  - The user may be editing in that checkout, or may have pushed from elsewhere.
  - Never stash, reset, rebase or check out over that work.
  - The one exception is `unknown`: run `git -C DIR fetch REMOTE BRANCH` first and take a
    new snapshot.
- `pr.local.relation` of `rewritten (ours, unpushed)` is fine. It means our own rebase or
  autosquash has not been pushed yet, so carry on with step 2.
- If `pr.mergeable` is `CONFLICTING`, rebase now (step 4a) even if there is nothing else to
  fix. If the rebase stops on a conflict, abort it and **ask**. Conflict resolution is the
  user's call. GitHub reports mergeability for the published head. After a successful
  rebase of that head onto the current base, continue with reviews of the local head.
  Also rebase if `goals.merge` is `CONFLICT` when `pr.mergeable` is not `CONFLICTING`:
  the unpushed local update conflicts with the current base.

### 2. Local reviews at the local head

Let `LH` be `pr.local.local_head`. After every commit or rebase in steps 3 and 4a, run
`H snapshot KEY` again before coming back here, so `LH`, `relation` and the goals describe
the new head.

For each of `claude` and `codex` in turn: if `goals.<kind>` is not `pass`, or its review was
made at a different head than `LH`, run that review on the range `BASE..LH`.

Both reviews always run, whichever LLM is the coder (step 3). The coder's own clean review
is required as well as the other's.

**In Codex**, run `H review KEY claude --head LH` and `H review KEY codex --head LH`
for the reviews needed above, one at a time. Wait for each to finish. The helper takes
a fresh snapshot, fetches the exact base commit if missing and sends the same review
instructions to fresh read-only CLI sessions. It returns the full report and verdict.
Use each report's `head`, `base` and `merge_base` for `LH`, `REVIEWED_BRANCH` and `BASE`.
In Codex, append `--review-id ID` to the `H record` command below using that report's
`review_id`. Each ID works once and a new review of the same kind supersedes it.
If the range changes between reviews, take another snapshot
and repeat stale reviews. On error, leave the review unrecorded and check the snapshot.
Ask if the error persists. Never treat an incomplete review as a pass.

**In Claude Code**, launch the reviews as follows.

- To get `BASE`, take the merge-base of `LH` with the upstream base branch. Run a fetch of
  `pr.base` from the remote that points at `pr.repo` first. Only fetch; never change the
  base checkout. Use the fetched commit in `FETCH_HEAD` for the merge-base.
- **claude**: start a *fresh* `Agent` (general-purpose).
  - Give it only these: the checkout dir, the commit range, the PR title and the review
    instructions below.
  - Never give it earlier findings, your fixes, or your opinion. Anchoring defeats the
    point of a clean review.
- **codex**: write the same review instructions, with the range, to a file with the Write
  tool, e.g. `SCRATCH/shepherd-OWNER-REPO-NNNN-review.txt`, and run this as its own Bash call:
  `cd DIR && CODEX_THREAD=shepherd-OWNER-REPO-NNNN-review codex-session --new < SCRATCH/shepherd-OWNER-REPO-NNNN-review.txt`
  - A file avoids shell quoting (the instructions contain apostrophes) and the push gate
    (a prompt that mentions git and push is denied inline).
  - OWNER-REPO-NNNN in the names (e.g. `ArduPilot-DevTools-1`) keeps PRs with the same
    number in different repos apart.
  - The named thread keeps the review from replacing the user's own `/codex` thread in
    that directory.
  - Run it in the background, and pick up the result when it finishes.
  - The `/codex` command's rule of waiting for the user before applying anything does not
    apply here: starting `/shepherd` authorised the fixes.
- **Review instructions** for both reviewers:
  - Review commits `BASE..LH` of the repo in `DIR` for correctness bugs, regressions,
    missing edge cases, and violations of the project's conventions. For ArduPilot, those
    include one commit per subsystem, parameter names of at most 16 characters, concise
    comments, and no needless zero-initialisation of new/malloc memory.
  - Do not modify files.
  - Report each finding as `file:line`, severity (High/Medium/Low), a one-line description,
    and whether it is actionable. End with exactly `VERDICT: CLEAN` or `VERDICT: ISSUES`.
  - Put any scratch clones under `SCRATCH` (see the rules at the end), never in `/tmp`, and
    never make partial clones.

**On either host**, judge the reports before recording any review.

- The **coder** (`record.coder` in the snapshot, `claude` by default) judges every finding.
  When the coder is codex, step 3 hands it the findings and it fixes or dismisses each
  one; you still check its dismissals against the rules below.
  - **Fix** the real ones.
  - **Dismiss** a false positive only with a concrete reason that you can point to in the
    code.
  - **Ask** instead of dismissing when a High-severity correctness finding seems wrong to
    you, or when the reviewers disagree on design.
- The review **passes** if it reports nothing actionable, or if every actionable finding
  was dismissed with a reason. Record the result using the reviewed snapshot's `pr.base`
  for `REVIEWED_BRANCH`:
  `H record KEY <kind> pass|fail --head LH --base REVIEWED_BRANCH --merge-base BASE --note "<n fixed, n dismissed: why>"`

### 3. Fix

**Who writes the fix.** `record.coder` is the coder, `claude` or `codex`. The helper switches it
from claude to codex automatically after 4 fix rounds; `H bump` reports `"switched": true`
when that happens. Changing which LLM writes the code usually breaks a deadlock in which one
LLM keeps fixing and the other keeps finding new problems.

- **coder = claude in Claude Code**: you make the edits yourself.
- **coder = claude in Codex**: follow the detached-worktree procedure below, using
  `claude -p --permission-mode acceptEdits --tools Read,Glob,Grep,Edit,Write --session-id UUID < FILE`
  in FIXDIR for the edit. Generate a fresh UUID for each round. For the one retry use
  `--resume UUID` in place of `--session-id UUID`. Run tests yourself and inspect the changes.
- **coder = codex**: Codex makes the edits, and you do everything around them.
  - Create a fresh detached worktree at `LH` under `SCRATCH` (call it `FIXDIR`).
    Populate pinned submodules there when needed. Run the fixer and its tests there.
  - Collect every actionable finding of this round: both local reviews, AP-Review, and the
    relevant CI log tail. Give each one its `file:line` and the reviewer's text,
    unfiltered and without your opinion of it.
  - Write the prompt to a file with the Write tool, e.g. `SCRATCH/shepherd-OWNER-REPO-NNNN-fix.txt`,
    and run Codex as its own background Bash call reading it on stdin:

        cd FIXDIR && CODEX_THREAD=shepherd-OWNER-REPO-NNNN-fix codex-session --new < SCRATCH/shepherd-OWNER-REPO-NNNN-fix.txt

    The prompt says "git" and "push", so the push gate denies it inline in the command,
    heredocs included. Delete the file once the round is done.

  - The prompt says:
    - you are fixing review findings for branch BRANCH, commits `BASE..LH`, in the detached worktree
      FIXDIR, followed by the findings;
    - for each finding, either make the smallest correct fix by editing the working tree,
      or dismiss it with a concrete reason that points at the code;
    - follow the repo's conventions and keep comments concise; never reference local paths;
    - you may build and run tests;
    - do **not** run any git command that changes refs, the index or history (no commit,
      add, rebase, reset, checkout, stash or push);
    - end with one line per finding, `FIXED file:line …` or `DISMISSED file:line: reason`.
  - Then inspect `git -C FIXDIR status`, `git -C FIXDIR diff` and any new files.
    - Check that only files relevant to the findings changed.
    - Check each `DISMISSED` against the rules in step 2. A dismissed High finding, or a
      design disagreement, means **ask**.
    - Do not rewrite Codex's code. If the diff is broken, or the build or tests fail, send
      the failure back to the same Codex thread once:
      `cd FIXDIR && CODEX_THREAD=shepherd-OWNER-REPO-NNNN-fix codex-session < FILE`, without `--new`, with
      the prompt in a file as above. If it fails again, **ask**.
    - Discard a failed round by removing only its temporary worktree.
  - Build, test and commit the accepted changes in `FIXDIR` under the conventions below.
    Take another snapshot. If the PR is still active, the original checkout is clean
    on BRANCH at `LH`, and the gate in step 1 passes, fast-forward it with
    `git -C DIR merge --ff-only <tested-commit>`. If any check or the merge fails,
    preserve the worktree and **ask**. Remove it after a successful transfer.

In both cases:

- Make the smallest change that fixes the finding.
- Follow the repo's commit conventions:
  - For ArduPilot, put each subsystem in its own commit, prefixed `Subsystem: ...`.
  - Prefer `--fixup` plus autosquash into the commit that introduced the bug when the
    history is meant to be clean.
  - Never add AI/Claude attribution trailers or session links.
- Commit messages that mention the word "push" must go through `git commit -F FILE`, with
  the file written by the Write tool. Otherwise the push gate denies the command.
- Build or test the change with the narrowest thing that exercises it before you commit:
  - for ardupilot, a `./waf` build of an affected board or SITL, plus the relevant
    autotest when behaviour changed;
  - for Python repos, their test suite or a flake8 run on the touched files.
- Never use `--uds` for SITL.
- After each batch of fixes, run `H bump KEY`.
  - If it returns `"ask": true`, **ask**: the PR is not converging. That happens after 8
    rounds, or 4 rounds after a late switch, so Codex always gets 4 rounds as coder.
  - If it returns `"switched": true`, say so in the end-of-tick message. The next fix round
    uses Codex.
  - Also **ask** if the same finding comes back after it was fixed, unless the coder has
    not yet switched. In that case run `H coder KEY codex` and let Codex try it.
- Rebase (step 4a), take a new `H snapshot KEY`, then go back to step 2. Repeat at most 3 review→fix cycles in one
  tick, then let the next tick continue.

### 4a. Rebase before every update

Rebase onto the latest `pr.base` branch of the remote that points at `pr.repo`. Identify the
remote with `H remotes DIR OWNER/REPO` (using `pr.repo`).

- Do this once your fixes are committed and before the local reviews of step 2. That way
  the reviews, and the build, run on the commit that will actually be pushed.
- Save `PRHEAD` from the pre-rebase snapshot's `pr.head` (full SHA).
- Commands:
  - `git -C DIR fetch <upstream> <base>`
  - if `FETCH_HEAD..HEAD` contains fixup commits, run
    `GIT_SEQUENCE_EDITOR=: git -C DIR rebase -i --autosquash FETCH_HEAD` even when
    the fetched base is already an ancestor. Otherwise run `git -C DIR rebase FETCH_HEAD`.
- On a conflict, run `git rebase --abort`, then **ask**.
- After a rebase that moved anything, run `H rewritten KEY $(git -C DIR rev-parse HEAD) --from-head PRHEAD`.
  The gate then knows the divergence from the PR head is ours. Rebuild before reviewing:
  a rebase can break the build even when there are no conflicts.
- Never push only to rebase. A rebase resets all four goals, so rebase only as part of an
  update that is going out anyway. The one exception is a `CONFLICTING` PR.

### 4. Push

Immediately before pushing, run `H snapshot KEY` again. Require an active record and
reapply step 1 to the fresh snapshot. Proceed only if the local head still equals the
reviewed `LH`, both local reviews pass at `LH`, and the fresh relation is `ahead N` or
`rewritten (ours, unpushed)`. Push as a standalone Bash command.

- Push the reviewed commit itself, `LH` as a full sha, not the branch name. A commit
  added to the branch after the reviews then can't go out unreviewed. If
  `git -C DIR rev-parse BRANCH` is no longer `LH`, go back to step 1 instead.
- Pin the lease to the fresh snapshot's `pr.head` (PRHEAD, full SHA). For a
  non-fast-forward update, require `record.rewritten_from` to equal PRHEAD.
  If it differs or is missing, stop and **ask**.

      git -C DIR push --force-with-lease=BRANCH:PRHEAD REMOTE LH:refs/heads/BRANCH

  A bare `--force-with-lease` checks the remote-tracking ref, which a background fetch
  may have moved on, so it could overwrite a push that arrived after the snapshot.

- In Claude, only if the rebase moved nothing and there are only new commits, a plain
  `git -C DIR push REMOTE LH:refs/heads/BRANCH` will do.
- The `push.default` setting does not matter, because the command names the remote and
  branch explicitly.
- In Codex use the installed and trusted Shepherd Bash hooks. For the reviewed push,
  use the resolved absolute checkout path and pin PRHEAD to the fresh snapshot's `pr.head`.

      git -C DIR push --no-follow-tags --force-with-lease=refs/heads/BRANCH:PRHEAD -- REMOTE LH:refs/heads/BRANCH

  The hooks check the owning thread, both reviews, the last snapshot and the shared
  allow list. If the user's instructions reserve this push for them or the hooks
  are unavailable, **ask** with the exact command.
- If the push gate denies the push, **ask**: give the user the hook's message
  and the git-allow-push command. Never try another form of push.
- After a push, AP-Review re-reviews on its hourly sweep, and CI restarts. Both goals now
  show `waiting`/`pending`, which is expected. Stop this PR's tick here.

### 5. CI (only when the PR head equals `LH`)

- `ci.overall == "fail"`:
  - For a failing check whose `url` points to `pr.repo/actions/runs/<id>` on GitHub, read the
    relevant tail of `gh run view <id> -R <pr.repo> --log-failed`. For an external check,
    inspect the linked provider if available. If diagnosis or a rerun needs user access, **ask**.
  - **Caused by the PR**: fix it (step 3).
  - **Clearly infrastructure or flaky**, such as a runner lost, a network fetch failure, or
    a timeout in an unrelated test: for an Actions run, re-run the failed jobs once per head with
    `gh run rerun <id> -R <pr.repo> --failed`, and log it in the record with
    `H set KEY active --note "rerun ..."`.
  - **The second time on the same head, or unsure**: **ask**.
- `pending`: nothing to do this tick.
- `none` (the repo has no CI checks): the PR can never finish. Once the other three goals
  pass, **ask** whether to stop here or wait for CI to be added.

### 6. AP-Review (only when the PR head equals `LH`)

- `goals.apreview` is `waiting`: nothing to do. The bot sweeps hourly.
- `fail (COMMENT|REQUEST CHANGES)` at the current head:
  - Read `apreview.body`. The full report link is in it if you need more detail.
  - Judge each finding as in step 2. Fix the real ones, batched with any CI fixes, so that
    one push serves both.
  - If you would dismiss a finding, **ask**. A dismissal leaves the bot's verdict
    unchanged, so the loop cannot finish without the user, who may want to reply on the
    PR.
  - Never post, edit or resolve PR comments or reviews yourself.

### 7. Done

When `goals.all_pass` is true:

- run `H set KEY done --note "all four goals at <head>"`;
- tell the user the PR is ready for them to mark ready-for-review. Never change the
  draft state yourself;
- use `PushNotification` if it is available.

### End of tick

- Reconcile the loop as in Start step 2. A blocked PR keeps the loop going, so the sweep notices when the user
  merges or closes it.
- End with **one short message**.
  - When nothing changed, a single line is enough, e.g.
    `shepherd: <PR> waiting on AP-Review (pushed <sha>, CI green)`.
  - Otherwise, list what was fixed and pushed, and give any questions.

## Questions — stop and ask

Ask when something comes up that only the user can answer: a judgment call, a disagreement
with a reviewer, a design change, a rebase with conflicts, a denied push, unknown local
changes, repeated CI flakiness, or no convergence.

1. Run `H set KEY blocked --question "<the question, self-contained, with file:line or PR
   links>"`. This stops the work on **that PR only**; others continue, and the sweep
   still checks it each tick.
2. Put the question prominently in the final message of the tick. Use `PushNotification`
   if it is available, since the user may be away.
3. Never guess an answer to keep the loop moving.

The user answers with `$shepherd resume NNNN <answer>` in Codex or
`/shepherd resume NNNN <answer>` in Claude Code.

## Rules that always apply

- **Draft PRs with the AIReview label only.** The helper enforces this at start and on every
  tick.
- **Pushes** must be standalone commands to an allow-listed target. Never touch
  `~/.claude/push_allow_list.jsonl`.
- **Never do these outward-facing actions:**
  - post PR comments or reviews;
  - edit the PR title or description;
  - change labels or draft state;
  - request reviewers;
  - merge.
  The only GitHub-side actions allowed are the push in step 4 and the one CI re-run in
  step 5.
- **Bulk data:** never put bulk working data under `/tmp`, which may be RAM. Use `SCRATCH`:
  the directory in `$SHEPHERD_SCRATCH` if it is set, else `~/.cache/shepherd`. Create it if
  needed, and remove what you put there afterwards.
- **What may appear in commits:** never reference local directory layouts in commits or
  code.

# push gate

Claude Code sessions may only `git push` to (repo, remote, branch) targets you
have allowed one by one. Every other push is denied.

| File | What |
|---|---|
| `claude-push-gate` | PreToolUse hook on Bash. It allows a push only when it is a standalone command to an allow-listed target, and denies anything else that might push. |
| `git-allow-push` | manages the allow list `~/.claude/push_allow_list.jsonl` |
| `test-claude-push-gate.py` | tests the hook against a private copy with a scratch allow list and scratch repos |

## Install

    ln -s $PWD/claude-push-gate $PWD/git-allow-push ~/bin/

then add the hook to `~/.claude/settings.json`. `onFailure: block` makes a crash
in the hook deny the command rather than let it through:

```json
"hooks": {
  "PreToolUse": [
    {
      "matcher": "Bash|Monitor",
      "hooks": [
        {"type": "command", "command": "/home/USER/bin/claude-push-gate",
         "timeout": 15, "onFailure": "block"}
      ]
    }
  ]
}
```

The `Monitor` tool runs shell commands too, so the hook checks both tools.

Don't also add settings deny rules for `git push`, because those would block the
allowed pushes too.

## Codex

The Codex hooks also apply to fixer and reviewer sessions. A read-only command such as
`git log --grep push` or `git diff -- Shepherd/push-gate/` can trigger the same denial.

From this directory, install a user-owned copy of the checker outside the checkout:

    install -Dm755 claude-push-gate ~/.codex/hooks/shepherd-push-gate

Install [hooks.json](hooks.json) as `$CODEX_HOME/hooks.json` (default
`~/.codex/hooks.json`). If you already have hooks, append the two matcher groups to
the corresponding event arrays. Start Codex and review and trust both entries in
`/hooks`. Reinstall the checker after updating it. The Bash hooks share Claude's
`~/.claude/push_allow_list.jsonl` and its pinned push URLs.

`PreToolUse` denies unrecognized pushes and checks the active thread's PR,
checkout, remote, destination branch and full reviewed SHA. `PermissionRequest`
repeats the checks to approve an eligible escalation. Unrelated shell commands
continue through normal approval. Codex denies pushes outside the owning Shepherd
thread, even to listed branches. A missing checker blocks shell calls until the
checker is restored or the hooks are disabled in `/hooks`. Every Codex push requires a lease pinned to
the observed PR head. Each push needs a successful Shepherd snapshot within five minutes with both
local reviews passing. The approval covers only the checkout, remote, branch and
push URLs that snapshot resolved, and lapses when the next snapshot starts or
another session claims the PR or checkout. For process-bound claims, both hook
events must also be able to verify that the recorded client is still alive.
Because the push runs hooks unattended, only the
repository's default hooks directory is trusted: the approval is refused when
`core.hooksPath` is set at all, or when that directory, `pre-push`, or `reference-transaction` is
a symlink leading outside it. If your global instructions reserve pushes for you, add
an exception for this reviewed Shepherd push.

The owning thread can write its review and snapshot records. These checks catch
accidental pushes. A thread could forge those records. The gate independently
checks the user's allow list, pinned push URLs, lease and hook configuration.
It trusts other Git configuration that can execute programs during a push,
including `credential.helper` and `core.fsmonitor`.

## git-allow-push

    git-allow-push                    current repo and branch, default remote
    git-allow-push DIR                the same, as if run after cd DIR
    git-allow-push -b pr-foo          pr-foo, in whichever worktree of this repo has it checked out
    git-allow-push -b pr-foo -r myfork --dir /path/to/checkout
    git-allow-push --list
    git-allow-push --remove           remove the entry for this repo, branch and remote
    git-allow-push --remove-all       remove every entry for this repo and its worktrees
    git-allow-push --prune            remove entries whose directory no longer exists

The default remote is `$GIT_ALLOW_PUSH_REMOTE`, else `origin`. Set it to the
name of the remote for your GitHub fork.

Entries record their repository's common Git directory so `--remove-all` can
revoke grants after a worktree is removed. For legacy entries, `--remove-all`
matches only the paths of this repository's current worktrees.

An entry records the remote's push URLs. If they change later, the push is
denied until you run `git-allow-push` again. `--remove` still works after the
remote has been deleted. Updates to the list are locked, so runs at the same
time can't undo each other.

## What the hook allows

Only this form, with nothing else in the command:

    [cd DIR &&] git [-C DIR]... push [safe opts] REMOTE BRANCH... [2>&1] [| tail N]

On top of the form, it checks that:
- a `cd` target is absolute, starts with `~` or `./`, and has no `..`. Bash
  resolves `..` logically and searches `CDPATH` for other relative names, so the
  hook can't be sure which repo it would be;
- each source is a local branch, `HEAD`, or a full 40-hex commit sha with an
  explicit destination (`SHA:refs/heads/pr-foo`, which shepherd uses to push
  exactly the commit it reviewed), never a revision like `pr-foo^`;
- every destination is on the allow list;
- an explicit destination is written in full (`HEAD:refs/heads/pr-foo`). Git
  matches a short destination name against the remote's refs, and that match
  could be a tag;
- the remote's push URLs are unchanged since the entry was added;
- no config widens or redirects the push: `remote.*.push`, `remote.*.mirror`,
  `remote.*.receivepack`, `remote.*.vcs`, `core.sshCommand`,
  `GIT_SSH`, `GIT_SSH_COMMAND`, `push.recurseSubmodules` or `submodule.recurse`
  enabling recursion, or `push.followTags` without `--no-follow-tags`. For
  settings that appear in more than one config file, it uses the value that
  takes effect.

`-C DIR` must not use `~` (only a `cd` target may); give an absolute path.

Push aliases are found in the starting directory and in any directory the
command switches to with `cd` or `-C`, in any case and through chains of aliases.
A `user:password@` or a query string in a URL is hidden in the hook's messages.

`onFailure: block` needs a Claude Code version that supports it. On an older
version a crashing hook would let the command through.

A command in any other shape that contains "git" and the word "push" is denied,
including where shell expansion would build the word (`pu${x}sh`, `$'\x70ush'`),
or where the git subcommand itself comes from an expansion (`git $cmd`). This
includes a commit message or a file name; `git stash push` is the one exception.
With `help.autocorrect` turned on in git config, every git command is denied,
because git would run a mistyped command (`git psuh`) as a push; unset it. To get
past the word check:
- write commit messages with the Write tool and use `git commit -F FILE`;
- use a glob for file names, e.g. `~/bin/*-allow-p*`.

The hook guards against pushes made by mistake; it is not a sandbox. A script
written by one command and run by a later command can't be seen from here.

## Tests

    ./test-claude-push-gate.py        prints FAILURES: 0

The tests work in scratch repos with their own allow list and aliases, and never
touch the real allow list.

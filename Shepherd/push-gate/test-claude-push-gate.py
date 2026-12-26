#!/usr/bin/env python3
# tests for claude-push-gate (next to this script); runs a private copy against a scratch allow list
import atexit, datetime, hashlib, json, os, shutil, subprocess, sys, tempfile, time

# hermetic: no user or system git config (aliases, followTags, signing), a fixed identity
os.environ.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1',
                  GIT_AUTHOR_NAME='test', GIT_AUTHOR_EMAIL='test@example.com',
                  GIT_COMMITTER_NAME='test', GIT_COMMITTER_EMAIL='test@example.com')
for key in ('GIT_SSH', 'GIT_SSH_COMMAND'):
    os.environ.pop(key, None)
HOOK = os.path.join(os.path.dirname(os.path.realpath(__file__)), 'claude-push-gate')
d = tempfile.mkdtemp(prefix='gate-test-')  # keep "push" out of the paths in the test commands
atexit.register(shutil.rmtree, d, True)
R, B = os.path.join(d, 'repo'), os.path.join(d, 'other')
allow_file = os.path.join(d, 'allow.jsonl')
hook = os.path.join(d, 'gate')
REAL = "os.path.expanduser('~/.claude/push_allow_list.jsonl')"
src = open(HOOK).read()
assert src.count(REAL) == 1, 'cannot point the hook copy at the scratch allow list'
src = src.replace(REAL, repr(allow_file))
open(hook, 'w').write(src)
os.chmod(hook, 0o755)

def sh(c, cwd=R):
    subprocess.run(c, shell=True, cwd=cwd, check=True, capture_output=True)

for repo in (R, B):
    sh(f'git init -q -b master {repo}', d)
    sh('git commit -q --allow-empty -m x && git remote add fork /nonexistent && git remote add origin /nonexistent2 '
       '&& git checkout -q -b pr-foo && git tag v1', repo)
# repo-local aliases that expand to a push
sh("git config alias.pfork 'push fork master' && git config alias.preview '!git push fork HEAD'")
sh("git config alias.pother 'push origin master'", B)
sh("git config alias.chain1 chain2 && git config alias.chain2 'push fork master'")
sh("git config alias.outer '!git chain1' && git config alias.wrapper outer")
subprocess.run(['git', 'config', 'alias.splitword', '!git pu""sh'], cwd=R, check=True)
sh("git config alias.withopts '-c a=b chain1'")
sh("git config alias.inspect '!git status'")
with open(allow_file, 'w') as f:
    f.write(json.dumps({'dir': R, 'remote': 'fork', 'branch': 'pr-foo', 'pushurls': ['/nonexistent']}) + '\n')

def gate(cmd, cwd=R, tool='Bash', env=None):
    inp = json.dumps({'tool_name': tool, 'cwd': cwd, 'tool_input': {'command': cmd}})
    out = subprocess.run([hook], input=inp, capture_output=True, text=True, env=env)
    if out.returncode:
        return 'ERROR'
    return json.loads(out.stdout)['hookSpecificOutput']['permissionDecision'] if out.stdout.strip() else 'none'

P = 'git push fork pr-foo'
cases = [('allow', c) for c in [
    P, 'git push -f fork pr-foo', 'git push -fu fork pr-foo', 'git push --force-with-lease fork HEAD',
    'git push fork HEAD:refs/heads/pr-foo', 'git push fork +pr-foo',
    'git -C . push --force-with-lease=pr-foo:0123456789abcdef0123456789abcdef01234567 fork pr-foo', 'git push fork refs/heads/pr-foo:refs/heads/pr-foo',
    f'cd {R} && {P}', P + ' 2>&1', P + ' 2>&1 | tail -3', 'git push fork -- pr-foo', "git push 'fork' \"pr-foo\"",
    '  ' + P + '  ']] + [('deny', c) for c in [
    'x=g; ${x}it push origin master', 'g${x}it push origin master', "g$'\\x69't push origin master",
    '/usr/bin/gi? push fork pr-foo', 'gi[t] push origin master', 'gi* push fork pr-foo',
    P + ' 2>&1 | head -1', 'git splitword', 'git withopts',
    'gh pr merge 12', 'gh pr update-branch 12', 'gh api -X PUT repos/o/r/pulls/12/merge',
    'git push fork', 'git push origin pr-foo', 'git push fork master', 'git push fork pr-foo master',
    'git push fork :pr-foo', 'git push fork v1:pr-foo', 'git push fork HEAD:pr-foo', 'git push fork pr-foo:pr-foo',
    f'cd {B} && git pother', f'git -C {B} pother', f'cd {d} && cd other && git pother', 'git push fork pr-foo:refs/tags/x',
    'git pfork; true', 'git pfork&&true', 'git pfork|cat', '(git pfork)', 'git pfork&',
    f'cd "{B}";git pother', f'cd -- "{B}" && git pother',
    f'git -C {d} -C other pother', 'git -C "$d" unknown-alias', 'cd -- "$d"; git pfork',
    'gh pr -R o/r merge', 'gh api repos/o/r/merges -fbase=main',
    'gh api -X PUT repos/o/r/pulls/12/update-branch', 'gh api repos/o/r/merge-upstream -Fbranch=main',
    'git push --all fork', 'git push --mirror fork', 'git push --tags fork pr-foo',
    'git push --delete fork pr-foo', 'git push --recurse-submodules=on-demand fork pr-foo',
    'git push --repo=x fork pr-foo', 'git push -o x fork pr-foo', 'git push --receive-pack=x fork pr-foo',
    'git push', f'git status && {P}', f'git add -A && git commit -m x && {P}',
    'for b in pr-foo; do git push fork $b; done', 'if true; then git push origin x; fi',
    '{ git push origin x; }', '! git push origin x', '>/dev/null git push origin x',
    '/usr/lib/git-core/git-push origin x', 'git subtree push --prefix=x origin x', 'git send-pack /x master',
    'g\\it push origin x', "gi''t push origin x", "git pu''sh origin x", 'git \\\npush origin x',
    'echo `git push origin x`', 'echo "$(git push origin x)"', 'cd x # note\ngit push origin x',
    'echo "<<EOF"\ngit push origin x', 'cat <<<EOF\ngit push origin x',
    'git -c alias.p=push p origin x', 'git config alias.p push; git p origin x',
    f'export GIT_DIR=x; {P}', f'GIT_DIR=x {P}', f'PATH=/x:/usr/bin {P}', f'false && cd {R}; {P}', f'cd {R} & {P}',
    'echo git push origin x | bash', "bash -c 'git push origin x'", 'gh repo sync',
    'git config help.autocorrect immediate', 'git pfork', 'git preview', f'{P}; git push origin master']] + [
    ('none', c) for c in [
    'git status', 'git log --oneline | head -3', 'git stash push -m wip', 'ls push', 'pushd /tmp', 'echo hello',
    'docker push foo', 'echo "$label" push', "cat <<'EOF' > /dev/null\nhello\nEOF", 'git commit -m "fix the parser"']]

bad = 0
def check(want, got, label):
    global bad
    ok = want == got
    bad += not ok
    print(f"{'ok ' if ok else 'BAD'} want={want:5} got={got:5} {label}")

for want, c in cases:
    check(want, gate(c), repr(c)[:70])
for c in ['cd ~/src/repo && git status', 'cd "$d" && git log', 'git -C "$d" status',
          'cd /nonexistent && git status', "echo 'unbalanced && git status",
          'git clone /nonexistent ap && cd ap && git submodule update --init --recursive',
          'cd ../ardupilot && git submodule status', 'git -C "$WT" submodule status',
          'cd .. && grep -rn git README', 'cd "$x" && echo git unknown-word']:
    check('none', gate(c), c)
for prefix in ('timeout 60', 'nice -n 5', 'stdbuf -oL', 'time -p'):
    check('deny', gate(f'{prefix} git -C ../other pother'), f'{prefix} with a repo-local alias')
    check('deny', gate(f'cd "$x" && {prefix} git pother'), f'{prefix} in an unresolved directory')
for c in ['{ git -C ../other pother; }', 'cd "$x" && { git pother; }',
          'git --git-dir=../other/.git pother', 'git --git-dir ../other/.git pother',
          'GIT_DIR=../other/.git git -C . pother', 'export GIT_DIR=../other/.git; git pother',
          'pushd ../other && git pother', 'env -C ../other git pother',
          'env --chdir=../other git pother', "sh -c 'cd ../other && git pother'",
          "cd ../other && sh -c 'git pother'"]:
    check('deny', gate(c), c)
for c in ['git --git-dir=../other/.git status', 'GIT_DIR=../other/.git git log',
          'pushd ../other && git status', 'env -C ../other git submodule status',
          "sh -c 'cd ../other && git status'"]:
    check('none', gate(c), c)
check('deny', gate('cd "$x" && git unknown-alias'), 'unresolved directory with a possible alias')
check('deny', gate('cd "$x" && FOO=1 git unknown-alias'), 'unresolved directory, git after an assignment')
check('deny', gate('cd ~/other && git pother', env=dict(os.environ, HOME=d)), 'alias under home')
check('none', gate('cd ~/other && git unknown-alias', env=dict(os.environ, HOME=d)), 'resolved home directory')
check('deny', gate('git -C repo status;git -C other pother', cwd=d), 'independent relative -C targets')
check('deny', gate(P, cwd=B), 'allowed triple from a different repo')
check('deny', gate(P, cwd=d), 'from a non-repo dir')
check('allow', gate(f'git -C {R} push fork pr-foo', cwd=d), 'git -C from elsewhere')
check('deny', gate('git push fork pr-foo^:refs/heads/pr-foo'), 'source is a revision expression')
SHA = subprocess.run(['git', '-C', R, 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
# Exercise both native Codex events with a real checkout and an isolated HOME.
codex_home_dir = os.path.join(d, 'codex-user')
state_dir = os.path.join(codex_home_dir, '.claude', 'shepherd')
os.makedirs(state_dir)
snapped = time.time()
record = dict(state='active', dir=R, remote='fork', branch='pr-foo', push_head=SHA, last_head=SHA,
              push_target=dict(dir=R, remote='fork', branch='pr-foo', at=snapped,
                               urls=hashlib.sha256(b'/nonexistent').hexdigest()),
              reviews={k: dict(head=SHA, result='pass') for k in ('claude', 'codex')})

def codex_case(cmd, want, sid='abc'):
    for event in ('PreToolUse', 'PermissionRequest'):
        inp = dict(hook_event_name=event, tool_name='Bash', cwd=B, session_id=sid,
                   tool_input={'command': cmd})
        with open(os.path.join(state_dir, 'codex-abc.json'), 'w') as f:
            json.dump(dict(host='codex', session='codex-abc', prs={'owner/repo#1': record}), f)
        out = subprocess.run([hook, '--codex', event], input=json.dumps(inp), capture_output=True,
                             text=True, check=True, env=dict(os.environ, HOME=codex_home_dir))
        result = 'none'
        if out.stdout.strip():
            decision = json.loads(out.stdout)['hookSpecificOutput']
            assert decision['hookEventName'] == event
            result = decision['permissionDecision'] if event == 'PreToolUse' else decision['decision']['behavior']
        check('none' if event == 'PreToolUse' and want == 'allow' else want, result, event + ' ' + cmd)

prefix = f'git -C {R} push --no-follow-tags'
ref = f'-- fork {SHA}:refs/heads/pr-foo'
cmd = prefix + f' --force-with-lease=refs/heads/pr-foo:{SHA} ' + ref
codex_case(cmd, 'allow')
codex_case(prefix + ' ' + ref, 'deny')
record['last_head'] = 'b' * 40
codex_case(prefix + ' --force-with-lease=refs/heads/pr-foo:' + record['last_head'] + ' ' + ref, 'deny')
record['last_head'] = SHA
codex_case('git status', 'none')
codex_case(cmd, 'deny', sid='other')
codex_case(cmd.replace('pr-foo', 'master'), 'deny')
codex_case(cmd.replace(SHA, 'HEAD'), 'deny')
codex_case(cmd + ' | tail -2', 'deny')
codex_case(cmd + ' && true', 'deny')
codex_case(prefix + ' --force ' + ref, 'deny')
# the approval is bound to the target and push URLs its snapshot resolved
for field, value in (('remote', 'origin'), ('dir', B), ('urls', 'x'), ('at', None), ('at', snapped - 301)):
    saved = record['push_target'][field]
    record['push_target'][field] = value
    codex_case(cmd, 'deny')
    record['push_target'][field] = saved
del record['push_target']
codex_case(cmd, 'deny')
record['push_target'] = dict(dir=R, remote='fork', branch='pr-foo', at=snapped,
                             urls=hashlib.sha256(b'/nonexistent').hexdigest())
# another session's claim on the PR or the checkout, newer than the snapshot, voids the approval
rival = os.path.join(state_dir, 'rival.json')
def claim(key, **fields):
    with open(rival, 'w') as f:
        json.dump(dict(session='rival', prs={key: dict(dict(state='active', dir=B, branch='x'), **fields)}), f)
claim('Owner/Repo#1', updated=snapped + 1)
codex_case(cmd, 'deny')
claim('owner/repo#1', state='blocked', updated=snapped - 9,
      last_check_iso=datetime.datetime.fromtimestamp(snapped + 5).astimezone().isoformat(timespec='seconds'))
codex_case(cmd, 'deny')
claim('owner/repo#2', dir=R, branch='pr-foo', updated=snapped + 1)
codex_case(cmd, 'deny')
claim('owner/repo#1')
codex_case(cmd, 'deny')
claim('owner/repo#1', updated=snapped - 9)  # a stale claim from before the snapshot
codex_case(cmd, 'allow')
claim('owner/repo#1', state='stopped', updated=snapped + 1)
codex_case(cmd, 'deny')
for finished in ('done', 'stopped', 'merged'):
    claim('owner/repo#1', state=finished)
    codex_case(cmd, 'allow')
claim('owner/repo#2', dir=R, branch='other', updated=snapped + 1)
codex_case(cmd, 'allow')
os.unlink(rival)
# an unattended push only runs hooks from the default hooks directory
outside = os.path.join(d, 'hooks')
default = os.path.join(R, '.git', 'hooks')
os.makedirs(os.path.join(R, 'tools'))
os.makedirs(outside)
os.makedirs(default, exist_ok=True)
for path in ('tools', os.path.join(R, 'tools'), outside, default):
    sh(f'git config core.hooksPath {path}')
    codex_case(cmd, 'deny')
sh('git config --unset core.hooksPath')
codex_case(cmd, 'allow')
prepush = os.path.join(default, 'pre-push')
for link_to, verdict in ((os.path.join(R, 'tools', 'check'), 'deny'), (os.path.join(outside, 'check'), 'deny'),
                         ('checks/run', 'allow')):
    os.symlink(link_to, prepush)
    codex_case(cmd, verdict)
    os.unlink(prepush)
os.rename(default, default + '.real')
os.symlink(outside, default)
codex_case(cmd, 'deny')
os.unlink(default)
os.rename(default + '.real', default)
codex_case(cmd, 'allow')
sh('git remote set-url --push fork /changed')
codex_case(cmd, 'deny')
sh('git remote set-url --push fork /nonexistent')
record['reviews']['codex']['result'] = 'fail'
codex_case(cmd, 'deny')
record['reviews']['codex']['result'] = 'pass'
record.update(rewritten_from='b' * 40, last_head='b' * 40)
lease_cmd = prefix + ' --force-with-lease=refs/heads/pr-foo:' + record['last_head'] + ' ' + ref
codex_case(lease_cmd, 'allow')
codex_case(cmd, 'deny')
record['state'] = 'blocked'
codex_case(lease_cmd, 'deny')

check('allow', gate(f'git push --force-with-lease=pr-foo:{SHA} fork {SHA}:refs/heads/pr-foo'), 'exact commit to the branch')
check('deny', gate(f'git push fork {SHA}:refs/heads/master'), 'exact commit to another branch')
check('deny', gate(f'git push fork {SHA}'), 'commit without a destination')
check('deny', gate(f'git push fork {"0" * 40}:refs/heads/pr-foo'), 'commit that does not exist')
inp = json.dumps({'tool_name': 'Bash', 'cwd': R,
                  'tool_input': {'command': 'git push https://u:secret@example.com/x.git pr-foo'}})
out = subprocess.run([hook], input=inp, capture_output=True, text=True).stdout
check('none', 'leaked' if 'secret' in out else 'none', 'URL credentials in the command are not echoed')
for scheme in ('ssh', 'https'):
    cmd = f'git push --repo={scheme}://user:secret@example.com/x fork pr-foo'
    inp = json.dumps({'tool_name': 'Bash', 'cwd': R, 'tool_input': {'command': cmd}})
    out = subprocess.run([hook], input=inp, capture_output=True, text=True, check=True).stdout
    res = json.loads(out)['hookSpecificOutput']
    check('deny', res['permissionDecision'] if 'secret' not in out and '***@' in out else 'leaked',
          f'{scheme} credentials redacted from rejected push option')
check('deny', gate('git push fork pr-foo~1:refs/heads/pr-foo'), 'source is a revision expression (~)')
check('deny', gate(f'cd {R}/.. && cd repo && {P}'), 'cd target with ..')
check('deny', gate(f'cd repo && {P}', cwd=d), 'relative cd target (CDPATH)')
check('allow', gate(f'cd ./repo && {P}', cwd=d), 'cd ./ target')
check('deny', gate(f"cd '~/x' && {P}"), 'quoted ~ in cd target (bash keeps it literal)')
check('deny', gate('git push origin master', tool='Monitor'), 'push through the Monitor tool')
check('deny', gate('git PFORK'), 'alias in another case')
check('deny', gate('git chain1'), 'alias that expands to a push alias')
check('deny', gate('git outer'), 'shell alias invoking a push alias')
check('deny', gate('git wrapper'), 'ordinary alias invoking a shell push alias')
check('none', gate('git inspect'), 'shell alias invoking status')
for c in ["git $'\\x70ush' fork master", 'git pu${x}sh fork master', 'git pu$(true)sh fork master',
          'git pu`true`sh fork master', 'git $x fork master', 'git -C /tmp $(echo x) fork']:
    check('deny', gate(c), f'expansion hides the subcommand: {c}')
for c in ['git log $(git rev-parse HEAD)', 'git commit -m "$msg"']:
    check('none', gate(c), f'ordinary use of $: {c}')
sh('git config help.' + 'autocorrect immediate')
check('deny', gate('git psuh fork master'), 'mistyped command with help.autocorrect on')
sh("git config help.autocorrect 'git+ssh://host/path?token=secret'")
out = subprocess.run([hook], input=json.dumps({'tool_name': 'Bash', 'cwd': R,
                     'tool_input': {'command': 'git status'}}), capture_output=True, text=True, check=True).stdout
res = json.loads(out)['hookSpecificOutput']
check('deny', res['permissionDecision'] if 'secret' not in out and '?***' in out else 'leaked',
      'query redacted from non-HTTP URL in denial')
sh('git config --unset help.' + 'autocorrect')
check('none', gate('git status'), 'help.autocorrect unset again')
os.makedirs(os.path.join(d, 'sp ace'))
sh(f"git init -q '{os.path.join(d, 'sp ace')}' && git -C '{os.path.join(d, 'sp ace')}' config alias.pspace 'push origin x'", d)
check('deny', gate(f"cd '{os.path.join(d, 'sp ace')}' && git pspace", cwd=d), 'alias in a quoted repo path with spaces')
check('deny', gate('gh api -X PUT repos/o/r/contents/f -f message=x'), 'gh api writing contents')
check('deny', gate('gh api repos/o/r/merges -f base=main -f head=x'), 'gh api merges')
for mutation in ('updateRef', 'createRef', 'createCommitOnBranch', 'mergeBranch', 'updateRefs', 'enablePullRequestAutoMerge'):
    check('deny', gate(f"gh api graphql -f query='mutation {{ {mutation}(input: $input) {{ clientMutationId }} }}'"),
          f'GraphQL {mutation} mutation')
check('none', gate("gh api graphql -f query='{viewer{login}}'"), 'read-only GraphQL')
check('none', gate('gh api repos/o/r/pulls/12/merge'), 'read PR merge status')
check('none', gate('gh api repos/o/r/contents/README.md'), 'gh api reading contents')
check('none', gate('git status', tool='Monitor'), 'ordinary Monitor command')

sh('git branch refs/heads/pr-foo')
check('deny', gate('git push fork refs/heads/refs/heads/pr-foo'), 'implicit nested branch destination')
sh('git symbolic-ref HEAD refs/heads/refs/heads/pr-foo')
check('deny', gate('git push fork HEAD'), 'HEAD on nested branch')
sh('git symbolic-ref HEAD refs/heads/pr-foo')
for key in ('core.sshCommand', 'remote.fork.vcs'):
    sh(f'git config {key} test')
    check('deny', gate(P), key)
    sh(f'git config --unset {key}')
for key in ('GIT_SSH', 'GIT_SSH_COMMAND'):
    os.environ[key] = 'test'
    check('deny', gate(P), key)
    del os.environ[key]

# config that changes what an allowed push does
for setup, undo, label in [
        ('git config remote.fork.pushurl /evil', 'git config --unset remote.fork.pushurl', 'pushurl changed'),
        ('git config url./evil.pushInsteadOf /nonexistent', 'git config --unset url./evil.pushInsteadOf', 'pushInsteadOf'),
        ('git config remote.fork.mirror true', 'git config --unset remote.fork.mirror', 'remote mirror'),
        ('git config remote.fork.push +refs/heads/*:refs/heads/*', 'git config --unset remote.fork.push', 'remote.push refspec'),
        ('git config push.followTags true', 'git config --unset push.followTags', 'push.followTags'),
        ('git config push.recurseSubmodules on-demand', 'git config --unset push.recurseSubmodules', 'recurseSubmodules'),
        ('git config submodule.recurse true', 'git config --unset submodule.recurse', 'submodule.recurse'),
        ('git config --add remote.fork.mirror false && git config --add remote.fork.mirror true',
         'git config --unset-all remote.fork.mirror', 'mirror set twice, last true'),
        ('git config --add push.followTags false && git config --add push.followTags true',
         'git config --unset-all push.followTags', 'followTags set twice, last true')]:
    sh(setup)
    check('deny', gate(P), label)
    if label == 'push.followTags':
        check('allow', gate('git push --no-follow-tags fork pr-foo'), 'followTags with --no-follow-tags')
    sh(undo)
check('allow', gate(P), 'allowed again after config undone')
sh('git config push.recurseSubmodules no && git config submodule.recurse true')
check('deny', gate(P), 'submodule.recurse set after push.recurseSubmodules=no')
sh('git config --unset submodule.recurse && git config --unset push.recurseSubmodules')

# credentials in a changed push URL are not echoed back
sh("git config remote.fork.pushurl 'https://user:secret@example.com/x.git?token=secret'")
inp = json.dumps({'tool_name': 'Bash', 'cwd': R, 'tool_input': {'command': P}})
out = subprocess.run([hook], input=inp, capture_output=True, text=True).stdout
res = json.loads(out)['hookSpecificOutput'] if out.strip() else {}
check('deny', res.get('permissionDecision', 'none') if 'secret' not in out and '***@' in out else 'leaked',
      'push URL credentials redacted')
sh('git config --unset remote.fork.pushurl')

# bad allow-list content must not crash or allow
open(allow_file, 'a').write('not json\n{"dir": "x"}\n')
check('allow', gate(P), 'bad allow-list lines skipped')
open(allow_file, 'w').write(json.dumps({'dir': R, 'remote': 'fork', 'branch': 'pr-foo'}) + '\n')
check('deny', gate(P), 'entry without pushurls')
for raw in ['', 'null', '{"tool_name":"Bash","tool_input":null}', '{"tool_name":"Bash","tool_input":{"command":null}}']:
    out = subprocess.run([hook], input=raw, capture_output=True, text=True)
    check('none', 'ERROR' if out.returncode else ('none' if not out.stdout.strip() else 'decided'), f'odd input {raw!r}')

# A mutating helper command must preserve malformed hand-edited lines.
settings = os.path.join(d, '.claude')
os.mkdir(settings)
personal_list = os.path.join(settings, 'push_allow_list.jsonl')
original = '\nnot json\n'
with open(personal_list, 'w') as f:
    f.write(original)
helper = os.path.join(os.path.dirname(HOOK), 'git-allow-push')
result = subprocess.run([helper, '--prune'], env=dict(os.environ, HOME=d), capture_output=True, text=True)
with open(personal_list) as f:
    check('deny', 'deny' if result.returncode and 'bad line 2' in result.stderr and f.read() == original
          else 'ERROR', 'malformed allow list preserved on update')

# Grants must remain revocable after their worktree disappears.
open(personal_list, 'w').close()
wt = os.path.join(d, 'linked')
sh(f'git worktree add -q --detach {wt}')
def manage(*args):
    subprocess.run([helper, *args], cwd=R, env=dict(os.environ, HOME=d), check=True, capture_output=True)
manage('--dir', wt, '--branch', 'pr-foo', '--remote', 'fork')
manage('--dir', B, '--branch', 'pr-foo', '--remote', 'fork')
sh(f'git worktree remove {wt}')
unmounted = os.path.join(d, 'unmounted')
with open(personal_list, 'a') as f:
    for path in (R, unmounted):
        f.write(json.dumps({'dir': path, 'remote': 'fork', 'branch': 'pr-foo'}) + '\n')
manage('--remove-all')
with open(personal_list) as f:
    check('allow', 'allow' if [json.loads(line)['dir'] for line in f] == [B, unmounted] else 'ERROR',
          'repo grants revoked, unrelated and unmounted grants preserved')

print('FAILURES:', bad)
sys.exit(bad != 0)

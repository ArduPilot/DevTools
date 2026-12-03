#!/usr/bin/env python3
'''
State and status helper for the /shepherd skill.

State lives in ~/.claude/shepherd/<session id>.json so it survives compaction but is
private to one Claude or Codex session. Commands print JSON. `status` prints a table unless run with
`--all --json`.

  shepherd.py remotes DIR OWNER/REPO [--push]   matching fetch or push remotes
  shepherd.py resolve SPEC         PR facts + where to work + why it can't be shepherded
  shepherd.py add SPEC             resolve, refuse on errors, start tracking
  shepherd.py snapshot KEY         everything a tick needs for one tracked PR
  shepherd.py status [--all]       markdown table of tracked PRs (this session, or every live one)
  shepherd.py status --all --json  the same, as JSON (for the PR_Status page)
  shepherd.py record KEY claude|codex pass|fail --head SHA --base BRANCH --merge-base SHA [--note TEXT]
  shepherd.py set KEY STATE [--question TEXT] [--note TEXT]
  shepherd.py bump KEY             count one more fix round, print the total
  shepherd.py sweep                mark this session's PRs that were merged or closed
  shepherd.py coder KEY [claude|codex]  show / set who writes the fixes
  shepherd.py rewritten KEY SHA --from-head PRHEAD    after our own rebase/autosquash: SHA is ours, not user work
  shepherd.py cron [ID]            show / store the loop's cron job id
  shepherd.py list                 tracked PRs as JSON
  shepherd.py remove KEY

SPEC is NNNN, owner/repo#NNNN or a PR URL. KEY is owner/repo#NNNN or a bare number
when it is unambiguous among tracked PRs.
'''

import argparse
import datetime
import fcntl
import functools
import glob
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

# A nested CLI may inherit both IDs. The skill explicitly selects its host.
CODEX_ID = os.environ.get('CODEX_THREAD_ID') or os.environ.get('CODEX_SESSION_ID')
CLAUDE_ID = os.environ.get('CLAUDE_CODE_SESSION_ID')
HOST = os.environ.get('SHEPHERD_HOST') or ('claude' if CLAUDE_ID else 'codex')
SESSION = ('codex-' + CODEX_ID if CODEX_ID else None) if HOST == 'codex' else CLAUDE_ID
CODEX_HOME = os.path.abspath(os.path.expanduser(os.environ.get('CODEX_HOME') or '~/.codex'))
DEFAULT_CONFIG_DIR = os.path.expanduser('~/.claude')
CONFIG_DIR = os.path.abspath(os.path.expanduser(os.environ.get('CLAUDE_CONFIG_DIR') or DEFAULT_CONFIG_DIR))
STATE_DIR = os.path.expanduser('~/.claude/shepherd')
STATE_FILE = os.path.join(STATE_DIR, f'{SESSION}.json')
LOCK_FILE = os.path.join(STATE_DIR, '.lock')
ALLOW_FILE = os.environ.get('SHEPHERD_ALLOW_FILE') or os.path.expanduser('~/.claude/push_allow_list.jsonl')
LABEL = 'AIReview'
BOT = 'AP-Review'
AI_MARKER = 'AI-generated'
VERDICT_LINE = re.compile(r'^\s*\**\s*Verdict\s*:\s*\**\s*(ACCEPT|APPROVE|COMMENT|REQUEST[\s_]+CHANGES)[\s*.]*$', re.I)
REVIEWED_AT = re.compile(r'Reviewed at head `([0-9a-f]{7,40})`')
STATES = ('active', 'blocked', 'done', 'merged', 'stopped')
CODERS = ('claude', 'codex')
SWITCH_ROUNDS = 4   # fix rounds before the coder switches from claude to codex
LIMIT_ROUNDS = 8    # ask after this many, or SWITCH_ROUNDS after a late switch


class Die(Exception):
    pass


def die(msg):
    # main() prints it as JSON; status rows can catch it without polluting the table
    raise Die(msg)


def run(*cmd, cwd=None):
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else None


def git(d, *args):
    return run('git', '-C', d, *args)


def gh_json(*args):
    out = run('gh', *args)
    return json.loads(out) if out else None


def now():
    return time.strftime('%Y-%m-%d %H:%M')


def log_event(rec, text):
    rec.pop('push_head', None)  # a changed PR needs a fresh snapshot before its next push
    rec.setdefault('log', []).append(f'{now()} {text}')
    rec['updated'] = time.time()  # orders records across sessions, unlike the minute-precision log


# ---- state ----

def need_session():
    # without it every caller would share one state file and look like the same owner
    if HOST not in CODERS or not SESSION or not re.fullmatch(r'[a-zA-Z0-9_-]+', SESSION):
        die('run this from a Claude Code or Codex session with a session ID')


def lock():
    '''exclusive lock across sessions, held until exit'''
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    os.chmod(STATE_DIR, 0o700)  # protect state from older versions too
    f = open(LOCK_FILE, 'w')
    fcntl.flock(f, fcntl.LOCK_EX)
    return f


def load():
    need_session()
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except FileNotFoundError:
        return {'session': SESSION, 'cron': None, 'prs': {}}


def save(st):
    need_session()
    st['host'] = HOST
    if HOST == 'codex':
        st['config_dir'] = CODEX_HOME
        st.setdefault('cwd', os.getcwd())
        st['label'] = os.environ.get('CODEX_BUFFER_NAME') or st.get('label')
    else:
        st['config_dir'] = CONFIG_DIR
        st['pid'] = int(os.environ.get('CLAUDE_PID') or 0) or None
        st['pid_start'] = pid_start(st['pid']) if st['pid'] else None
        # set by the claude-code.el Emacs package; status falls back to the session's cwd
        st['label'] = os.environ.get('CLAUDE_BUFFER_NAME') or st.get('label')
    with tempfile.NamedTemporaryFile(mode='w', dir=STATE_DIR, delete=False) as f:
        json.dump(st, f, indent=1)
    os.replace(f.name, STATE_FILE)


def pid_start(pid):
    return run('ps', '-p', str(pid), '-o', 'lstart=')


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True  # exists, but owned by someone else
    except (OSError, TypeError):
        return False


def transcript(sid, st):
    if st.get('host') == 'codex':
        root = glob.escape(st['config_dir'])
        matches = glob.glob(f"{root}/sessions/*/*/*/rollout-*-{glob.escape(sid.removeprefix('codex-'))}.jsonl")
        return next(iter(matches), None)
    roots = [st['config_dir']] if st.get('config_dir') else dict.fromkeys((CONFIG_DIR, DEFAULT_CONFIG_DIR))
    for root in roots:
        t = glob.glob(f'{glob.escape(root)}/projects/*/{glob.escape(sid)}.jsonl')
        if t:
            return t[0]
    return None


def session_live(sid, st):
    if st.get('host') == 'codex':
        thread = sid.removeprefix('codex-')
        path = os.path.join(st['config_dir'], 'thread-writer-locks', thread + '.lock')
        try:
            with open(path) as f:
                try:
                    fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    return True
                return False
        except OSError:
            pass  # Older Codex versions only have a rollout.
    if st.get('pid'):
        if not alive(st['pid']):
            return False
        if st.get('pid_start'):
            return pid_start(st['pid']) == st['pid_start']
    # Older state has no process identity. Fall back to transcript activity.
    t = transcript(sid, st)
    return bool(t) and time.time() - os.path.getmtime(t) < 2 * 3600


def session_label(sid, st):
    lab = st.get('label') or ''
    m = re.fullmatch(r'\*claude:(.*?)/?:(\w+)\*', lab)
    if m:
        return m.group(1) if m.group(2) == 'default' else f'{m.group(1)} ({m.group(2)})'
    if lab:
        return lab
    if st.get('host') == 'codex':
        return st.get('cwd') or sid
    t = transcript(sid, st)
    if not t:
        return sid[:8]
    try:
        with open(t) as f:
            for _, line in zip(range(50), f):
                cwd = json.loads(line).get('cwd')
                if cwd:
                    home = os.path.expanduser('~')
                    if cwd == home:
                        return '~'
                    prefix = home.rstrip('/') + '/'
                    return '~/' + cwd[len(prefix):] if cwd.startswith(prefix) else cwd
    except (OSError, ValueError):
        pass
    return os.path.basename(os.path.dirname(t))


def transcript_cache_dir():
    root = os.environ.get('XDG_CACHE_HOME') or os.path.expanduser('~/.cache')
    return os.path.join(root, 'shepherd', 'transcripts')


def prune_transcript_cache():
    cutoff = time.time() - 30 * 86400
    for path in glob.iglob(os.path.join(glob.escape(transcript_cache_dir()), '*.jsonl.json')):
        try:
            if os.path.getmtime(path) < cutoff:
                os.unlink(path)
        except OSError:
            pass


def transcript_metadata(path):
    fields = {'custom-title': 'customTitle', 'ai-title': 'aiTitle', 'bridge-session': 'bridgeSessionId'}
    markers = tuple(json.dumps(k).encode() for k in fields)
    directory = transcript_cache_dir()
    cache = os.path.join(directory, os.path.basename(path) + '.json')
    meta = {}
    with open(path, 'rb') as f:
        stat = os.fstat(f.fileno())
        identity = [stat.st_dev, stat.st_ino]
        try:
            with open(cache) as saved:
                entry = json.load(saved)
            offset = entry['offset']
            if (entry['file'] == identity and isinstance(offset, int) and 0 <= offset <= stat.st_size
                    and isinstance(entry['meta'], dict)
                    and (offset < stat.st_size or entry['mtime'] == stat.st_mtime_ns)):
                meta = entry['meta']
                if offset == stat.st_size:
                    return meta
                f.seek(offset)
        except (OSError, ValueError, KeyError, TypeError):
            pass

        partial = 0
        for line in f:
            # Revisit an unfinished record after the writer appends its newline.
            if not line.endswith(b'\n'):
                partial = len(line)
                break
            if ('cwd' in meta or b'"cwd"' not in line) and not any(k in line for k in markers):
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if not isinstance(d, dict):
                continue
            cwd = d.get('cwd')
            if 'cwd' not in meta and isinstance(cwd, str) and cwd:
                meta['cwd'] = cwd
            kind = d.get('type')
            if isinstance(kind, str) and kind in fields:
                meta[kind] = d.get(fields[kind])
        offset = f.tell() - partial

    try:
        os.makedirs(directory, mode=0o700, exist_ok=True)
        saved = tempfile.NamedTemporaryFile(mode='w', dir=directory, delete=False)
        try:
            with saved:
                json.dump(dict(file=identity, offset=offset, mtime=stat.st_mtime_ns, meta=meta), saved)
            os.replace(saved.name, cache)
        except BaseException:
            os.unlink(saved.name)
            raise
    except OSError:
        pass
    return meta


@functools.lru_cache(maxsize=None)
def codex_titles(home):
    """Read the append-only title index once per Codex home per status call."""
    titles = {}
    try:
        with open(os.path.join(home, 'session_index.jsonl')) as f:
            for line in f:
                try:
                    row = json.loads(line)
                    titles[row['id']] = row['thread_name']
                except (ValueError, KeyError, TypeError):
                    continue
    except OSError:
        pass
    return titles


def session_where(sid, st, live):
    '''what the user needs to find a session: title, Emacs buffer, terminal, directory, web link'''
    if st.get('host') == 'codex':
        thread = sid.removeprefix('codex-')
        cwd = st.get('cwd')
        path = transcript(sid, st)
        if path:
            try:
                with open(path) as f:
                    meta = json.loads(f.readline())
                if meta['type'] == 'session_meta' and isinstance(meta['payload']['cwd'], str):
                    cwd = meta['payload']['cwd']
            except (OSError, ValueError, TypeError, KeyError):
                pass
        resume = shlex.join(['env', 'CODEX_HOME=' + st['config_dir'], 'codex', 'resume', thread])
        return {'id': thread, 'buffer': st.get('label'), 'cwd': cwd,
                'title': codex_titles(st['config_dir']).get(thread),
                'tty': None, 'web': None, 'resume': f'cd {shlex.quote(cwd)} && {resume}' if cwd else resume}
    t = transcript(sid, st)
    cfg = st.get('config_dir')
    if not cfg and t:
        cfg = os.path.dirname(os.path.dirname(os.path.dirname(t)))
    env = 'env -u CLAUDE_CONFIG_DIR '
    if cfg and cfg != DEFAULT_CONFIG_DIR:
        env = f'CLAUDE_CONFIG_DIR={shlex.quote(cfg)} '
    w = {'id': sid, 'buffer': st.get('label'), 'title': None, 'cwd': None, 'tty': None, 'web': None,
         'resume': f'{env}claude --resume {shlex.quote(sid)}'}
    if live and st.get('pid'):
        tty = run('ps', '-o', 'tty=', '-p', str(st['pid']))
        w['tty'] = tty if tty and tty != '?' else None
    if not t:
        return w

    try:
        meta = transcript_metadata(t)
    except OSError:
        return w
    cwd = meta.get('cwd')
    if isinstance(cwd, str) and cwd:
        home = os.path.expanduser('~').rstrip('/') + '/'
        w['resume'] = f'cd {shlex.quote(cwd)} && ' + w['resume']
        w['cwd'] = ('~' if cwd + '/' == home else
                    '~/' + cwd[len(home):] if cwd.startswith(home) else cwd)
    w['title'] = meta.get('custom-title') or meta.get('ai-title')
    bridge = meta.get('bridge-session')
    if isinstance(bridge, str) and bridge.startswith('cse_'):
        w['web'] = 'https://claude.ai/code/session_' + bridge[4:]
    return w


def all_sessions():
    '''(session id, state) for every state file, this session first'''
    out = []
    for name in sorted(os.listdir(STATE_DIR)) if os.path.isdir(STATE_DIR) else []:
        if not name.endswith('.json'):
            continue
        try:
            with open(os.path.join(STATE_DIR, name)) as f:
                out.append((name[:-5], json.load(f)))
        except (OSError, ValueError):
            continue
    return sorted(out, key=lambda x: x[0] != SESSION)


def other_shepherds(key, checkout=None):
    '''live sessions shepherding key elsewhere, or another PR
    working in the same checkout and branch (two PRs from one branch to different bases)'''
    out = []
    for sid, other in all_sessions():
        for k, rec in other.get('prs', {}).items():
            if rec.get('state') not in ('active', 'blocked'):
                continue
            # case-insensitive: claims saved before keys were canonical may differ in case
            same_key = k.lower() == key.lower()
            if same_key and sid == SESSION:
                continue
            same = same_key or (checkout and checkout == (rec.get('dir'), rec.get('branch')))
            if same and (sid == SESSION or session_live(sid, other)):
                out.append(f'{sid} ({session_label(sid, other)}, {k}, {rec["state"]})')
    return out


def check_claim(key, rec):
    others = other_shepherds(key, (rec.get('dir'), rec.get('branch')))
    if others:
        die(f'{key} is now being shepherded in a live session: {others}')


def find_key(st, key):
    m = re.search(r'github\.com/([^/]+/[^/]+)/pull/(\d+)', key)
    if m:
        key = f'{m.group(1)}#{m.group(2)}'
    m = [k for k in st['prs'] if k.lower() == key.lower()]
    if len(m) == 1:
        return m[0]
    m = [k for k in st['prs'] if k.endswith(f'#{key.lstrip("#")}')]
    if len(m) == 1:
        return m[0]
    die(f'{key} matches {len(m)} tracked PRs: {m}' if m else f'{key} is not being shepherded in this session')


# ---- PR facts ----

def parse_spec(spec):
    m = re.search(r'github\.com/([^/]+/[^/]+)/pull/(\d+)', spec) or re.fullmatch(r'([^/#\s]+/[^/#\s]+)#(\d+)', spec)
    if m:
        return m.group(1), int(m.group(2))
    if not re.fullmatch(r'#?\d+', spec):
        die(f'cannot parse PR spec {spec!r}; use NNNN, owner/repo#NNNN or a PR URL')
    n = int(spec.lstrip('#'))
    query = '''query($endCursor: String) {
      viewer { pullRequests(states: OPEN, first: 100, after: $endCursor) {
        nodes { number repository { nameWithOwner } }
        pageInfo { hasNextPage endCursor }
      } }
    }'''
    args = ['gh', 'api', 'graphql', '-f', 'query=' + query]
    cursor = []
    matches = set()
    while True:
        # gh can exit nonzero with a usable page when some PRs are forbidden.
        result = subprocess.run(args + cursor, capture_output=True, text=True)
        try:
            page = json.loads(result.stdout)['data']['viewer']['pullRequests']
            for pr in page['nodes']:
                if pr and pr['number'] == n and pr['repository']:
                    matches.add(pr['repository']['nameWithOwner'])
            info = page['pageInfo']
            if not info['hasNextPage']:
                break
            cursor = ['-f', 'endCursor=' + info['endCursor']]
        except (ValueError, KeyError, TypeError):
            die(f'could not look up your open PRs; use owner/repo#{n} to be explicit')
    repos = sorted(matches)
    if len(repos) == 1:
        return repos[0], n
    if repos:
        die(f'#{n} is an open PR of yours in several repos {repos}; use owner/repo#{n}')
    die(f'#{n} is not an open PR authored by you; use owner/repo#{n} to be explicit')


PR_FIELDS = ('number,title,url,state,isDraft,labels,headRefName,headRefOid,headRepository,'
             'headRepositoryOwner,baseRefName,author,statusCheckRollup,comments,mergeable')


def pr_view(repo, n):
    d = gh_json('pr', 'view', str(n), '-R', repo, '--json', PR_FIELDS)
    if not d:
        die(f'gh pr view {n} -R {repo} failed')
    # gh pr view lacks the base OID and retarget history on older gh versions.
    owner, name = repo.split('/')
    query = """query($owner:String!, $name:String!, $n:Int!) {
      repository(owner:$owner, name:$name) { pullRequest(number:$n) {
        baseRefName baseRefOid headRefOid
        timelineItems(last:1, itemTypes:[BASE_REF_CHANGED_EVENT]) {
          nodes { ... on BaseRefChangedEvent { createdAt } }
        }
      } }
    }"""
    result = subprocess.run(['gh', 'api', 'graphql', '-f', 'query=' + query, '-f', 'owner=' + owner,
                             '-f', 'name=' + name, '-F', f'n={n}'], capture_output=True, text=True)
    try:
        base = json.loads(result.stdout)['data']['repository']['pullRequest']
        if any(base[k] != d[k] for k in ('headRefOid', 'baseRefName')):
            die('PR changed during lookup; retry')
        events = base['timelineItems']['nodes']
        d['retargeted'] = events[-1]['createdAt'] if len(events) else None
        d['baseRefOid'] = base['baseRefOid']
    except (ValueError, KeyError, TypeError):
        die(f'could not read base and retarget history for {repo}#{n}')
    return d


def apreview(pr):
    '''newest AP-Review comment that states a verdict, with the head it reviewed'''
    for c in reversed(pr.get('comments') or []):
        body = c.get('body') or ''
        if (c.get('author') or {}).get('login') != BOT or AI_MARKER not in body:
            continue
        if body.lstrip().startswith('> **Deprecated'):
            continue
        verdict = None
        for line in body.split('\n')[:5]:
            m = VERDICT_LINE.match(line)
            if m:
                w = re.sub(r'[\s_]+', ' ', m.group(1).upper())
                verdict = 'ACCEPT' if w in ('ACCEPT', 'APPROVE') else w
                break
        if not verdict:
            continue
        m = REVIEWED_AT.search(body)
        return {'verdict': verdict, 'reviewed_head': m.group(1) if m else None,
                'at': c.get('createdAt'), 'url': c.get('url'), 'body': body}
    return None


def ci(pr):
    ok, pending, failed = [], [], []
    for c in pr.get('statusCheckRollup') or []:
        name = c.get('name') or c.get('context') or '?'
        if c.get('__typename') == 'StatusContext' or 'state' in c and c.get('state'):
            s = (c.get('state') or '').upper()
            if s == 'SUCCESS':
                ok.append(name)
            elif s in ('PENDING', 'EXPECTED'):
                pending.append(name)
            else:
                failed.append({'name': name, 'conclusion': s, 'url': c.get('targetUrl')})
            continue
        if (c.get('status') or '').upper() != 'COMPLETED':
            pending.append(name)
        elif (c.get('conclusion') or '').upper() in ('SUCCESS', 'SKIPPED', 'NEUTRAL'):
            ok.append(name)
        else:
            failed.append({'name': name, 'conclusion': c.get('conclusion'), 'url': c.get('detailsUrl')})
    if failed:
        overall = 'fail'
    elif pending:
        overall = 'pending'
    else:
        overall = 'pass' if ok else 'none'
    return {'overall': overall, 'ok': len(ok), 'pending': pending, 'failed': failed}


def allow_entries():
    out = []
    try:
        for line in open(ALLOW_FILE):
            try:
                entry = json.loads(line)
                if isinstance(entry, dict):
                    out.append(entry)
            except ValueError:
                pass
    except FileNotFoundError:
        pass
    return out


def url_repo(url):
    if not url:
        return None
    if '://' in url:
        try:
            remote = urlsplit(url)
            if remote.scheme not in ('https', 'http', 'ssh', 'git') or remote.hostname != 'github.com':
                return None
            if remote.query or remote.fragment:
                return None
            path = remote.path[1:]
        except ValueError:
            return None
    else:
        scp = re.fullmatch(r'(?:[\w.-]+@)?github\.com:(.+)', url, re.I)
        if not scp:
            return None
        path = scp.group(1)
    m = re.fullmatch(r'([\w.-]+/[\w.-]+?)(?:\.git)?/?', path)
    return m.group(1).lower() if m else None


def redact(urls):
    '''hide any user:password or query string in URLs before they go into a message'''
    return [re.sub(r'\?.*', '?***', re.sub(r'//[^/@\s]+@', '//***@', u)) for u in urls or []]


def head_repo_of(pr):
    '''owner/name of the PR's head repo, or None if it has been deleted'''
    owner, repo = pr.get('headRepositoryOwner'), pr.get('headRepository')
    return f"{owner['login']}/{repo['name']}" if owner and repo else None


def locate(pr):
    '''the allow-listed checkout for this PR's head branch, or why there isn't one'''
    branch = pr['headRefName']
    head_repo = (head_repo_of(pr) or '').lower()
    if not head_repo:
        return None, 'the head repository of this PR has been deleted'
    cands = [e for e in allow_entries() if e.get('branch') == branch and e.get('pushurls')]
    # every push URL must be the head repo, or a push would also go somewhere else
    good = [e for e in cands if all(url_repo(u) == head_repo for u in e['pushurls'])]
    if not good:
        why = (f'no git-allow-push entry for branch {branch}' if not cands else
               f'git-allow-push entries for {branch} push to {[redact(e["pushurls"]) for e in cands]}, '
               f'not only {head_repo}')
        return None, why
    if len(good) > 1:
        return None, f'several allow-listed checkouts for {branch}: {[e["dir"] for e in good]}'
    return good[0], None


def local_state(e, pr):
    d, b, head = e['dir'], pr['headRefName'], pr['headRefOid']
    local = git(d, 'rev-parse', '-q', '--verify', f'refs/heads/{b}')
    cur = git(d, 'symbolic-ref', '--short', '-q', 'HEAD')
    # untracked files are ignored (build trees); a failed status counts as dirty
    st = git(d, 'status', '--porcelain', '-uno')
    dirty = st is None or bool(st)
    if local is None:
        rel = 'no-branch'
    elif local == head:
        rel = 'in-sync'
    elif git(d, 'cat-file', '-e', head + '^{commit}') is None:
        rel = 'unknown (PR head not fetched)'
    elif git(d, 'merge-base', '--is-ancestor', head, local) is not None:
        rel = f'ahead {git(d, "rev-list", "--count", f"{head}..{local}")}'
    elif git(d, 'merge-base', '--is-ancestor', local, head) is not None:
        rel = f'behind {git(d, "rev-list", "--count", f"{local}..{head}")}'
    else:
        rel = 'diverged'
    return {'dir': d, 'remote': e['remote'], 'branch': b, 'checked_out': cur == b,
            'local_head': local, 'relation': rel, 'dirty': dirty}


def resolve(spec):
    repo, n = parse_spec(spec)
    pr = pr_view(repo, n)
    # GitHub's spelling, so the same PR always gets the same key
    m = re.search(r'github\.com/([^/]+/[^/]+)/pull/', pr.get('url') or '')
    if m:
        repo = m.group(1)
    errors = []
    if pr['state'] != 'OPEN':
        errors.append(f'PR is {pr["state"]}')
    if not pr['isDraft']:
        errors.append('PR is not a draft (shepherd only works on draft PRs)')
    labels = [l['name'] for l in pr.get('labels') or []]
    if LABEL not in labels:
        errors.append(f'PR does not have the {LABEL} label')
    e, why = locate(pr)
    loc = None
    if why and not head_repo_of(pr):
        errors.append(why)
    elif why:
        errors.append(why + '. In the checkout, on the PR branch, run: git-allow-push --remote <remote> '
                      f'--branch {pr["headRefName"]}')
    else:
        loc = local_state(e, pr)
        if not loc['checked_out']:
            errors.append(f'{loc["dir"]} does not have {loc["branch"]} checked out')
    return {'key': f'{repo}#{n}', 'repo': repo, 'number': n, 'title': pr['title'], 'url': pr['url'],
            'draft': pr['isDraft'], 'labels': labels, 'head': pr['headRefOid'], 'base': pr['baseRefName'],
            'head_repo': head_repo_of(pr),
            'mergeable': pr.get('mergeable'), 'local': loc, 'errors': errors}, pr


# ---- goals ----

def goals(rec, info, pr):
    head = info['head']
    # local reviews are of the local head, which may be ahead of the PR (not pushed yet)
    lh = (info.get('local') or {}).get('local_head') or head
    loc = info.get('local')
    merge_base = git(loc['dir'], 'merge-base', pr['baseRefOid'], lh) if loc and pr.get('baseRefOid') else None
    def local(kind):
        r = (rec.get('reviews') or {}).get(kind)
        if not r:
            return 'todo'
        if r.get('base') != info['base']:
            return 'stale (base branch changed or unknown)'
        if not merge_base or r.get('merge_base') != merge_base:
            return 'stale (merge-base changed or unknown)'
        if len(r['head']) < 7 or not lh.startswith(r['head']):
            return f'stale ({r["result"]} at {r["head"][:10]})'
        return r['result']
    ap = apreview(pr)
    if not ap:
        apg = 'waiting (no review yet)'
    elif pr.get('retargeted') and (ap['at'] or '') <= pr['retargeted']:
        apg = 'waiting (PR retargeted since review)'
    elif not ap['reviewed_head'] or not head.startswith(ap['reviewed_head']):
        apg = f'waiting ({ap["verdict"]} at {(ap["reviewed_head"] or "?")[:10]})'
    else:
        apg = 'pass' if ap['verdict'] == 'ACCEPT' else f'fail ({ap["verdict"]})'
    c = ci(pr)
    g = {'claude': local('claude'), 'codex': local('codex'), 'apreview': apg, 'ci': c['overall']}
    g['merge'] = {'MERGEABLE': 'ok', 'CONFLICTING': 'CONFLICT'}.get(pr.get('mergeable'), 'unknown')
    # done only when what was reviewed locally is what is on the PR, and it merges
    g['all_pass'] = (all(g[k] == 'pass' for k in ('claude', 'codex', 'apreview', 'ci'))
                     and lh == head and g['merge'] == 'ok')
    return g, ap, c


def ours(rec, info):
    '''a divergence caused by our own unpushed rebase/autosquash is not the user's work'''
    loc, exp = info.get('local'), rec.get('rewritten')
    # if the PR head moved since our rewrite, someone else pushed: not ours to overwrite
    # (a rewrite recorded before rewritten_from existed has no baseline, so it counts as moved)
    moved = rec.get('rewritten_from') != info['head']
    if loc and loc['relation'] == 'in-sync':
        rec.pop('rewritten', None)
        rec.pop('rewritten_from', None)
    elif loc and exp and not moved and loc['relation'] == 'diverged' and loc['local_head'] and (
            loc['local_head'] == exp or git(loc['dir'], 'merge-base', '--is-ancestor', exp, loc['local_head']) is not None):
        loc['relation'] = 'rewritten (ours, unpushed)'


# ---- commands ----

def matching_remotes(directory, repo, push=False):
    matches = []
    opts = ('--push', '--all') if push else ()
    for name in (git(directory, 'remote') or '').splitlines():
        urls = (git(directory, 'remote', 'get-url', *opts, name) or '').splitlines()
        if urls and all(url_repo(u) == repo.lower() for u in urls):
            matches.append(name)
    return matches


def cmd_remotes(a):
    print(json.dumps(matching_remotes(a.dir, a.repo, a.push)))


def cmd_resolve(a):
    info, _ = resolve(a.spec)
    print(json.dumps(info, indent=1))


def cmd_add(a):
    need_session()
    info, _ = resolve(a.spec)
    _lock = lock()  # so two sessions can't both claim the PR
    loc = info['local'] or {}
    others = other_shepherds(info['key'], (loc.get('dir'), loc.get('branch')) if loc else None)
    if others:
        info['errors'].append(f'already being shepherded in a live session: {others}')
    if info['errors']:
        print(json.dumps({'refused': info['errors'], 'key': info['key']}, indent=1))
        sys.exit(2)
    st = load()
    rec = st['prs'].get(info['key'], {})
    rec.update({'repo': info['repo'], 'number': info['number'], 'title': info['title'], 'url': info['url'],
                'dir': info['local']['dir'], 'remote': info['local']['remote'],
                'branch': info['local']['branch'], 'state': 'active', 'question': None})
    rec.setdefault('started', now())
    rec.setdefault('reviews', {})
    rec.setdefault('rounds', 0)
    rec.setdefault('coder', 'claude')
    log_event(rec, f'started at {info["head"][:10]}')
    st['prs'][info['key']] = rec
    save(st)
    print(json.dumps({'added': info['key'], 'dir': rec['dir'], 'remote': rec['remote'],
                      'branch': rec['branch'], 'head': info['head']}, indent=1))


def cmd_snapshot(a):
    st = load()
    key = find_key(st, a.key)
    rec = st['prs'][key]
    original = rec.copy()
    info, pr = resolve(key)
    rewrite = (rec.get('rewritten'), rec.get('rewritten_from'))
    ours(rec, info)
    if info['local'] and rec.get('reviews'):
        directory = info['local']['dir']
        oid = pr['baseRefOid']
        if git(directory, 'cat-file', '-e', oid + '^{commit}') is None:
            for remote in matching_remotes(directory, info['repo']):
                if git(directory, 'fetch', '--no-tags', '--no-write-fetch-head', '--refmap=', remote, oid) is not None:
                    break
            else:
                die(f'could not fetch base commit {oid} from {info["repo"]}; retry snapshot')
    g, ap, c = goals(rec, info, pr)
    # the lookup takes a while: save only what it found, on top of the state as it is now,
    # so a stop or set made meanwhile isn't undone
    _lock = lock()
    st = load()
    cur = st['prs'].get(key)
    if cur is None:
        die(f'{key} was removed during snapshot')
    if cur['state'] in ('active', 'blocked'):
        check_claim(key, info.get('local') or cur)
    checked = datetime.datetime.now().astimezone()
    if HOST == 'codex':
        loc = info.get('local') or {}
        unchanged = cur == original
        cur.pop('push_head', None)
        if (cur['state'] == 'active' and not info['errors'] and loc.get('checked_out') and not loc['dirty']
                and (loc['relation'].startswith('ahead ') or loc['relation'] == 'rewritten (ours, unpushed)')
                and g['claude'] == g['codex'] == 'pass' and unchanged):
            cur['push_head'] = loc['local_head']
    cur.update(last_check=checked.strftime('%Y-%m-%d %H:%M'), last_check_iso=checked.isoformat(timespec='seconds'),
               last_goals=g, last_head=info['head'])
    if 'rewritten' not in rec and rewrite == (cur.get('rewritten'), cur.get('rewritten_from')):
        cur.pop('rewritten', None)
        cur.pop('rewritten_from', None)
    save(st)
    print(json.dumps({'key': key, 'record': cur, 'pr': info, 'goals': g, 'apreview': ap, 'ci': c}, indent=1))


def pr_data(key, rec, cached, notes, tag=''):
    '''one tracked PR's status, live unless cached'''
    g, head = rec.get('last_goals') or {}, rec.get('last_head') or ''
    if not cached and rec['state'] in ('active', 'blocked', 'candidate'):
        try:
            info, pr = resolve(key)
            ours(rec, info)
            g, _, _ = goals(rec, info, pr)
            head = info['head']
            if rec['state'] == 'candidate':
                rec['branch'] = pr['headRefName']
            if info['errors']:
                pre = 'cannot start yet' if rec['state'] == 'candidate' else ''
                notes.append(f'{tag}{key}: {pre + ": " if pre else ""}' + '; '.join(info['errors']))
            if info['local'] and info['local']['relation'] != 'in-sync':
                notes.append(f'{tag}{key}: local branch {info["local"]["relation"]}'
                             + (' (dirty)' if info['local']['dirty'] else ''))
        except Die as e:
            notes.append(f'{tag}{key}: live lookup failed ({e}), showing last check')
    return {'key': key, 'url': rec['url'], 'title': rec.get('title', ''), 'state': rec['state'],
            'head': head[:10], 'base': (rec.get('reviews', {}).get('claude') or {}).get('base'),
            'updated': rec.get('updated', 0),
            'goals': {k: g.get(k, '?') for k in ('claude', 'codex', 'apreview', 'ci', 'merge')},
            'rounds': rec.get('rounds', 0), 'coder': rec.get('coder', 'claude'),
            'last_check': rec.get('last_check'), 'question': rec.get('question'),
            'last': rec['log'][-1] if rec.get('log') else None}


def pr_row(key, rec, cached, notes, tag=''):
    d = pr_data(key, rec, cached, notes, tag)
    if d['question']:
        notes.append(f'{tag}{key} QUESTION: {d["question"]}')
    elif d['last']:
        notes.append(f'{tag}{key} last: {d["last"]}')
    g = d['goals']
    return (f'[{key}]({d["url"]}) | {d["state"]} | {d["head"]} | {g["claude"]} | {g["codex"]} | '
            f'{g["apreview"]} | {g["ci"]} | {g["merge"]} | {d["rounds"]} {d["coder"]} | '
            f'{d["last_check"] or "-"} |')


COLS = 'PR | state | head | claude | codex | AP-Review | CI | merge | rounds | last check |'


def cmd_status(a):
    if a.json and not a.all:
        die('--json needs --all')
    if a.all:
        return status_all(a)
    st = load()
    if not st['prs']:
        command = '$shepherd' if HOST == 'codex' else '/shepherd'
        print(f'No PRs are being shepherded in this session ({SESSION}). '
              f'Use `{command} status all` for every session.')
        return
    print(f'Loop cron job: {st.get("cron") or "none"}\n')
    print('| ' + COLS)
    print('|---' * COLS.count('|') + '|')
    notes = []
    for key, rec in st['prs'].items():
        print('| ' + pr_row(key, rec, a.cached, notes))
    if notes:
        print()
        for n in notes:
            print('- ' + n)


def status_all(a):
    if a.json:
        prune_transcript_cache()
    rows, notes, hidden, data = [], [], 0, []
    for sid, st in all_sessions():
        prs = st.get('prs') or {}
        if not prs:
            continue
        live = session_live(sid, st)
        current = [k for k, r in prs.items() if r['state'] in ('active', 'blocked')]
        if not live and not a.stale:
            hidden += len(current)
            continue
        if not current and not a.done:
            continue
        where = session_where(sid, st, live) if a.json else None
        flags = ', '.join(f for f in (st.get('host', 'claude'), 'this session' if sid == SESSION else '',
                                     'loop' if st.get('cron') else 'no loop',
                                     '' if live else 'DEAD') if f)
        for key, rec in prs.items():
            if rec['state'] in ('active', 'blocked') or a.done:
                lab = rec.get('branch') or session_label(sid, st)
                if rec['state'] == 'active' and not st.get('cron') and live:
                    command = '$shepherd' if st.get('host') == 'codex' else '/shepherd'
                    notes.append(f'[{lab}] {key}: WARNING active but its session has no loop job, so '
                                 f'nothing will re-check it; run {command} resume in that session')
                if a.json:
                    d = pr_data(key, rec, a.cached or not live, notes, f'[{lab}] ')
                    d['last_check'] = rec.get('last_check_iso')
                    data.append(dict(d, session=lab, host=st.get('host', 'claude'), live=live, loop=bool(st.get('cron')), where=where))
                    continue
                rows.append(f'| {lab} [{flags}] | ' + pr_row(key, rec, a.cached or not live, notes, f'[{lab}] '))
    if a.json:
        print(json.dumps({'prs': data, 'notes': notes, 'hidden': hidden}, indent=1))
        return
    # every open draft AIReview PR of mine that no live session is driving
    shown = {r.split('](', 1)[0].split('[')[-1] for r in rows}
    cands = []
    if not a.cached:
        cands = gh_json('search', 'prs', '--author', '@me', '--state', 'open', '--draft', '--label', LABEL,
                        '--json', 'number,repository,url', '--limit', '100')
        if cands is None:
            notes.append('GitHub search for unshepherded draft PRs failed; candidates not shown')
            cands = []
    for c in sorted(cands, key=lambda c: (c['repository']['nameWithOwner'], c['number'])):
        key = f"{c['repository']['nameWithOwner']}#{c['number']}"
        if key in shown:
            continue
        rec = {'state': 'candidate', 'url': c['url']}
        row = pr_row(key, rec, a.cached, notes, '')
        branch = rec.get('branch') or '?'
        notes[:] = [n if not n.startswith(key) else f'[{branch}] {n}' for n in notes]
        rows.append(f'| {branch} [not shepherded] | ' + row)
    if not rows:
        print('No PRs are being shepherded' + ('.' if a.cached else
              ', and no open draft PRs of yours have the AIReview label.'))
    else:
        print('| branch | ' + COLS)
        print('|---' * (COLS.count('|') + 1) + '|')
        print('\n'.join(rows))
    if notes:
        print()
        for n in notes:
            print('- ' + n)
    if hidden:
        print(f'\n({hidden} active/blocked PR(s) in sessions that are no longer running; --stale to show)')


def cmd_record(a):
    _lock = lock()
    st = load()
    key = find_key(st, a.key)
    rec = st['prs'][key]
    if not re.fullmatch(r'[0-9a-f]{7,40}', a.head):
        die(f'--head must be a commit sha (7-40 hex digits), not {a.head!r}')
    if not re.fullmatch(r'[0-9a-f]{40}', a.merge_base):
        die('--merge-base must be the full reviewed merge-base SHA')
    rec.setdefault('reviews', {})[a.kind] = {
        'head': a.head, 'base': a.base, 'merge_base': a.merge_base, 'result': a.result, 'at': now(), 'note': a.note}
    log_event(rec, f'{a.kind} review {a.result} at {a.head[:10]}' + (f': {a.note}' if a.note else ''))
    save(st)
    print(json.dumps({'key': key, 'reviews': rec['reviews']}, indent=1))


def cmd_set(a):
    _lock = lock()
    st = load()
    key = find_key(st, a.key)
    rec = st['prs'][key]
    if a.state in ('active', 'blocked'):
        check_claim(key, rec)
    rec['state'] = a.state
    rec['question'] = a.question if a.state == 'blocked' else None
    log_event(rec, f'-> {a.state}' + (f': {a.note or a.question}' if (a.note or a.question) else ''))
    save(st)
    print(json.dumps({'key': key, 'state': a.state,
                      'active_left': [k for k, r in st['prs'].items() if r['state'] == 'active'],
                      'blocked_left': [k for k, r in st['prs'].items() if r['state'] == 'blocked']}, indent=1))


def cmd_sweep(a):
    # look up unlocked, as snapshot does, so other sessions don't wait on GitHub
    sweepable = ('active', 'blocked', 'done', 'stopped')
    found = {}
    for key, rec in load()['prs'].items():
        if rec['state'] in sweepable:
            pr = gh_json('pr', 'view', str(rec['number']), '-R', rec['repo'], '--json', 'state')
            found[key] = ((pr or {}).get('state'), rec['state'], len(rec.get('log', [])))
    _lock = lock()
    st = load()
    changed = []
    for key, rec in st['prs'].items():
        gh_state, *seen = found.get(key, (None,))
        new = {'MERGED': 'merged', 'CLOSED': 'stopped'}.get(gh_state)
        # skip a record changed since the lookup, e.g. re-added after a reopen
        if new and new != rec['state'] and seen == [rec['state'], len(rec.get('log', []))]:
            note = 'merged on GitHub' if new == 'merged' else 'closed on GitHub without merging'
            rec.update(state=new, question=None)
            log_event(rec, f'-> {new}: {note}')
            changed.append({'key': key, 'state': new})
    if changed:
        save(st)
    print(json.dumps({'changed': changed, 'unchecked': [k for k, f in found.items() if not f[0]],
                      'active': [k for k, r in st['prs'].items() if r['state'] == 'active'],
                      'blocked': [k for k, r in st['prs'].items() if r['state'] == 'blocked']}, indent=1))


def cmd_bump(a):
    _lock = lock()
    st = load()
    key = find_key(st, a.key)
    rec = st['prs'][key]
    rec['rounds'] = rec.get('rounds', 0) + 1
    rec.setdefault('coder', 'claude')
    switched = rec['rounds'] >= SWITCH_ROUNDS and rec['coder'] == 'claude' and not rec.get('coder_fixed')
    if switched:
        rec['coder'] = 'codex'
        rec['switched_at'] = rec['rounds']
        log_event(rec, f'{rec["rounds"]} rounds: coder switched to codex')
    save(st)
    limit = max(LIMIT_ROUNDS, rec.get('switched_at', 0) + SWITCH_ROUNDS)
    print(json.dumps({'key': key, 'rounds': rec['rounds'], 'coder': rec['coder'], 'switched': switched,
                      'ask': rec['rounds'] >= limit}))


def cmd_coder(a):
    '''show or set who writes the fixes; setting it by hand stops the automatic switch'''
    _lock = lock()
    st = load()
    key = find_key(st, a.key)
    rec = st['prs'][key]
    if a.who:
        if a.who == 'codex' and rec.get('coder', 'claude') != 'codex':
            rec['switched_at'] = rec.get('rounds', 0)
        rec['coder'] = a.who
        rec['coder_fixed'] = True
        log_event(rec, f'coder set to {a.who}')
        save(st)
    print(json.dumps({'key': key, 'coder': rec.get('coder', 'claude'), 'rounds': rec.get('rounds', 0)}))


def cmd_rewritten(a):
    _lock = lock()
    st = load()
    key = find_key(st, a.key)
    if not re.fullmatch(r'[0-9a-f]{7,40}', a.sha):
        die('SHA must be a commit sha (7-40 hex digits)')
    if not re.fullmatch(r'[0-9a-f]{40}', a.from_head):
        die('--from-head must be the full pre-rebase PR head SHA')
    st['prs'][key]['rewritten'] = a.sha
    st['prs'][key]['rewritten_from'] = a.from_head
    log_event(st['prs'][key], f'rewrote local branch to {a.sha[:10]} (unpushed)')
    save(st)
    print(json.dumps({'key': key, 'rewritten': a.sha}))


def cmd_loop(a):
    """Manage one user timer for the owning Codex thread."""
    need_session()
    if HOST != 'codex':
        die('loop requires a Codex session')
    unit = 'shepherd-' + SESSION
    timer = unit + '.timer'
    with lock():
        reconcile_loop(a.action, unit, timer)


def reconcile_loop(action, unit, timer):
    st = load()
    watching = any(r['state'] in ('active', 'blocked') for r in st['prs'].values())
    try:
        if action == 'fire' and watching and session_live(SESSION, st):
            if st.get('session') != SESSION or st.get('host') != 'codex':
                die('timer state does not belong to this Codex thread')
            if not st.get('cron'):
                st['cron'] = {'id': timer, 'created': now(), 'epoch': int(time.time())}
                save(st)
            subprocess.run(['codex', 'queue', '--thread', CODEX_ID, '--message', '$shepherd tick'], check=True)
            return
        status = subprocess.run(['systemctl', '--user', 'is-active', timer], stdout=subprocess.PIPE)
        if status.returncode not in (0, 3, 4):  # inactive or unknown are normal before creation
            status.check_returncode()
        active = status.returncode == 0
        if action == 'ensure' and watching:
            if not active:
                subprocess.run(['systemd-run', '--user', '--collect', '--unit', unit,
                                '--on-calendar=*-*-* *:07,37:00', '--setenv=CODEX_HOME=' + CODEX_HOME,
                                '--setenv=SHEPHERD_HOST=codex', '--setenv=CODEX_THREAD_ID=' + CODEX_ID,
                                '--setenv=PATH=' + os.environ['PATH'], sys.executable,
                                os.path.realpath(__file__), 'loop', 'fire'], check=True)
            if not st.get('cron') or st['cron']['id'] != timer:
                st['cron'] = {'id': timer, 'created': now(), 'epoch': int(time.time())}
                save(st)
        else:
            if active:
                subprocess.run(['systemctl', '--user', 'stop', timer], check=True)
            if st.get('cron'):
                st['cron'] = None
                save(st)
    except (OSError, subprocess.CalledProcessError) as e:
        die(f'Codex loop failed: {e}')
    print(json.dumps({'cron': st.get('cron')}))


def cmd_cron(a):
    _lock = lock()
    st = load()
    if a.id is not None:
        st['cron'] = None if a.id in ('', 'none') else {'id': a.id, 'created': now(), 'epoch': int(time.time())}
        save(st)
    print(json.dumps({'cron': st.get('cron'),
                      'active': [k for k, r in st['prs'].items() if r['state'] == 'active'],
                      'blocked': [k for k, r in st['prs'].items() if r['state'] == 'blocked']}))


def cmd_list(a):
    print(json.dumps(load(), indent=1))


def cmd_remove(a):
    _lock = lock()
    st = load()
    key = find_key(st, a.key)
    del st['prs'][key]
    save(st)
    print(json.dumps({'removed': key}))


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('remotes')
    p.add_argument('dir')
    p.add_argument('repo')
    p.add_argument('--push', action='store_true')
    for name in ('resolve', 'add'):
        sub.add_parser(name).add_argument('spec')
    sub.add_parser('snapshot').add_argument('key')
    p = sub.add_parser('status')
    p.add_argument('--cached', action='store_true', help='no live GitHub lookups')
    p.add_argument('--all', action='store_true', help='every live session, not just this one')
    p.add_argument('--stale', action='store_true', help='with --all: include sessions no longer running')
    p.add_argument('--done', action='store_true', help='with --all: include done, merged and stopped PRs')
    p.add_argument('--json', action='store_true', help='with --all: JSON, without the unshepherded candidates')
    p = sub.add_parser('record')
    p.add_argument('key')
    p.add_argument('kind', choices=('claude', 'codex'))
    p.add_argument('result', choices=('pass', 'fail'))
    p.add_argument('--head', required=True)
    p.add_argument('--base', required=True)
    p.add_argument('--merge-base', required=True)
    p.add_argument('--note')
    p = sub.add_parser('set')
    p.add_argument('key')
    p.add_argument('state', choices=STATES)
    p.add_argument('--question')
    p.add_argument('--note')
    sub.add_parser('bump').add_argument('key')
    sub.add_parser('sweep')
    p = sub.add_parser('coder')
    p.add_argument('key')
    p.add_argument('who', nargs='?', choices=CODERS)
    p = sub.add_parser('rewritten')
    p.add_argument('key')
    p.add_argument('sha')
    p.add_argument('--from-head', required=True)
    sub.add_parser('loop').add_argument('action', choices=('ensure', 'fire'))
    sub.add_parser('cron').add_argument('id', nargs='?')
    sub.add_parser('list')
    sub.add_parser('remove').add_argument('key')
    a = ap.parse_args()
    try:
        globals()['cmd_' + a.cmd](a)
    except Die as e:
        print(json.dumps({'error': str(e)}))
        sys.exit(1)


if __name__ == '__main__':
    main()

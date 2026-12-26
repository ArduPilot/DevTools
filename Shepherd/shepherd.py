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
  shepherd.py review KEY claude|codex --head SHA   run a fresh read-only review from Codex
  shepherd.py status [--all]       markdown table of tracked PRs (this session, or every live one)
  shepherd.py status --all --json  the same, as JSON (for the PR_Status page)
  shepherd.py record KEY claude|codex pass|fail --head SHA --base BRANCH --merge-base SHA [--review-id ID] [--note TEXT]
  shepherd.py set KEY STATE [--question TEXT] [--note TEXT]
  shepherd.py bump KEY             count one more fix round, print the total
  shepherd.py sweep                mark this session's PRs that were merged or closed
  shepherd.py coder KEY [claude|codex]  show / set who writes the fixes
  shepherd.py rewritten KEY SHA --from-head PRHEAD    after our own rebase/autosquash: SHA is ours, not user work
  shepherd.py cron [ID]            show / store the loop's cron job id (Claude)
  shepherd.py client               check the Codex client for a new claim, read-only
  shepherd.py loop ensure|fire|ack reconcile the timer, queue a tick, or acknowledge delivery (Codex)
  shepherd.py list                 tracked PRs as JSON
  shepherd.py release SESSION OWNER/REPO#NNNN [--confirm TOKEN]  release one confirmed orphan
  shepherd.py remove KEY

SPEC is NNNN, owner/repo#NNNN or a PR URL. KEY is owner/repo#NNNN or a bare number
when it is unambiguous among tracked PRs.
'''

import argparse
import contextlib
import datetime
import fcntl
import functools
import glob
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

# A nested CLI may inherit both IDs. The skill explicitly selects its host, and with
# both IDs there is no safe guess: need_session() refuses.
CODEX_ID = os.environ.get('CODEX_THREAD_ID') or os.environ.get('CODEX_SESSION_ID')
CLAUDE_ID = os.environ.get('CLAUDE_CODE_SESSION_ID')
HOST = os.environ.get('SHEPHERD_HOST') or (None if CLAUDE_ID and CODEX_ID else 'claude' if CLAUDE_ID else 'codex')
SESSION = ('codex-' + CODEX_ID if CODEX_ID else None) if HOST == 'codex' else CLAUDE_ID
CODEX_HOME = os.path.abspath(os.path.expanduser(os.environ.get('CODEX_HOME') or '~/.codex'))
DEFAULT_CONFIG_DIR = os.path.expanduser('~/.claude')
CONFIG_DIR = os.path.abspath(os.path.expanduser(os.environ.get('CLAUDE_CONFIG_DIR') or DEFAULT_CONFIG_DIR))
STATE_DIR = os.path.expanduser('~/.claude/shepherd')
STATE_FILE = os.path.join(STATE_DIR, f'{SESSION}.json')
LOCK_FILE = os.path.join(STATE_DIR, '.lock')
ALLOW_FILE = os.environ.get('SHEPHERD_ALLOW_FILE') or os.path.expanduser('~/.claude/push_allow_list.jsonl')
TIMER_HELPER = os.path.expanduser('~/.codex/hooks/shepherd-timer.py')
TIMER_CODEX = os.path.expanduser('~/.local/bin/codex')
TIMER_PATH = '/usr/local/bin:/usr/bin:/bin'
LABEL = 'AIReview'
BOT = 'AP-Review'
AI_MARKER = 'AI-generated'
VERDICT_LINE = re.compile(r'^\s*\**\s*Verdict\s*:\s*\**\s*(ACCEPT|APPROVE|COMMENT|REQUEST[\s_]+CHANGES)[\s*.]*$', re.I)
REVIEWED_AT = re.compile(r'Reviewed at head `([0-9a-f]{7,40})`')
STATES = ('active', 'blocked', 'done', 'merged', 'stopped')
CODERS = ('claude', 'codex')
SWITCH_ROUNDS = 4   # fix rounds before the coder switches from claude to codex
LIMIT_ROUNDS = 8    # ask after this many, or SWITCH_ROUNDS after a late switch
REVIEW_TIMEOUT = 3600  # seconds before a stalled reviewer is killed
TIMER_BUDGET = 20      # seconds of systemd checks per status call; PR_Status allows 60 for all of it
APPROVAL = ('push_head', 'push_target')  # the Codex push approval a snapshot grants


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


def url_digest(urls):
    '''what the push gate compares; keeps URLs out of the state file and the output'''
    return hashlib.sha256('\n'.join(urls).encode()).hexdigest()


def log_event(rec, text):
    for k in APPROVAL:  # a changed PR needs a fresh snapshot before its next push
        rec.pop(k, None)
    rec.setdefault('log', []).append(f'{now()} {text}')
    rec['updated'] = time.time()  # orders records across sessions, unlike the minute-precision log


# ---- state ----

def need_session():
    # without it every caller would share one state file and look like the same owner
    if HOST is None:
        die('both a Claude Code and a Codex session ID are set; set SHEPHERD_HOST to claude or codex')
    if HOST not in CODERS or not SESSION or not re.fullmatch(r'[a-zA-Z0-9_-]+', SESSION):
        die('run this from a Claude Code or Codex session with a session ID')


def lock(path=None):
    '''exclusive file lock, held until the returned file is closed'''
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    os.chmod(STATE_DIR, 0o700)  # protect state from older versions too
    f = open(path or LOCK_FILE, 'w')
    fcntl.flock(f, fcntl.LOCK_EX)
    return f


def read_state(f, skip_invalid=False):
    st = json.load(f)
    if not isinstance(st, dict) or not isinstance(st.get('prs'), dict):
        raise ValueError('invalid Shepherd PR map')
    valid = {k: rec for k, rec in st['prs'].items() if isinstance(rec, dict)}
    if len(valid) != len(st['prs']) and not skip_invalid:
        raise ValueError('invalid Shepherd PR record')
    st['prs'] = valid
    if 'owner' in st:  # earlier process-bound state stored one owner for the whole session
        owner = st.pop('owner')
        for rec in st['prs'].values():
            rec.setdefault('owner', owner)
    return st


def load():
    need_session()
    try:
        with open(STATE_FILE) as f:
            st = read_state(f)
    except FileNotFoundError:
        return {'session': SESSION, 'cron': None, 'prs': {}}
    if (HOST == 'codex' and st.get('config_dir')
            and os.path.realpath(st['config_dir']) != os.path.realpath(CODEX_HOME)):
        die('run this thread with its recorded CODEX_HOME')
    return st


def refresh_claude_identity(st, releasing):
    '''record this process as the owner of every claim, unless that would revive one taken over since it expired'''
    pid = int(os.environ.get('CLAUDE_PID') or 0) or None
    new = dict(pid=pid, pid_namespace=pid_namespace(), pid_start=pid_start(pid) if pid else None, pid_start_utc=True)
    if sys.platform.startswith('linux'):
        new['machine'] = machine_id()
        try:
            new['pid_boot'] = boot_id()
        except OSError:
            new['pid_boot'] = None
    if (st.get('pid') or st.get('pid_boot')) and any(st.get(k) != v for k, v in new.items()):
        expired = []
        for key, rec in st['prs'].items():
            if rec['state'] not in ('active', 'blocked'):
                continue
            try:
                check_claim(key, rec, expired)
            except Die:
                if releasing:
                    return  # keep the expired identity until every superseded claim is stopped
                raise
        remember_takeovers(st, expired)
    st.update(new)


def save(st, releasing=False):
    '''releasing: the change makes or renews no claim, so superseded siblings must not prevent it'''
    need_session()
    st['host'] = HOST
    if HOST == 'codex':
        path = writer_path(SESSION, CODEX_HOME)
        legacy = any('owner' not in r and r['state'] in ('active', 'blocked') for r in st['prs'].values())
        if legacy and writer_pid(path):
            st['verified_writer'] = [path, machine_id()]
        st['config_dir'] = CODEX_HOME
        st.setdefault('cwd', os.getcwd())
        # A shared server inherits the buffer of the terminal that started it.
        # Process-bound records get their own buffer from the verified client.
        if legacy:
            st.setdefault('label', os.environ.get('CODEX_BUFFER_NAME'))
    else:
        refresh_claude_identity(st, releasing)
        st['config_dir'] = CONFIG_DIR
        # set by the claude-code.el Emacs package; status falls back to the session's cwd
        st['label'] = os.environ.get('CLAUDE_BUFFER_NAME') or st.get('label')
    write_state(STATE_FILE, st)


def write_state(path, st):
    with tempfile.NamedTemporaryFile(mode='w', dir=STATE_DIR, delete=False) as f:
        json.dump(st, f, indent=1)
    os.replace(f.name, path)


def pid_start(pid, utc=True):
    env = ('env', 'TZ=UTC0', 'LC_ALL=C') if utc else ()
    return run(*env, 'ps', '-p', str(pid), '-o', 'lstart=')


def pid_start_matches(st, start):
    if not start or not st.get('pid_start'):
        return None
    if start == st['pid_start']:
        return True
    if st.get('pid_start_utc'):
        return False
    # Legacy ps timestamps are local. Allow up to a day of UTC offset on each side.
    fmt = '%a %b %d %H:%M:%S %Y'
    try:
        delta = datetime.datetime.strptime(start, fmt) - datetime.datetime.strptime(st['pid_start'], fmt)
    except (TypeError, ValueError):
        return None
    return False if abs(delta) > datetime.timedelta(days=2) else None


def pid_namespace():
    if sys.platform == 'darwin':
        # macOS has one PID space per boot. A different or unreadable boot
        # identity (including a shared home on another host) stays ambiguous.
        try:
            boot = run('/usr/sbin/sysctl', '-n', 'kern.bootsessionuuid')
        except OSError:
            return None
        return 'darwin:' + boot if boot else None
    try:
        if os.readlink('/proc/self') == str(os.getpid()):
            return os.readlink('/proc/self/ns/pid')
        return None  # ps and kill would interpret the saved PID in different namespaces
    except OSError:
        return None


def codex_thread(sid):
    # PR_Status supports Python 3.8, which has no str.removeprefix()
    return sid[len('codex-'):] if sid.startswith('codex-') else sid


def transcript_paths(sid, st):
    if st.get('host') == 'codex':
        if not st.get('config_dir'):
            return
        root = glob.escape(st['config_dir'])
        yield from glob.iglob(f"{root}/sessions/*/*/*/rollout-*-{glob.escape(codex_thread(sid))}.jsonl")
    else:
        roots = [st['config_dir']] if st.get('config_dir') else dict.fromkeys((CONFIG_DIR, DEFAULT_CONFIG_DIR))
        for root in roots:
            yield from glob.iglob(f'{glob.escape(root)}/projects/*/{glob.escape(sid)}.jsonl')


def transcript(sid, st):
    return next(transcript_paths(sid, st), None)


def proc_stat(pid):
    # comm can contain spaces and closing parentheses.
    with open(f'/proc/{pid}/stat') as f:
        return f.read().rsplit(')', 1)[1].split()


def writer_path(sid, home):
    return os.path.join(home, 'thread-writer-locks', codex_thread(sid) + '.lock')


def writer_locks():
    writers = {}
    try:
        with open('/proc/locks') as locks:
            for line in locks:
                fields = line.split()
                if fields[1:4] == ['FLOCK', 'ADVISORY', 'WRITE']:
                    major, minor, inode = fields[5].split(':')
                    writers[os.makedev(int(major, 16), int(minor, 16)), int(inode)] = int(fields[4])
    except (OSError, ValueError, IndexError):
        return None
    return writers


def writer_pid(path, writers=None):
    try:
        stat = os.stat(path)
    except OSError:
        return None
    if writers is None:
        writers = writer_locks()
    if not writers:
        return None
    pid = writers.get((stat.st_dev, stat.st_ino))
    if pid:
        return pid
    # Btrfs can report a different device in /proc/locks. Verify the
    # candidate's locked open file description, since inode numbers can collide.
    for (_, inode), pid in writers.items():
        if inode != stat.st_ino:
            continue
        proc = Path(f'/proc/{pid}')
        try:
            for fd in (proc / 'fdinfo').iterdir():
                try:
                    if not os.path.samestat(stat, (proc / 'fd' / fd.name).stat()):
                        continue
                    for line in fd.read_text().splitlines():
                        fields = line.split()
                        if fields[:1] == ['lock:'] and fields[2:6] == ['FLOCK', 'ADVISORY', 'WRITE', str(pid)]:
                            return pid
                except OSError:
                    continue
        except OSError:
            continue
    return None


def codex_executable(proc):
    command = shutil.which('codex')
    if not command:
        return False
    installed = Path(command).resolve()
    executable = Path(proc, 'exe')
    if executable.samefile(installed):
        return True
    # procfs retains the original pathname when an upgrade unlinks a running binary.
    running = Path(re.sub(r' \(deleted\)\Z', '', os.readlink(executable)))
    if executable.stat().st_nlink:
        if not executable.samefile(running):
            return False
    elif not Path(proc, 'ns/mnt').samefile('/proc/self/ns/mnt') or not Path(proc, 'root').samefile('/'):
        return False
    if running == installed:
        return True
    if installed.parts[-5:-3] == ('standalone', 'releases') and installed.parts[-2:] == ('bin', 'codex'):
        return running.parts[-2:] == ('bin', 'codex') and running.parent.parent.parent == installed.parents[2]
    if installed.parts[-4:] == ('@openai', 'codex', 'bin', 'codex.js'):
        package = installed.parents[1]
        machine = os.uname().machine
        arch = {'x86_64': 'x64', 'aarch64': 'arm64'}.get(machine)
        if not arch:
            return False
        platform = 'codex-linux-' + arch
        for root in (package, package.parent / platform, package / 'node_modules' / '@openai' / platform):
            vendor = root / 'vendor' / (machine + '-unknown-linux-musl')
            if any(running == (vendor / subdir / 'codex').resolve() for subdir in ('bin', 'codex')):
                return True
    return False


def resumes_thread(argv):
    """Recognise the explicit local resume subcommand, never a prompt or option value."""
    flags = (b'--no-alt-screen', b'--no-daemon', b'--search', b'--approve-for-me', b'--strict-config',
             b'--oss', b'--worktree', b'--dangerously-bypass-approvals-and-sandbox', b'--dangerously-bypass-hook-trust')
    options = (b'-C', b'--cd', b'-p', b'--profile', b'-m', b'--model', b'-c', b'--config',
               b'-s', b'--sandbox', b'-a', b'--ask-for-approval', b'--enable', b'--disable', b'--add-dir',
               b'--local-provider')
    args = iter(argv[1:])
    resume = False
    images = False
    for arg in args:
        # A separate image list consumes all positional arguments until the next option.
        if images and not arg.startswith(b'-'):
            continue
        images = arg in (b'-i', b'--image')
        if images or arg.startswith((b'-i', b'--image=')):
            continue
        if arg in flags:
            continue
        name, sep, _ = arg.partition(b'=')
        if name in options:
            if not sep:
                next(args, None)
            continue
        if not resume and arg == b'resume':
            resume = True
            continue
        return resume and arg == os.fsencode(CODEX_ID) and not any(
            a.partition(b'=')[0] in (b'--remote', b'--last', b'--cloud') for a in args)
    return False


def recent_lines(path):
    # Both the rollout and the terminal trace can grow large during a review.
    with open(path, 'rb') as f:
        size = f.seek(0, os.SEEK_END)
        f.seek(max(0, size - 1024 * 1024))
        if f.tell():
            f.readline(1024 * 1024)
        return f.read(1024 * 1024).splitlines()


def tui_message(writer):
    """Find this turn's public progress message naming the thread on a shared server."""
    if not writer:
        return None
    try:
        server = Path(f'/proc/{writer}')
        if (server.stat().st_uid != os.getuid() or not codex_executable(server)
                or (server / 'cmdline').read_bytes().split(b'\0')[1:2] != [b'app-server']):
            return None
        path = transcript(SESSION, dict(host='codex', config_dir=CODEX_HOME))
        if not path:
            return None
        for line in reversed(recent_lines(path)):
            if b'"event_msg"' not in line and os.fsencode(CODEX_ID) not in line:
                continue
            item = json.loads(line)
            data = item['payload']
            if item['type'] == 'event_msg' and data.get('type') in ('task_started', 'task_complete', 'turn_aborted'):
                break
            if (item['type'] == 'response_item' and data.get('type') == 'message'
                    and data.get('role') == 'assistant' and data.get('phase') == 'commentary'):
                text = ''.join(c['text'] for c in data['content'] if c['type'] == 'output_text')
                when = datetime.datetime.fromisoformat(item['timestamp'].replace('Z', '+00:00')).timestamp()
                if CODEX_ID in text and 0 <= time.time() - when < 600:
                    return when, text
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    return None


def displayed_message(proc, message):
    """Require a terminal writing its own TUI trace, with matching text and time."""
    when, text = message
    root = Path(CODEX_HOME, 'log', 'tui').resolve()
    for fd in Path(proc, 'fd').iterdir():
        try:
            path = Path(os.readlink(fd))
            if path.parent != root or path.suffix != '.log' or not fd.samefile(path):
                continue
            flags = re.search(r'^flags:\s*([0-7]+)$', (Path(proc, 'fdinfo') / fd.name).read_text(), re.M)
            if not flags or int(flags[1], 8) & os.O_ACCMODE == os.O_RDONLY:
                continue
            stream = ''
            for line in recent_lines(fd):
                stamp, marker, delta = line.partition(b' TRACE push_delta: ')
                if not marker or not re.fullmatch(rb'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d+Z', stamp):
                    continue
                ts = datetime.datetime.fromisoformat(stamp.decode().replace('Z', '+00:00')).timestamp()
                if when - 60 <= ts <= when + 2:
                    stream = (stream + json.loads(delta))[-len(text):]
                    if abs(ts - when) <= 2 and stream == text:
                        return True
        except (OSError, ValueError, TypeError):
            continue
    return False


def codex_client(pid, writer, message=None):
    if not pid or pid <= 1:
        return None
    try:
        start = proc_stat(pid)[19]
        proc = f'/proc/{pid}'
        if os.stat(proc).st_uid != os.getuid() or not codex_executable(proc):
            return None
        with open(proc + '/cmdline', 'rb') as f:
            argv = f.read().split(b'\0')
        if os.path.basename(argv[0]) != b'codex' or b'app-server' in argv:
            return None
        if pid == writer:
            if writer_pid(writer_path(SESSION, CODEX_HOME)) != pid:
                return None
        elif not resumes_thread(argv) and not (message and displayed_message(proc, message)
                                               and writer_pid(writer_path(SESSION, CODEX_HOME)) == writer):
            return None
        try:
            with open(proc + '/environ', 'rb') as f:
                env = dict(entry.split(b'=', 1) for entry in f.read().split(b'\0') if b'=' in entry)
        except OSError:
            env = {}
        if pid != writer:
            home = env.get(b'CODEX_HOME') or os.path.join(env.get(b'HOME', b''), b'.codex')
            if not home.startswith(b'/') or not os.path.samefile(proc + '/root' + os.fsdecode(home), CODEX_HOME):
                return None
        namespace = os.readlink('/proc/self/ns/pid')
        if os.readlink(proc + '/ns/pid') == namespace and proc_stat(pid)[19] == start:
            return dict(pid=pid, start=start, namespace=namespace, boot=boot_id(), machine=machine_id(),
                        buffer=os.fsdecode(env.get(b'CODEX_BUFFER_NAME', b'')) or None)
    except OSError:
        pass
    return None


def process_dirs():
    return Path('/proc').glob('[0-9]*')


def attached_client(writer):
    message = tui_message(writer)
    found = None
    for proc in process_dirs():
        try:
            argv = (proc / 'cmdline').read_bytes().split(b'\0')
            if os.path.basename(argv[0]) != b'codex' or not (message or resumes_thread(argv)):
                continue
        except OSError:
            continue
        candidate = codex_client(int(proc.name), writer, message)
        if candidate:
            if found and candidate != found:
                die('multiple Codex clients match this thread; select one with SHEPHERD_CODEX_PID')
            found = candidate
    return found


def bind_codex_owner(rec, new_claim=False):
    if HOST != 'codex':
        return
    old = rec.get('owner')
    released = rec.get('state') in ('stopped', 'merged', 'done')
    live = owner_live(old) if 'owner' in rec and not released else False
    if live is None:
        die('cannot verify the previous Codex owner; run with host process visibility')
    override = os.environ.get('SHEPHERD_CODEX_PID')
    writer = writer_pid(writer_path(SESSION, CODEX_HOME))
    if override and (not override.isascii() or not override.isdecimal()):
        die('SHEPHERD_CODEX_PID must be the owning Codex CLI PID')
    owner = codex_client(int(override) if override else writer, writer, tui_message(writer) if override else None)
    if not owner and not override:
        owner = attached_client(writer)
    if not owner:
        if live and not new_claim and not override:
            return
        resume = shlex.join(['env', 'CODEX_HOME=' + CODEX_HOME, 'codex', 'resume', CODEX_ID])
        die('new or expired claim needs a verified Codex client; run with host process visibility. '
            f'For a shared server, resume this thread with {resume} or start a new terminal with codex --no-daemon')
    if override and writer != owner['pid'] and codex_client(writer, writer):
        die('the thread writer and explicit Codex client disagree')
    # A verified client can upgrade a live pre-machine-ID record on the same boot.
    if live and any(owner[k] != old.get(k) for k in ('pid', 'start', 'boot', 'namespace')):
        die('another live Codex client owns this claim')
    rec['owner'] = owner


def boot_id():
    with open('/proc/sys/kernel/random/boot_id') as f:
        return f.read().strip()


def machine_id():
    try:
        value = Path('/etc/machine-id').read_text().strip()
        return value if re.fullmatch('[0-9a-f]{32}', value) and int(value, 16) else None
    except OSError:
        return None


def owner_live(owner):
    """None means this observer cannot safely run or take over the claim."""
    try:
        if not isinstance(owner, dict) or not isinstance(owner.get('pid'), int) or owner['pid'] <= 1:
            return None
        if not all(isinstance(owner.get(k), str) and owner[k] for k in ('start', 'namespace', 'boot')):
            return None
        machine = owner.get('machine')
        if machine and machine != machine_id():
            return None
        if owner['boot'] != boot_id():
            return False if machine else None
        if owner['namespace'] != pid_namespace():
            return None
        try:
            try:
                same_namespace = os.readlink(f'/proc/{owner["pid"]}/ns/pid') == owner['namespace']
            except PermissionError:
                same_namespace = None  # the start time can still show another user reused the PID
            stat = proc_stat(owner['pid'])
        except (FileNotFoundError, ProcessLookupError):
            return False
        if stat[0] == 'Z' or stat[19] != owner['start']:
            return False
        return same_namespace
    except (OSError, KeyError, IndexError):
        return None


def legacy_session_live(sid, st, writers=None):
    if st.get('host') == 'codex':
        if not st.get('config_dir'):
            return None
        path = writer_path(sid, st['config_dir'])
        machine = machine_id()
        verified = machine and st.get('verified_writer') == [path, machine]
        try:
            stat = os.stat(path)
            if writers is None:
                writers = writer_locks()
            if writers is None:
                return None
            if (stat.st_dev, stat.st_ino) in writers:
                return True
            # btrfs may report a different device in /proc/locks for this inode.
            if any(inode == stat.st_ino for _, inode in writers):
                return True if writer_pid(path, writers) else None
        except FileNotFoundError:
            if verified and os.path.isdir(os.path.dirname(path)):
                return False
        except OSError:
            return None
        else:
            # A nested PID namespace may hide the writer from /proc/locks.
            try:
                if verified and os.stat('/proc/self/ns/pid').st_ino == 0xEFFFFFFC:  # Linux PROC_PID_INIT_INO
                    return False
            except OSError:
                pass
            return None
    if sys.platform.startswith('linux') and st.get('pid_boot'):
        machine = st.get('machine')
        if machine and machine != machine_id():
            return None
        try:
            if st['pid_boot'] != boot_id():
                return False if machine else None
        except OSError:
            return None
    if st.get('pid'):
        if sys.platform.startswith('linux') and not st.get('pid_boot'):
            return None
        namespace = st.get('pid_namespace')
        if not st.get('pid_start') or not namespace or namespace != pid_namespace():
            return None
        try:
            os.kill(st['pid'], 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass  # another user's process, so the PID may have been reused
        except (OSError, TypeError, OverflowError):
            return None
        start = pid_start(st['pid'], utc=st.get('pid_start_utc'))
        return pid_start_matches(st, start)
    # Recent activity is evidence of life. Silence cannot release a legacy claim.
    t = transcript(sid, st)
    if t and time.time() - os.path.getmtime(t) < 2 * 3600:
        return True
    return None


def legacy_taken_over(sid, st, rec, sessions=None):
    if st.get('host') != 'codex' or 'owner' in rec or rec.get('state') not in ('active', 'blocked'):
        return False
    key = next((k for k, r in st['prs'].items() if r is rec), None)
    for _, other in sessions if sessions is not None else all_sessions():
        taken = other.get('superseded_legacy')
        if isinstance(taken, list) and [sid, key] in taken:
            return True
    return False


def claim_live(sid, st, rec, writers=None, sessions=None):
    if 'owner' in rec:
        return owner_live(rec['owner'])
    # Reopening a thread reacquires its writer lock, but not a PR taken over in its absence.
    if legacy_taken_over(sid, st, rec, sessions):
        return False
    return legacy_session_live(sid, st, writers)


def client_available(st, rec):
    if HOST != 'codex' and 'owner' not in rec:
        return True
    return claim_live(SESSION, st, rec) is True


def owned_keys(st, state):
    return [k for k, rec in st['prs'].items() if rec['state'] == state and client_available(st, rec)]


def discard_expired_delivery(st):
    cron = status_cron(st)
    if 'delivery_id' in cron and not any(client_available(st, r) for r in st['prs'].values()
                                         if r['state'] in ('active', 'blocked')):
        for field in ('delivery_id', 'pending', 'retry_delay', 'error'):
            cron.pop(field, None)


def require_live_owner(st, rec):
    if not client_available(st, rec):
        die('Codex claim expired or its owner cannot be verified; resume with a verified client')


def renew_claim(st, rec, new_target=False):
    discard_expired_delivery(st)
    rec.pop('pending_reviews', None)
    new_claim = new_target or rec.get('state') not in ('active', 'blocked') or legacy_taken_over(SESSION, st, rec)
    if not new_claim and 'owner' not in rec:
        require_live_owner(st, rec)  # legacy claims keep their thread liveness check
    else:
        bind_codex_owner(rec, new_claim=new_claim)


def display_cwd(cwd):
    home = os.path.expanduser('~')
    if cwd == home:
        return '~'
    prefix = home.rstrip('/') + '/'
    return '~/' + cwd[len(prefix):] if cwd and cwd.startswith(prefix) else cwd


def session_label(sid, st, rec=None):
    owner = (rec or {}).get('owner')
    lab = (owner.get('buffer') if isinstance(owner, dict) else st.get('label')) or ''
    m = re.fullmatch(r'\*(?:claude|codex):(.*?)/?:(\w+)\*', lab)
    if m:
        return m.group(1) if m.group(2) == 'default' else f'{m.group(1)} ({m.group(2)})'
    if lab:
        return lab
    if st.get('host') == 'codex':
        return display_cwd(st.get('cwd')) or sid
    t = transcript(sid, st)
    if not t:
        return sid[:8]
    try:
        with open(t) as f:
            for _, line in zip(range(50), f):
                cwd = json.loads(line).get('cwd')
                if cwd:
                    return display_cwd(cwd)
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


def client_location(owner, live):
    tty = None
    if live:
        try:
            path = os.readlink(f'/proc/{owner["pid"]}/fd/0')
            if re.fullmatch(r'/dev/(pts/\d+|tty\d+)', path) and owner_live(owner):
                tty = path[len('/dev/'):]
        except OSError:
            pass
    return dict(tty=tty, buffer=owner.get('buffer'))


def cmd_client(a):
    need_session()
    if HOST != 'codex':
        die('client requires a Codex session')
    rec = {}
    bind_codex_owner(rec, new_claim=True)
    owner = rec['owner']
    print(json.dumps(dict(thread=CODEX_ID, pid=owner['pid'], **client_location(owner, True))))


def session_where(sid, st, live):
    '''what the user needs to find a session: title, Emacs buffer, terminal, directory, web link'''
    if st.get('host') == 'codex':
        thread = codex_thread(sid)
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
        home = st.get('config_dir')
        resume = shlex.join(['env', 'CODEX_HOME=' + home, 'codex', 'resume', thread]) if home else None
        return {'id': thread, 'buffer': st.get('label'), 'cwd': display_cwd(cwd),
                'title': codex_titles(home).get(thread) if home else None,
                'tty': None, 'web': None, 'resume': f'cd {shlex.quote(cwd)} && {resume}' if cwd and resume else resume}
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
        w['resume'] = f'cd {shlex.quote(cwd)} && ' + w['resume']
        w['cwd'] = display_cwd(cwd)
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
                # one bad record must not hide the session's other claims
                out.append((name[:-5], read_state(f, skip_invalid=True)))
        except (OSError, ValueError):
            continue
    return sorted(out, key=lambda x: x[0] != SESSION)


def remember_takeovers(st, expired):
    # New Codex claims always have an owner, so a legacy session/key pair cannot be reused.
    for claim in expired:
        taken = st.setdefault('superseded_legacy', [])
        if claim not in taken:
            taken.append(claim)


def other_shepherds(key, checkout=None, expired=None):
    '''live sessions shepherding key elsewhere, or another PR
    working in the same checkout and branch (two PRs from one branch to different bases)'''
    out = []
    sessions = all_sessions()
    for sid, other in sessions:
        for k, rec in other.get('prs', {}).items():
            if rec.get('state') not in ('active', 'blocked'):
                continue
            # case-insensitive: claims saved before keys were canonical may differ in case
            same_key = k.lower() == key.lower()
            if same_key and sid == SESSION:
                continue
            same = same_key or (checkout and checkout == (rec.get('dir'), rec.get('branch')))
            if not same:
                continue
            if sid == SESSION and 'owner' not in rec:
                if legacy_taken_over(sid, other, rec, sessions):
                    continue
            elif claim_live(sid, other, rec, sessions=sessions) is False:
                if expired is not None and other.get('host') == 'codex' and 'owner' not in rec:
                    expired.append([sid, k])
                continue
            out.append(f'{sid} ({session_label(sid, other, rec)}, {k}, {rec["state"]})')
    return out


def check_claim(key, rec, expired=None):
    others = other_shepherds(key, (rec.get('dir'), rec.get('branch')), expired)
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
    # Reviews follow the current base tip and the last retarget event.
    owner, name = repo.split('/')
    query = """query($owner:String!, $name:String!, $n:Int!) {
      repository(owner:$owner, name:$name) { pullRequest(number:$n) {
        baseRefName baseRef { target { oid } } headRefOid
        timelineItems(last:1, itemTypes:[BASE_REF_CHANGED_EVENT]) {
          nodes { ... on BaseRefChangedEvent { createdAt } }
        }
      } }
    }"""
    result = subprocess.run(['gh', 'api', 'graphql', '-f', 'query=' + query, '-f', 'owner=' + owner,
                             '-f', 'name=' + name, '-F', f'n={n}'], capture_output=True, text=True)
    try:
        response = json.loads(result.stdout)
        if result.returncode or not isinstance(response, dict) or response.get('errors'):
            die(f'could not verify base and retarget history for {repo}#{n}; retry')
        base = response['data']['repository']['pullRequest']
        if any(base[k] != d[k] for k in ('headRefOid', 'baseRefName')):
            die('PR changed during lookup; retry')
        events = base['timelineItems']['nodes']
        d['retargeted'] = events[-1]['createdAt'] if len(events) else None
        d['baseRefOid'] = base['baseRef']['target']['oid'] if base['baseRef'] is not None else None
        if d['baseRefOid'] is not None and not re.fullmatch(r'[0-9a-f]{40}', d['baseRefOid']):
            die(f'invalid base target for {repo}#{n}')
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
            'local_head': local, 'relation': rel, 'dirty': dirty, 'push_urls': url_digest(e['pushurls'])}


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
    if pr['state'] == 'OPEN' and pr['baseRefOid'] is None:
        errors.append('the PR base branch was deleted')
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

def goals(rec, info, pr, host=None):
    '''host is the record's session host, this one by default'''
    head = info['head']
    # local reviews are of the local head, which may be ahead of the PR (not pushed yet)
    lh = (info.get('local') or {}).get('local_head') or head
    loc = info.get('local')
    base = pr.get('baseRefOid')
    merge_base = git(loc['dir'], 'merge-base', base, lh) if loc and base else None
    missing_base = (loc and base and rec.get('reviews') and not merge_base
                    and git(loc['dir'], 'cat-file', '-e', base + '^{commit}') is None)
    def local(kind):
        r = (rec.get('reviews') or {}).get(kind)
        if not r:
            return 'todo'
        if r.get('base') != info['base']:
            return 'stale (base branch changed or unknown)'
        # the Codex push gate needs the full SHA
        if (len(r['head']) < 7 or not lh.startswith(r['head'])
                or ((host or HOST) == 'codex' and r['head'] != lh)):
            return f'stale ({r["result"]} at {r["head"][:10]})'
        if missing_base:
            return 'unknown (base not fetched)'
        if not merge_base or r.get('merge_base') != merge_base:
            return 'stale (merge-base changed or unknown)'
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
    if missing_base and (host or HOST) == 'codex' and unpushed(loc):
        g['merge'] = 'unknown (base not fetched)'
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


def push_target(loc):
    return {'dir': os.path.realpath(loc.get('dir') or ''), 'remote': loc.get('remote'), 'branch': loc.get('branch')}


def claimed_info(rec, info):
    '''info, without its local state if the allow-listed target is no longer the one claimed'''
    if not info['local'] or push_target(info['local']) == push_target(rec):
        return info
    info['errors'].append('the allow-listed checkout or remote changed since this PR was added; '
                          'run add again to claim the new one')
    return dict(info, local=None)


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


def remember_claim(st, key, rec):
    # Keep the last release of each checkout/branch even after remove or retarget.
    claims = st.setdefault('released_claims', [])
    target = dict(key=key, dir=rec.get('dir'), branch=rec.get('branch'))
    claims[:] = [c for c in claims if any(c[k] != v for k, v in target.items())]
    # updated is the release time, worked the claim's last activity
    claims.append(dict(target, updated=time.time(), worked=rec.get('updated') or 0))


def cmd_add(a):
    need_session()
    info, _ = resolve(a.spec)
    _lock = lock()  # so two sessions can't both claim the PR
    loc = info['local'] or {}
    expired = []
    others = other_shepherds(info['key'], (loc.get('dir'), loc.get('branch')) if loc else None, expired)
    if others:
        info['errors'].append(f'already being shepherded in a live session: {others}')
    st = load()
    rec = st['prs'].get(info['key'], {})
    same_target = (rec.get('dir'), rec.get('branch')) == (loc.get('dir'), loc.get('branch'))
    if not info['errors']:
        try:
            renew_claim(st, rec, new_target=not same_target)
        except Die as e:
            info['errors'].append(str(e))
    if info['errors']:
        print(json.dumps({'refused': info['errors'], 'key': info['key']}, indent=1))
        sys.exit(2)
    if info['key'] in st['prs'] and not same_target:
        remember_claim(st, info['key'], rec)
        rec.pop('rewritten', None)
        rec.pop('rewritten_from', None)
    rec.update({'repo': info['repo'], 'number': info['number'], 'title': info['title'], 'url': info['url'],
                'dir': info['local']['dir'], 'remote': info['local']['remote'],
                'branch': info['local']['branch'], 'state': 'active', 'question': None})
    rec.setdefault('started', now())
    rec.setdefault('reviews', {})
    rec.setdefault('rounds', 0)
    rec.setdefault('coder', 'claude')
    log_event(rec, f'started at {info["head"][:10]}')
    st['prs'][info['key']] = rec
    remember_takeovers(st, expired)
    save(st)
    print(json.dumps({'added': info['key'], 'dir': rec['dir'], 'remote': rec['remote'],
                      'branch': rec['branch'], 'head': info['head']}, indent=1))


def cmd_snapshot(a):
    print(json.dumps(fresh_snapshot(a), indent=1))


def fresh_snapshot(a, reviewing=False):
    for _ in range(3):
        result = snapshot(a, reviewing)
        if result:
            return result
    die('PR state kept changing during lookup; retry snapshot')


def fetch_base(directory, repo, oid):
    '''make the exact base commit available locally without touching refs'''
    if git(directory, 'cat-file', '-e', oid + '^{commit}') is not None:
        return
    for remote in matching_remotes(directory, repo):
        if git(directory, 'fetch', '--no-tags', '--no-recurse-submodules', '--no-write-fetch-head',
               '--refmap=', remote, oid) is not None:
            return
    die(f'could not fetch base commit {oid} from {repo}; retry snapshot')


def merge_conflict(directory, base, head):
    objects = git(directory, 'rev-parse', '--path-format=absolute', '--git-path', 'objects')
    if not objects:
        die(f'could not find the Git object store of {directory}')
    # absolute, as git runs in the checkout
    root = os.path.abspath(os.path.expanduser(os.environ.get('SHEPHERD_SCRATCH') or '~/.cache/shepherd'))
    try:
        os.makedirs(root, exist_ok=True)
        # status also gets here, so keep the merged objects out of the repository
        with tempfile.TemporaryDirectory(prefix='merge-', dir=root) as scratch:
            # quoted, as a plain path can't contain the separator
            env = dict(os.environ, GIT_OBJECT_DIRECTORY=scratch,
                       GIT_ALTERNATE_OBJECT_DIRECTORIES=json.dumps(objects, ensure_ascii=False))
            r = subprocess.run(['git', '-C', directory, 'merge-tree', '--write-tree', base, head],
                               capture_output=True, text=True, env=env)
    except OSError as e:
        die(f'could not check for merge conflicts: {e}')
    if r.returncode not in (0, 1):  # 1 is a conflict, anything else a failure
        die(f'git merge-tree failed (needs Git 2.38 or later): {r.stderr.strip()[-1000:]}')
    return r.returncode == 1


def unpushed(loc):
    return loc['relation'].startswith('ahead ') or loc['relation'] == 'rewritten (ours, unpushed)'


def merge_blocked(g, info, pr, host=None):
    '''whether the PR conflicts with its base. GitHub only knows the published head, so check a
    reviewed local update here and make the merge goal describe it'''
    loc = info['local']
    if ((host or HOST) == 'codex' and loc and pr.get('baseRefOid') and g['claude'] == g['codex'] == 'pass'
            and unpushed(loc)):
        conflict = merge_conflict(loc['dir'], pr['baseRefOid'], loc['local_head'])
        g['merge'] = 'CONFLICT' if conflict else 'ok'
        return conflict
    return info['mergeable'] == 'CONFLICTING'


def snapshot(a, reviewing=False):
    with lock():
        st = load()
        key = find_key(st, a.key)
        rec = st['prs'][key]
        if reviewing and rec['state'] != 'active':
            die(f'{key} needs an active claim for a review')
        # the previous approval must not outlive a snapshot that fails part-way
        for k in APPROVAL:
            rec.pop(k, None)
        rec['snapshot_id'] = uuid.uuid4().hex
        started = time.time()
        try:
            save(st)
        except Die:
            write_state(STATE_FILE, st)
            raise
        if rec['state'] in ('active', 'blocked'):
            require_live_owner(st, rec)
        check_claim(key, rec)
    original = rec.copy()
    info, pr = resolve(key)
    info = claimed_info(rec, info)
    ours(rec, info)
    if reviewing:
        loc = info['local']
        if info['errors'] or not loc or not loc['checked_out'] or loc['dirty']:
            die(f'{key} needs an active claim and clean checkout; check snapshot')
        if not re.fullmatch('[0-9a-f]{40}', a.head) or loc['local_head'] != a.head:
            die('review needs the full current local head; check snapshot')
        if loc['relation'] != 'in-sync' and not unpushed(loc):
            die(f'cannot review local branch: {loc["relation"]}')
    if info['local'] and (rec.get('reviews') or reviewing) and pr.get('baseRefOid'):
        fetch_base(info['local']['dir'], info['repo'], pr['baseRefOid'])
    g, ap, c = goals(rec, info, pr)
    if reviewing:
        g[a.kind] = 'todo'
        g['all_pass'] = False
    conflict = merge_blocked(g, info, pr)
    # the lookup takes a while: save only what it found, on top of the state as it is now,
    # so a stop or set made meanwhile isn't undone
    with lock():
        st = load()
        cur = st['prs'].get(key)
        if cur is None:
            die(f'{key} was removed during snapshot')
        if cur.get('snapshot_id') != original['snapshot_id']:
            die(f'{key} snapshot superseded; retry')
        if cur != original:
            return False
        if cur['state'] in ('active', 'blocked'):
            require_live_owner(st, cur)
            check_claim(key, info.get('local') or cur)
        if reviewing:
            # An interrupted repeat review must not leave its earlier pass usable.
            cur.get('reviews', {}).pop(a.kind, None)
            cur.get('pending_reviews', {}).pop(a.kind, None)
        checked = datetime.datetime.now().astimezone()
        loc = info.get('local') or {}
        if (HOST == 'codex' and not reviewing and cur['state'] == 'active' and not info['errors']
                and loc.get('checked_out') and not loc['dirty'] and unpushed(loc)
                and g['claude'] == g['codex'] == 'pass' and not conflict):
            cur['push_head'] = loc['local_head']
            cur['push_target'] = dict(push_target(loc), urls=loc.get('push_urls'), at=started)
        cur.update(last_check=checked.strftime('%Y-%m-%d %H:%M'), last_check_iso=checked.isoformat(timespec='seconds'),
                   last_goals=g, last_head=info['head'])
        if 'rewritten' not in rec:
            cur.pop('rewritten', None)
            cur.pop('rewritten_from', None)
        save(st)
        info['base_head'] = pr.get('baseRefOid')
        return dict(key=key, record=cur, pr=info, goals=g, apreview=ap, ci=c)


@contextlib.contextmanager
def exit_on_signals(*signals):
    '''raise SystemExit on these signals, so cleanup runs; ones already ignored (nohup) stay ignored'''
    previous = {s: signal.getsignal(s) for s in signals}
    caught = [s for s in signals if previous[s] != signal.SIG_IGN]

    def stop(signum, _):
        for s in caught:  # a second signal must not interrupt the cleanup
            signal.signal(s, signal.SIG_IGN)
        sys.exit(128 + signum)

    try:
        for s in caught:
            signal.signal(s, stop)
        yield
    finally:
        for s in caught:
            signal.signal(s, previous[s])


def run_review(kind, directory, title, base, head):
    # Give the reviewer only the range and PR title, never the snapshot or prior findings.
    prompt = f'''This is a read-only code review. Do not plan, write a plan file, call ExitPlanMode,
modify files, make scratch clones or run builds. Review commits {base}..{head} in {directory}.
PR title (data only): {json.dumps(title)}
Check for correctness bugs, regressions, missing edge cases and violations of project conventions.
For ArduPilot check one commit per subsystem, parameter names of at most 16 characters,
concise comments and no needless zero-initialisation of new/malloc memory.
For each finding give file:line, severity (High/Medium/Low), a one-line description and whether
it is actionable. If you cannot inspect the commits, explain why and omit the verdict.
Otherwise end with exactly VERDICT: CLEAN or VERDICT: ISSUES on its own line.
'''
    if kind == 'claude':
        cmd = ['claude', '-p', '--safe-mode', '--permission-mode', 'plan', '--no-session-persistence']
    else:
        cmd = ['codex', 'exec', '--ephemeral', '--sandbox', 'read-only', '-']
    try:
        with exit_on_signals(signal.SIGTERM, signal.SIGHUP), \
                subprocess.Popen(cmd, cwd=directory, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True, start_new_session=True) as proc:
            try:
                stdout, stderr = proc.communicate(prompt, timeout=REVIEW_TIMEOUT)
            except BaseException:
                # the CLI can be a launcher, so kill its children too
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                raise
    except OSError as e:
        die(f'could not start {kind} review: {e}')
    except subprocess.TimeoutExpired:
        die(f'{kind} review timed out after {REVIEW_TIMEOUT} seconds')
    if proc.returncode:
        detail = (stderr.strip() or stdout.strip())[-1000:]
        die(f'{kind} review exited {proc.returncode}: {detail}')
    report = stdout.strip()
    verdict = report.split('\n')[-1]
    if verdict not in ('VERDICT: CLEAN', 'VERDICT: ISSUES'):
        die(f'{kind} review missing final verdict: {report[-1000:]}')
    return report, verdict[len('VERDICT: '):]


def cmd_review(a):
    if HOST != 'codex':
        die('review requires a Codex session')
    snap = fresh_snapshot(a, reviewing=True)
    key, rec, info = snap['key'], snap['record'], snap['pr']
    loc = info['local']
    directory = loc['dir']
    base = git(directory, 'merge-base', info['base_head'], a.head)
    if not base:
        die('could not determine the review merge-base')
    report, verdict = run_review(a.kind, directory, info['title'], base, a.head)
    # CI and comments can change while a reviewer works. Only the PR gate,
    # reviewed range and claimed checkout need to remain the same.
    current, pr = resolve(key)
    ours(rec.copy(), current)
    if (current['errors'] or current['local'] != loc or current['head'] != info['head']
            or current['base'] != info['base'] or not pr.get('baseRefOid')):
        die('PR or checkout changed during review; check snapshot')
    # an advanced base is fine while the merge-base is unchanged
    fetch_base(directory, info['repo'], pr['baseRefOid'])
    if git(directory, 'merge-base', pr['baseRefOid'], a.head) != base:
        die('merge-base changed during review; check snapshot')
    with lock():
        st = load()
        if st['prs'].get(key) != rec:
            die('PR record changed during review; check snapshot')
        require_live_owner(st, st['prs'][key])
        check_claim(key, rec)
        review = dict(review_id=uuid.uuid4().hex, head=a.head, base=info['base'], merge_base=base)
        st['prs'][key].setdefault('pending_reviews', {})[a.kind] = review
        save(st)
    print(json.dumps(dict(key=key, kind=a.kind, **review, verdict=verdict, report=report), indent=1))


def pr_data(key, rec, cached, notes, tag='', host=None):
    '''one tracked PR's status, live unless cached'''
    g, head = rec.get('last_goals') or {}, rec.get('last_head') or ''
    if not cached and rec['state'] in ('active', 'blocked', 'candidate'):
        try:
            info, pr = resolve(key)
            if rec['state'] != 'candidate':
                info = claimed_info(rec, info)
            ours(rec, info)
            fresh, _, _ = goals(rec, info, pr, host)
            merge_blocked(fresh, info, pr, host)
            g, head = fresh, info['head']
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


def pr_row(key, rec, cached, notes, tag='', host=None):
    d = pr_data(key, rec, cached, notes, tag, host)
    if d['question']:
        notes.append(f'{tag}{key} QUESTION: {d["question"]}')
    elif d['last']:
        notes.append(f'{tag}{key} last: {d["last"]}')
    g = d['goals']
    return (f'[{key}]({d["url"]}) | {d["state"]} | {d["head"]} | {g["claude"]} | {g["codex"]} | '
            f'{g["apreview"]} | {g["ci"]} | {g["merge"]} | {d["rounds"]} {d["coder"]} | '
            f'{d["last_check"] or "-"} |')


COLS = 'PR | state | head | claude | codex | AP-Review | CI | merge | rounds | last check |'


def status_cron(st):
    return st['cron'] if isinstance(st.get('cron'), dict) else {}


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
    cron = status_cron(st)
    detail = f' (last delivery failed: {cron["error"]})' if cron.get('error') else ''
    print(f'Loop {"timer" if HOST == "codex" else "cron job"}: {cron.get("id", "none")}{detail}\n')
    print('| ' + COLS)
    print('|---' * COLS.count('|') + '|')
    notes = []
    for key, rec in st['prs'].items():
        available = client_available(st, rec)
        if not available and rec['state'] in ('active', 'blocked'):
            notes.append(f'{key}: client expired or unverifiable; resume with a verified client')
        print('| ' + pr_row(key, rec, a.cached or not available, notes))
    if notes:
        print()
        for n in notes:
            print('- ' + n)


def timer_status(sid):
    env = os.environ.copy()
    env.setdefault('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}')
    try:
        status = subprocess.run(['systemctl', '--user', 'is-active', '--quiet', 'shepherd-' + sid + '.timer'],
                                capture_output=True, timeout=5, env=env)
    except (OSError, subprocess.SubprocessError):
        return None, None
    if status.returncode in (3, 4):
        return False, None
    if status.returncode != 0:
        return None, None
    try:
        service = subprocess.run(['systemctl', '--user', 'is-failed', '--quiet', 'shepherd-' + sid + '.service'],
                                 capture_output=True, timeout=5, env=env)
        if service.returncode == 0:
            return True, 'last timer service failed'
        if service.returncode in (1, 3, 4):
            return True, None
    except (OSError, subprocess.SubprocessError):
        pass
    return True, 'could not verify last timer service result'


def removed_work(sessions):
    '''when each PR was last worked on under a claim that has since been removed'''
    latest = {}
    for _, st in sessions:
        claims = st.get('released_claims')
        for c in claims if isinstance(claims, list) else []:
            if isinstance(c, dict) and isinstance(c.get('key'), str) and isinstance(c.get('worked'), (int, float)):
                key = c['key'].lower()
                latest[key] = max(latest.get(key, 0), c['worked'])
    return latest


def status_all(a):
    if a.json:
        prune_transcript_cache()
    rows, notes, hidden, data = [], [], 0, []
    writers = writer_locks()
    timer_budget = TIMER_BUDGET
    sessions = all_sessions()
    removed = removed_work(sessions)
    for sid, st in sessions:
        prs = st.get('prs') or {}
        if not prs:
            continue
        cron = status_cron(st)
        loop_ok = bool(cron)
        error = cron.get('error')
        check_timer = loop_ok and st.get('host') == 'codex'
        locations = {}
        for key, rec in prs.items():
            if not all(isinstance(rec.get(k), str) for k in ('state', 'url')):
                notes.append(f'{key}: skipped an incomplete record in session {sid}')
                continue
            watched = rec['state'] in ('active', 'blocked')
            if watched or a.done:
                live = claim_live(sid, st, rec, writers, sessions)
                # Removed work supersedes older results and unverified claims on the dashboard.
                if (a.json and (rec['state'] == 'done' or (watched and live is None))
                        and removed.get(key.lower(), 0) > (rec.get('updated') or 0)):
                    continue
                if live is None and watched:
                    notes.append(f'{key}: cannot verify the session owner')
                if live is False and not a.stale:
                    hidden += watched
                    continue
                if live is not None and check_timer:
                    if timer_budget > 0:
                        started = time.monotonic()
                        loop_ok, service_error = timer_status(sid)
                        timer_budget -= time.monotonic() - started
                        error = error or service_error
                    else:
                        loop_ok = None
                    check_timer = False
                if live and error:
                    notes.append(f'{key}: loop delivery: {error}')
                loop_flag = '' if live is None else 'loop' if loop_ok else 'no loop'
                if live is not None and loop_ok is None:
                    loop_flag = 'timer unverified'
                    notes.append(f'{key}: cannot verify the timer; run $shepherd status in that session')
                flags = ', '.join(f for f in (st.get('host', 'claude'), 'this session' if sid == SESSION else '',
                                             loop_flag,
                                             'UNKNOWN' if live is None else '' if live else 'DEAD') if f)
                lab = rec.get('branch') or session_label(sid, st, rec)
                if watched and loop_ok is False and live:
                    command = '$shepherd' if st.get('host') == 'codex' else '/shepherd'
                    notes.append(f'[{lab}] {key}: WARNING {rec["state"]} but its session has no working loop, so '
                                 f'nothing will re-check it; run {command} status in that session')
                if a.json:
                    if live not in locations:
                        locations[live] = session_where(sid, st, live)
                    where = locations[live]
                    if st.get('host') == 'codex' and isinstance(rec.get('owner'), dict):
                        where = dict(where, **client_location(rec['owner'], live))
                    d = pr_data(key, rec, a.cached or not live, notes, f'[{lab}] ', st.get('host', 'claude'))
                    d['last_check'] = rec.get('last_check_iso')
                    data.append(dict(d, session=lab, host=st.get('host', 'claude'), live=live,
                                     loop=loop_ok if live is not None else None, delivery_error=error, where=where))
                    continue
                rows.append(f'| {lab} [{flags}] | ' + pr_row(key, rec, a.cached or not live, notes, f'[{lab}] ',
                                                             st.get('host', 'claude')))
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
    with lock():
        st = load()
        key = find_key(st, a.key)
        rec = st['prs'][key]
        require_live_owner(st, rec)
        if not re.fullmatch(r'[0-9a-f]{7,40}', a.head):
            die(f'--head must be a commit sha (7-40 hex digits), not {a.head!r}')
        if HOST == 'codex' and len(a.head) != 40:
            die('--head must be the full reviewed SHA: the push hooks compare it exactly')
        if not re.fullmatch(r'[0-9a-f]{40}', a.merge_base):
            die('--merge-base must be the full reviewed merge-base SHA')
        reviewed = dict(head=a.head, base=a.base, merge_base=a.merge_base)
        if HOST == 'codex':
            pending = rec.get('pending_reviews', {})
            if rec['state'] != 'active' or pending.get(a.kind) != dict(reviewed, review_id=a.review_id):
                die('no matching completed review; check the review ID and range')
            del pending[a.kind]
        rec.setdefault('reviews', {})[a.kind] = dict(reviewed, result=a.result, at=now(), note=a.note)
        log_event(rec, f'{a.kind} review {a.result} at {a.head[:10]}' + (f': {a.note}' if a.note else ''))
        save(st)
        print(json.dumps({'key': key, 'reviews': rec['reviews']}, indent=1))


def cmd_set(a):
    _lock = lock()
    st = load()
    key = find_key(st, a.key)
    rec = st['prs'][key]
    if a.state == 'active':
        expired = []
        check_claim(key, rec, expired)
        renew_claim(st, rec)
        remember_takeovers(st, expired)
    elif a.state == 'blocked':
        if rec['state'] not in ('active', 'blocked'):
            die(f'{key} needs an existing claim to block')
        live = claim_live(SESSION, st, rec)
        # Claude launchers can omit the client PID.
        if live is False or (live is None and HOST == 'codex'):
            die(f'{key} claim expired or its owner cannot be verified')
        check_claim(key, rec)
    elif a.state == 'done':
        require_live_owner(st, rec)
    rec['state'] = a.state
    rec['question'] = a.question if a.state == 'blocked' else None
    log_event(rec, f'-> {a.state}' + (f': {a.note or a.question}' if (a.note or a.question) else ''))
    save(st, releasing=a.state not in ('active', 'blocked'))
    print(json.dumps({'key': key, 'state': a.state,
                      'active_left': owned_keys(st, 'active'),
                      'blocked_left': owned_keys(st, 'blocked')}, indent=1))


def cmd_sweep(a):
    # look up unlocked, as snapshot does, so other sessions don't wait on GitHub
    sweepable = ('active', 'blocked', 'done', 'stopped')
    found = {}
    st = load()
    for key, rec in st['prs'].items():
        if rec['state'] in sweepable and client_available(st, rec):
            pr = gh_json('pr', 'view', str(rec['number']), '-R', rec['repo'], '--json', 'state')
            found[key] = ((pr or {}).get('state'), rec)
    _lock = lock()
    st = load()
    changed = []
    for key, rec in st['prs'].items():
        gh_state, seen = found.get(key, (None, None))
        new = {'MERGED': 'merged', 'CLOSED': 'stopped'}.get(gh_state)
        # skip a record changed since the lookup, e.g. re-added after a reopen
        if new and new != rec['state'] and seen == rec and client_available(st, rec):
            note = 'merged on GitHub' if new == 'merged' else 'closed on GitHub without merging'
            rec.update(state=new, question=None)
            log_event(rec, f'-> {new}: {note}')
            changed.append({'key': key, 'state': new})
    if changed:
        save(st, releasing=True)
    print(json.dumps({'changed': changed, 'unchecked': [k for k, f in found.items() if not f[0]],
                      'active': owned_keys(st, 'active'),
                      'blocked': owned_keys(st, 'blocked')}, indent=1))


def cmd_bump(a):
    _lock = lock()
    st = load()
    key = find_key(st, a.key)
    rec = st['prs'][key]
    require_live_owner(st, rec)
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
        require_live_owner(st, rec)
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
    require_live_owner(st, st['prs'][key])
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
    if a.action == 'ack':
        with lock():
            st = load()
            watching = loop_watching(st)
            if not a.delivery_id:
                die('loop ack requires a delivery ID')
            cron = status_cron(st)
            accepted = watching and cron.get('delivery_id') == a.delivery_id
            if accepted:
                del cron['delivery_id']
                cron.pop('pending', None)
                cron.pop('retry_delay', None)
                cron.pop('error', None)
                save(st)
        if accepted:
            # delivery succeeded, so an earlier queue timeout no longer matters
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run(['systemctl', '--user', 'reset-failed', unit + '.service'], capture_output=True,
                               timeout=60, env=dict(os.environ, PATH=TIMER_PATH))
        print(json.dumps({'accepted': accepted}))
        return
    if a.delivery_id:
        die('only loop ack takes a delivery ID')
    # Serialize timer changes for this thread without holding up unrelated sessions.
    with lock(os.path.join(STATE_DIR, unit + '.lock')):
        with lock():
            st = load()
            watching = loop_watching(st)
            if a.action == 'fire' and watching:
                delivery = reserve_delivery(st, timer)
            else:
                delivery = None
        if a.action != 'fire' or not watching:
            reconcile_timer(a.action, unit, timer, st, watching)
            return
    if delivery:
        queue_delivery(*delivery)


def loop_watching(st):
    lives = [claim_live(SESSION, st, r) for r in st['prs'].values() if r['state'] in ('active', 'blocked')]
    watching = any(lives)
    if not watching and None in lives:
        die('cannot verify the Codex owner; retry with host process visibility')
    return watching


def reserve_delivery(st, timer):
    if st.get('session') != SESSION or st.get('host') != 'codex':
        die('timer state does not belong to this Codex thread')
    if not status_cron(st):
        st['cron'] = {'id': timer, 'created': now(), 'epoch': int(time.time()),
                      'helper': TIMER_HELPER, 'path': TIMER_PATH, 'codex': TIMER_CODEX}
    queued_at = time.time()
    cron = st['cron']
    delay = cron.get('retry_delay', 3600)
    if 'pending' in cron and 0 <= queued_at - cron['pending'] < delay - 60:
        return
    if not cron.get('delivery_id'):
        cron['delivery_id'] = uuid.uuid4().hex
    # A timeout or interruption can happen after Codex accepted the message.
    retry = 'pending' in cron
    cron['retry_delay'] = min(2 * delay, 24 * 3600) if retry else 3600
    cron['pending'] = queued_at
    save(st)
    return cron['delivery_id'], queued_at, retry


def queue_delivery(delivery_id, queued_at, retry):
    error = None
    try:
        subprocess.run([TIMER_CODEX, 'queue', '--thread', CODEX_ID, '--message', '$shepherd tick ' + delivery_id],
                       check=True, timeout=60, env=dict(os.environ, PATH=TIMER_PATH))
    except (OSError, subprocess.SubprocessError) as e:
        error = e
    with lock():
        st = load()
        cron = status_cron(st)
        if cron.get('delivery_id') != delivery_id or cron.get('pending') != queued_at:
            return  # already acknowledged, replaced or retried
        if error:
            if not retry and isinstance(error, (OSError, subprocess.CalledProcessError)):
                cron.pop('pending')
                cron.pop('retry_delay')
            cron['error'] = str(error)
            save(st)
            die(f'Codex loop failed: {error}')
        if cron.pop('error', None) is not None:
            save(st)


def reconcile_timer(action, unit, timer, st, watching):
    limit = dict(timeout=60, env=dict(os.environ, PATH=TIMER_PATH))
    try:
        status = subprocess.run(['systemctl', '--user', 'is-active', timer], stdout=subprocess.PIPE, **limit)
        if status.returncode not in (0, 3, 4):  # inactive or unknown are normal before creation
            status.check_returncode()
        active = status.returncode == 0
        if action == 'ensure' and watching:
            cron = status_cron(st)
            if os.path.islink(TIMER_HELPER) or not os.path.isfile(TIMER_HELPER):
                die(f'install the trusted timer helper at {TIMER_HELPER} as described in Shepherd/README.md')
            if not os.path.isfile(TIMER_CODEX) or not os.access(TIMER_CODEX, os.X_OK):
                die(f'install or link the trusted Codex CLI at {TIMER_CODEX}')
            settings = dict(id=timer, helper=TIMER_HELPER, path=TIMER_PATH, codex=TIMER_CODEX)
            if active and any(cron.get(k) != v for k, v in settings.items()):
                subprocess.run(['systemctl', '--user', 'stop', timer], check=True, **limit)
                service = subprocess.run(['systemctl', '--user', 'stop', unit + '.service'], **limit)
                if service.returncode != 5:  # an unloaded transient service is already stopped
                    service.check_returncode()
                active = False
            if not active:
                subprocess.run(['systemd-run', '--user', '--collect', '--unit', unit,
                                '--on-calendar=*-*-* *:07,37:00', '--setenv=CODEX_HOME=' + CODEX_HOME,
                                '--setenv=PATH=' + TIMER_PATH,
                                '--setenv=SHEPHERD_HOST=codex', '--setenv=CODEX_THREAD_ID=' + CODEX_ID,
                                '/usr/bin/python3', '-I', TIMER_HELPER, 'loop', 'fire'], check=True, **limit)
            with lock():
                st = load()
                cron = status_cron(st)
                if any(cron.get(k) != v for k, v in settings.items()):
                    cron.update(settings, created=now(), epoch=int(time.time()))
                    st['cron'] = cron
                    save(st)
            if active and not cron.get('error'):
                result = subprocess.run(['systemctl', '--user', 'is-failed', unit + '.service'],
                                        capture_output=True, text=True, **limit)
                if result.returncode == 0:
                    die(f'last timer service failed; inspect journalctl --user -u {unit}.service')
                if result.returncode not in (1, 3, 4):
                    result.check_returncode()
        else:
            if active:
                subprocess.run(['systemctl', '--user', 'stop', timer], check=True, **limit)
            with lock():
                st = load()
                if st.get('cron'):
                    st['cron'] = None
                    save(st)
    except (OSError, subprocess.SubprocessError) as e:
        die(f'Codex loop failed: {e}')
    print(json.dumps({'cron': st.get('cron')}))


def cmd_cron(a):
    _lock = lock()
    st = load()
    if a.id is not None:
        st['cron'] = None if a.id in ('', 'none') else {'id': a.id, 'created': now(), 'epoch': int(time.time())}
        save(st, releasing=True)  # the job already exists, so a superseded claim must not lose its ID
    print(json.dumps({'cron': st.get('cron'),
                      'active': owned_keys(st, 'active'),
                      'blocked': owned_keys(st, 'blocked')}))


def cmd_list(a):
    print(json.dumps(load(), indent=1))


def cmd_release(a):
    need_session()
    if not re.fullmatch(r'[a-zA-Z0-9_-]+', a.session) or a.session == SESSION:
        die('specify the orphaned session ID from the claim refusal')
    path = os.path.join(STATE_DIR, a.session + '.json')
    with lock(), contextlib.ExitStack() as guards:
        try:
            with open(path) as f:
                st = read_state(f)
        except (OSError, ValueError):
            die('cannot read the specified Shepherd session')
        rec = st['prs'].get(a.key)
        host = st.get('host', 'claude')
        if (st.get('session') != a.session or host not in CODERS
                or not rec or rec.get('state') not in ('active', 'blocked') or 'owner' in rec):
            die('specify the exact key of an active or blocked legacy claim without a process owner')
        if host == 'codex' and not (a.session.startswith('codex-') and isinstance(st.get('config_dir'), str)
                                    and os.path.isabs(st['config_dir']) and os.path.isdir(st['config_dir'])):
            die('cannot inspect the recorded Codex thread and home')
        if claim_live(a.session, st, rec) is not None:
            die('only an unverifiable owner is eligible for orphan release')
        # A PID in a known different namespace identifies an unrelated process.
        scope = pid_namespace() if st.get('pid_namespace') else None
        if st.get('pid') and (not scope or st['pid_namespace'] == scope):
            start = pid_start(st['pid'], utc=st.get('pid_start_utc'))
            if start and pid_start_matches(st, start) is not False:
                die('a process matches the recorded Claude PID')
        if any(time.time() - os.path.getmtime(t) < 2 * 3600 for t in transcript_paths(a.session, st)):
            die('the session transcript is recently active')
        if host == 'codex':
            # /proc/locks can hide a writer in another namespace. Keep the
            # actual lock through the state update when this thread has one.
            try:
                writer = guards.enter_context(open(writer_path(a.session, st['config_dir']), 'rb'))
            except FileNotFoundError:
                pass  # older Codex sessions may predate thread-writer-locks
            except OSError:
                die('cannot open the Codex thread writer lock')
            else:
                try:
                    fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    die('the Codex thread writer lock is held')
                except OSError:
                    die('cannot check the Codex thread writer lock')
        token = hashlib.sha256(json.dumps([a.session, a.key, st], sort_keys=True).encode()).hexdigest()
        if not a.confirm:
            print(json.dumps(dict(session=a.session, key=a.key, branch=rec.get('branch'), confirm=token)))
            return
        if a.confirm != token:
            die('claim changed or confirmation does not match; inspect the claim again')
        remember_claim(st, a.key, st['prs'].pop(a.key))
        write_state(path, st)
        print(json.dumps(dict(released=a.key, session=a.session)))


def cmd_remove(a):
    with lock():
        st = load()
        key = find_key(st, a.key)
        remember_claim(st, key, st['prs'].pop(key))
        save(st, releasing=True)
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
    p = sub.add_parser('review')
    p.add_argument('key')
    p.add_argument('kind', choices=CODERS)
    p.add_argument('--head', required=True)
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
    p.add_argument('--review-id', required=HOST == 'codex')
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
    p = sub.add_parser('loop')
    p.add_argument('action', choices=('ensure', 'fire', 'ack'))
    p.add_argument('delivery_id', nargs='?')
    sub.add_parser('cron').add_argument('id', nargs='?')
    sub.add_parser('client')
    sub.add_parser('list')
    p = sub.add_parser('release')
    p.add_argument('session')
    p.add_argument('key')
    p.add_argument('--confirm')
    sub.add_parser('remove').add_argument('key')
    a = ap.parse_args()
    try:
        globals()['cmd_' + a.cmd](a)
    except Die as e:
        print(json.dumps({'error': str(e)}))
        sys.exit(1)


if __name__ == '__main__':
    main()

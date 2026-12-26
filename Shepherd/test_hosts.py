"""Cross-host ownership and status regressions. Uses only temporary local state."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from argparse import Namespace
from unittest.mock import patch

import shepherd as h


class HostTests(unittest.TestCase):
    wait_script = 'echo ready >&2; read -r line'

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cache = patch.dict(os.environ, XDG_CACHE_HOME=tmp.name, SHEPHERD_CODEX_PID='',
                           GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1',
                           SHEPHERD_SCRATCH=os.path.join(tmp.name, 'new', 'scratch'))
        cache.start()
        self.addCleanup(cache.stop)
        self.root = Path(tmp.name)
        self.sid = 'codex-test'
        self.statefile = self.root / (self.sid + '.json')
        self.clients = []
        settings = patch.multiple(h, STATE_DIR=tmp.name, LOCK_FILE=str(self.root / '.lock'),
                                  STATE_FILE=str(self.statefile), HOST='codex', SESSION=self.sid,
                                  process_dirs=self.process_dirs,
                                  CODEX_HOME=tmp.name, CODEX_ID='test', TIMER_CODEX='/bin/true')
        settings.start()
        self.addCleanup(settings.stop)
        self.key = 'owner/repo#1'
        rec = {'state': 'blocked', 'branch': 'fix', 'dir': tmp.name, 'url': 'https://github.com/' + self.key}
        lockfile = Path(h.writer_path(self.sid, tmp.name))
        lockfile.parent.mkdir()
        # Use a separate executable so the writer cannot match a resumed bash client.
        binary = self.root / 'bin' / 'codex'
        binary.parent.mkdir()
        shutil.copy('/bin/bash', binary)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.owner = stack.enter_context(self.client(['flock', '-F', lockfile, binary, '-c', self.wait_script]))
        executable = patch.object(h.shutil, 'which', return_value=binary)
        executable.start()
        self.addCleanup(executable.stop)
        st = {'session': self.sid, 'prs': {self.key: rec}, 'cron': None}
        h.bind_codex_owner(rec, new_claim=True)
        h.save(st)

    @contextlib.contextmanager
    def client(self, args, stdin=subprocess.PIPE, **kwargs):
        with subprocess.Popen(args, stdin=stdin, stderr=subprocess.PIPE, **kwargs) as client:
            try:
                self.assertEqual(client.stderr.readline(), b'ready\n')
                self.clients.append(client)
                yield client
            finally:
                client.terminate()

    def process_dirs(self):
        return (Path(f'/proc/{p.pid}') for p in self.clients if p.poll() is None)

    def stop_owner(self):
        self.owner.stdin.close()
        self.owner.wait()

    def test_owner_exit_and_pid_reuse(self):
        st = h.load()
        self.assertTrue(h.claim_live(self.sid, st, st['prs'][self.key]))
        readlink = os.readlink
        def different_namespace(path):
            return 'child namespace' if path == f'/proc/{self.owner.pid}/ns/pid' else readlink(path)
        with patch.object(os, 'readlink', side_effect=different_namespace):
            self.assertIs(h.claim_live(self.sid, st, st['prs'][self.key]), False)
        def other_user(path):
            if path == f'/proc/{self.owner.pid}/ns/pid':
                raise PermissionError
            return readlink(path)
        with patch.object(os, 'readlink', side_effect=other_user):
            self.assertIsNone(h.claim_live(self.sid, st, st['prs'][self.key]))
            st['prs'][self.key]['owner']['start'] = '0'
            self.assertIs(h.claim_live(self.sid, st, st['prs'][self.key]), False)
        self.assertFalse(h.claim_live(self.sid, st, st['prs'][self.key]))
        self.stop_owner()
        self.assertFalse(h.claim_live(self.sid, h.load(), h.load()['prs'][self.key]))

    def test_installed_codex_executables(self):
        releases = self.root / 'standalone' / 'releases'
        npm = self.root / 'node_modules' / '@openai' / 'codex'
        machine = os.uname().machine
        current = releases / 'new' / 'bin' / 'codex'
        launcher = npm / 'bin' / 'codex.js'
        for path in (current, launcher):
            path.parent.mkdir(parents=True)
            path.touch()
        for command, binary, expected in (
                (current, releases / 'old' / 'bin' / 'codex', True),
                (launcher, npm / 'vendor' / (machine + '-unknown-linux-musl') / 'bin' / 'codex',
                 machine in ('x86_64', 'aarch64')),
                (launcher, self.root / 'unrelated' / 'codex', False)):
            binary.parent.mkdir(parents=True)
            shutil.copy('/bin/bash', binary)
            with self.client([binary, '-c', self.wait_script]) as client, \
                    patch.object(h.shutil, 'which', return_value=command):
                proc = f'/proc/{client.pid}'
                self.assertEqual(h.codex_executable(proc), expected)
                binary.unlink()
                self.assertEqual(h.codex_executable(proc), expected)

    def test_shared_writer_start_resume_and_status(self):
        st = h.load()
        del st['prs'][self.key]['owner']
        h.save(st)
        info = dict(key=self.key, repo='owner/repo', number=1, title='Title', url='url',
                    head='a' * 40, errors=[], local=dict(dir=str(self.root), branch='fix', remote='fork'))
        with patch.object(h, 'codex_client', return_value=None), patch.object(h, 'resolve', return_value=(info, {})), \
                contextlib.redirect_stdout(io.StringIO()):
            with patch.object(h, 'resolve', return_value=(dict(info, key='owner/repo#2', errors=[],
                                                              local=dict(info['local'], branch='new')), {})), \
                    h.lock() as claim_lock, patch.object(h, 'lock', return_value=claim_lock), self.assertRaises(SystemExit) as refusal:
                h.cmd_add(Namespace(spec='owner/repo#2'))
            self.assertEqual(refusal.exception.code, 2)
            self.assertNotIn('owner/repo#2', h.load()['prs'])
            for command, args in [(h.cmd_add, Namespace(spec=self.key)),
                                  (h.cmd_set, Namespace(key=self.key, state='active', question=None, note=None))]:
                with h.lock() as claim_lock, patch.object(h, 'lock', return_value=claim_lock):
                    command(args)
            with patch.object(h, 'TIMER_HELPER', h.__file__), \
                    patch.object(h.subprocess, 'run', side_effect=lambda cmd, **kw: subprocess.CompletedProcess(
                        cmd, 3 if 'is-active' in cmd else 0)):
                h.cmd_loop(Namespace(action='ensure', delivery_id=None))
            h.cmd_status(Namespace(json=False, all=False, cached=True))
        self.assertNotIn('owner', h.load()['prs'][self.key])
        self.assertTrue(h.claim_live(self.sid, h.load(), h.load()['prs'][self.key]))
        self.stop_owner()
        Path(h.writer_path(self.sid, self.root)).unlink()
        self.assertFalse(h.claim_live(self.sid, h.load(), h.load()['prs'][self.key]))

    def test_explicit_resume_client(self):
        # Keep a process with the client argument layout alive until stdin closes.
        (self.root / 'resume').write_text(self.wait_script + '\n')
        bash = '/bin/bash'
        with self.client(['codex', 'resume', 'test'], executable=bash, cwd=self.root,
                         env=dict(os.environ, CODEX_HOME=str(self.root))) as client:
            with patch.object(h.shutil, 'which', return_value=bash), \
                    patch.dict(os.environ, SHEPHERD_CODEX_PID=str(client.pid)):
                st = {'prs': {}}
                h.bind_codex_owner(st, new_claim=True)
                self.assertEqual(st['owner']['pid'], client.pid)
                with patch.dict(os.environ, SHEPHERD_CODEX_PID=''):
                    self.clients.append(client)  # a second sighting of the same process
                    discovered = {}
                    h.bind_codex_owner(discovered, new_claim=True)
                    self.assertEqual(discovered['owner'], st['owner'])
                    with h.lock() as claim_lock, patch.object(h, 'lock', return_value=claim_lock), \
                            self.assertRaisesRegex(h.Die, 'another live Codex client'):
                        h.cmd_set(Namespace(key=self.key, state='active', question=None, note=None))
                    self.assertEqual(h.load()['prs'][self.key]['state'], 'blocked')
                    reused = dict(st['owner'], start='0')
                    with patch.object(h, 'codex_client', side_effect=[st['owner'], reused]), \
                            self.assertRaisesRegex(h.Die, 'multiple Codex clients'):
                        h.attached_client(None)
                with patch.object(h, 'CODEX_HOME', str(self.root.parent)), self.assertRaises(h.Die):
                    h.bind_codex_owner({}, new_claim=True)
                with patch.object(h, 'CODEX_HOME', str(self.root.parent)), self.assertRaisesRegex(h.Die, 'CODEX_HOME'):
                    h.load()
                with self.assertRaisesRegex(h.Die, 'another live Codex client'):
                    h.bind_codex_owner(h.load()['prs'][self.key])
                rec = h.load()['prs'][self.key]
                rec['state'] = 'stopped'
                h.bind_codex_owner(rec, new_claim=True)
                self.assertEqual(rec['owner']['pid'], client.pid)
                with patch.object(h, 'CODEX_ID', 'different'), self.assertRaises(h.Die):
                    h.bind_codex_owner(st, new_claim=True)
                with patch.dict(os.environ, SHEPHERD_CODEX_PID=str(self.owner.pid)), self.assertRaises(h.Die):
                    h.bind_codex_owner(st, new_claim=True)
        # The thread's original writer still holds its lock after the explicit client exited.
        self.assertTrue(h.writer_pid(h.writer_path(self.sid, h.CODEX_HOME)))
        self.assertFalse(h.owner_live(st['owner']))

    def test_resume_arguments(self):
        for args in ('resume test', '--no-alt-screen resume test', 'resume --no-alt-screen test',
                     '--dangerously-bypass-approvals-and-sandbox resume test',
                     '--oss --local-provider ollama resume test', '--image=photo.png resume test',
                     '-i photo.png other.png --no-alt-screen resume test', '-iphoto.png resume test',
                     '-p work --cd=/tmp resume -m model test prompt', 'resume test --no-alt-screen'):
            with self.subTest(args=args):
                self.assertTrue(h.resumes_thread([b'codex'] + args.encode().split()))
        for args in ('resume', 'resume --last test', 'resume other test', 'resume test --remote unix://',
                     '--remote unix:// resume test', 'exec resume test', 'other resume test',
                     '--image photo.png resume test', 'resume -i photo.png test', '--local-provider resume test',
                     '--oss --cloud resume test', '--unknown resume test',
                     '--profile resume test', 'resume --model test', 'resume test-more', '-- resume test'):
            with self.subTest(args=args):
                self.assertFalse(h.resumes_thread([b'codex'] + args.encode().split()))

    def test_client_location(self):
        # A shared server can inherit a different terminal's buffer. Keep the
        # verified client's location separate for each PR even in one thread.
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        tty = os.ttyname(slave)[len('/dev/'):]
        buffer = '*codex:/work/project/:default*'
        env = dict(os.environ, CODEX_HOME=str(self.root), CODEX_BUFFER_NAME=buffer)
        before = self.statefile.read_bytes()
        with self.client(['codex', '-c', self.wait_script, 'resume', '--no-alt-screen', 'test'],
                         executable='/bin/bash', stdin=slave, env=env) as client, \
                patch.object(h.shutil, 'which', return_value='/bin/bash'), \
                patch.dict(os.environ, CODEX_BUFFER_NAME='other terminal'):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                h.cmd_client(None)
            self.assertEqual(json.loads(out.getvalue()), dict(thread='test', pid=client.pid, tty=tty, buffer=buffer))
            self.assertEqual(self.statefile.read_bytes(), before)
            st = h.load()
            rec = dict(st['prs'][self.key], branch='other')
            del rec['owner']
            h.bind_codex_owner(rec, new_claim=True)
            st['prs']['owner/repo#2'] = rec
            h.save(st)
            self.assertEqual(h.session_label(self.sid, st, rec), '/work/project')
            with contextlib.redirect_stdout(io.StringIO()) as out:
                h.status_all(Namespace(json=True, cached=True, stale=True, done=False))
            first, second = json.loads(out.getvalue())['prs']
            self.assertNotEqual(first['where']['buffer'], buffer)
            self.assertEqual(second['where']['buffer'], buffer)
            self.assertEqual(second['where']['tty'], tty)
        self.assertIsNone(h.client_location(rec['owner'], True)['tty'])

    def test_client_help_on_shared_server(self):
        with patch.object(h, 'codex_client', return_value=None), self.assertRaises(h.Die) as error:
            h.cmd_client(None)
        self.assertIn(f'CODEX_HOME={self.root} codex resume test', str(error.exception))
        self.assertIn('codex --no-daemon', str(error.exception))

    def test_shared_server_fresh_terminal(self):
        self.stop_owner()
        rollout = self.root / 'sessions/2026/12/24/rollout-now-test.jsonl'
        trace = self.root / 'log/tui/terminal.1.log'
        for path in (rollout, trace):
            path.parent.mkdir(parents=True)
        stamp = h.datetime.datetime.now(h.datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%fZ')
        message = dict(type='response_item', timestamp=stamp, payload=dict(
            type='message', role='assistant', phase='commentary',
            content=[dict(type='output_text', text='Checking thread test')]))
        rollout.write_text(json.dumps(message) + '\n')
        trace.write_text(f'{stamp} TRACE push_delta: "Checking thread "\n{stamp} TRACE push_delta: "test"\n')
        (self.root / 'app-server').write_text(self.wait_script + '\n')
        env = dict(os.environ, CODEX_HOME=str(self.root))
        def terminal(log):
            return self.client(['codex', '-c', self.wait_script], executable='/bin/bash', env=env, stdout=log)
        with patch.object(h.shutil, 'which', return_value='/bin/bash'), \
                self.client(['codex', 'app-server'], executable='/bin/bash', cwd=self.root) as server, \
                patch.object(h, 'writer_pid', return_value=server.pid), trace.open('a') as log, \
                terminal(log) as client:
            rec = {}
            h.bind_codex_owner(rec, new_claim=True)
            self.assertEqual(rec['owner']['pid'], client.pid)
            with terminal(log) as second:
                with self.assertRaisesRegex(h.Die, 'multiple Codex clients'):
                    h.bind_codex_owner({}, new_claim=True)
                with patch.dict(os.environ, SHEPHERD_CODEX_PID=str(second.pid)):
                    selected = {}
                    h.bind_codex_owner(selected, new_claim=True)
                    self.assertEqual(selected['owner']['pid'], second.pid)
            with patch.object(h.time, 'time', return_value=time.time() + 610), self.assertRaises(h.Die):
                h.bind_codex_owner({}, new_claim=True)
            trace.write_text(f'{stamp} TRACE push_delta: "Checking thread other"\n')
            with self.assertRaises(h.Die):
                h.bind_codex_owner({}, new_claim=True)
            trace.write_text(f'{stamp} TRACE push_delta: "Checking thread test"\n')
            with rollout.open('a') as f:
                print(json.dumps(dict(type='event_msg', payload=dict(type='task_complete'))), file=f)
            with self.assertRaises(h.Die):
                h.bind_codex_owner({}, new_claim=True)
            self.assertTrue(h.owner_live(rec['owner']))
            client.stdin.close()
            client.wait()
            self.assertFalse(h.owner_live(rec['owner']))
            self.assertIsNone(server.poll())

    def test_new_and_released_claim_require_client(self):
        key = 'owner/repo#2'
        info = dict(key=key, repo='owner/repo', number=2, title='Second', url='url', errors=[], head='a' * 40,
                    local=dict(dir=str(self.root), branch='second', remote='fork'))
        with patch.object(h, 'resolve', return_value=(info, {})), contextlib.redirect_stdout(io.StringIO()):
            with h.lock() as claim_lock, patch.object(h, 'lock', return_value=claim_lock):
                h.cmd_add(Namespace(spec=key))
            st = h.load()
            rec = st['prs'][key]
            self.assertEqual(rec['owner']['pid'], self.owner.pid)
            rec['state'] = 'stopped'
            del rec['owner']  # a previously released legacy record also needs a new claim
            h.save(st)
            with patch.object(h, 'codex_client', return_value=None), h.lock() as claim_lock, \
                    patch.object(h, 'lock', return_value=claim_lock), self.assertRaisesRegex(h.Die, 'verified Codex client'):
                h.cmd_set(Namespace(key=key, state='active', question=None, note=None))
            self.assertEqual(h.load()['prs'][key], rec)

    def test_rewrite_stays_with_claimed_checkout(self):
        st = h.load()
        head, rewrite = 'a' * 40, 'b' * 40
        st['prs'][self.key].update(remote='fork', rewritten=rewrite, rewritten_from=head)
        h.save(st)
        local = dict(dir=str(self.root), branch='fix', remote='fork', local_head=rewrite)
        info = dict(key=self.key, repo='owner/repo', number=1, title='Title', url='url',
                    head=head, errors=[], local=local)
        with patch.object(h, 'resolve', return_value=(info, {})), contextlib.redirect_stdout(io.StringIO()):
            for directory, expected in ((self.root, 'rewritten (ours, unpushed)'), (self.root / 'new', 'diverged')):
                local.update(dir=str(directory), relation='diverged')
                with h.lock() as claim_lock, patch.object(h, 'lock', return_value=claim_lock):
                    h.cmd_add(Namespace(spec=self.key))
                rec = h.load()['prs'][self.key]
                h.ours(rec, info)
                self.assertEqual(local['relation'], expected)
            self.assertNotIn('rewritten', rec)
            self.assertNotIn('rewritten_from', rec)

    def test_reclaim_expires_old_delivery(self):
        st = h.load()
        st['prs'][self.key]['owner']['start'] = '0'
        st['cron'] = dict(id='timer', delivery_id='expired', pending=1)
        h.save(st)
        with h.lock() as claim_lock, patch.object(h, 'lock', return_value=claim_lock), \
                contextlib.redirect_stdout(io.StringIO()):
            h.cmd_set(Namespace(key=self.key, state='active', question=None, note=None))
        st = h.load()
        self.assertTrue(h.owner_live(st['prs'][self.key]['owner']))
        self.assertEqual(st['cron'], {'id': 'timer'})

    def test_block_requires_existing_live_claim(self):
        args = Namespace(key=self.key, state='blocked', question='Continue?', note=None)
        st = h.load()
        rec = st['prs'][self.key]
        start = rec['owner']['start']
        for state in ('stopped', 'done', 'merged', 'active', 'blocked'):
            rec['state'] = state
            if state in ('active', 'blocked'):
                rec['owner']['start'] = '0'
            h.save(st)
            with self.subTest(state=state), h.lock() as claim_lock, patch.object(h, 'lock', return_value=claim_lock):
                with self.assertRaises(h.Die):
                    h.cmd_set(args)
                self.assertEqual(h.load(), st)
        rec['state'] = 'active'
        rec['owner']['start'] = start
        h.save(st)
        with h.lock() as claim_lock, patch.object(h, 'lock', return_value=claim_lock), \
                contextlib.redirect_stdout(io.StringIO()):
            h.cmd_set(args)
        blocked = h.load()['prs'][self.key]
        self.assertEqual((blocked['state'], blocked['question']), ('blocked', args.question))
        self.assertEqual(blocked['owner'], rec['owner'])

    def test_block_does_not_revive_expired_claude_claim(self):
        key = 'owner/repo#2'
        st = dict(prs={key: dict(state='active', dir=str(self.root), branch='claude')})
        with patch.multiple(h, HOST='claude', SESSION='claude', STATE_FILE=self.root / 'claude.json'), \
                patch.dict(os.environ, CLAUDE_PID=str(os.getpid())):
            h.save(st)
            st['pid_start'] = 'previous process'
            h.write_state(h.STATE_FILE, st)
            with h.lock() as claim_lock, patch.object(h, 'lock', return_value=claim_lock), \
                    self.assertRaisesRegex(h.Die, 'expired'):
                h.cmd_set(Namespace(key=key, state='blocked', question='Continue?', note=None))
            self.assertEqual(h.load(), st)

    def test_unverifiable_owner_blocks_work_and_takeover(self):
        st = h.load()
        rec = st['prs'][self.key]
        rec['owner']['namespace'] = 'other PID namespace'
        rec.update(push_head='a' * 40, push_target={})
        h.save(st)
        self.assertIsNone(h.claim_live(self.sid, st, rec))
        with self.assertRaises(h.Die), patch.object(h, 'resolve') as resolve:
            h.snapshot(Namespace(key=self.key))
        resolve.assert_not_called()
        # only the earlier push approval is withdrawn
        for field in h.APPROVAL:
            del rec[field]
        rec['snapshot_id'] = h.load()['prs'][self.key]['snapshot_id']
        self.assertEqual(st, h.load())
        with patch.object(h, 'boot_id', return_value='another boot'):
            self.assertIs(h.claim_live(self.sid, st, rec), False)
            with patch.object(h, 'machine_id', return_value='other host'):
                self.assertIsNone(h.claim_live(self.sid, st, rec))
            self.assertIsNone(h.owner_live({k: v for k, v in rec['owner'].items() if k != 'machine'}))
        with self.assertRaisesRegex(h.Die, 'previous Codex owner'):
            h.bind_codex_owner(rec)
        with patch.object(h, 'SESSION', 'rival'):
            with self.assertRaisesRegex(h.Die, 'shepherded'):
                h.check_claim(self.key, rec)
            with self.assertRaisesRegex(h.Die, 'shepherded'):
                h.check_claim('other/repo#2', rec)
        with patch.object(h.subprocess, 'run') as run:
            for action in ('ensure', 'fire', 'ack'):
                with self.assertRaisesRegex(h.Die, 'process visibility'):
                    h.cmd_loop(Namespace(action=action, delivery_id=None))
            run.assert_not_called()
        self.assertEqual(h.owned_keys(st, 'blocked'), [])

    def test_mixed_legacy_and_expired_claims(self):
        st = h.load()
        rec = st['prs'][self.key]
        legacy = dict(rec, branch='old')
        del legacy['owner']
        st['prs']['owner/repo#2'] = legacy
        rec['owner']['start'] = '0'
        h.save(st)
        self.assertEqual(h.owned_keys(st, 'blocked'), ['owner/repo#2'])
        with patch.object(h, 'SESSION', 'rival'):
            self.assertFalse(h.other_shepherds(self.key))
            self.assertTrue(h.other_shepherds('owner/repo#2'))
        with contextlib.redirect_stdout(io.StringIO()) as output:
            h.status_all(Namespace(json=True, cached=True, stale=True, done=False))
        self.assertEqual({r['key']: r['live'] for r in json.loads(output.getvalue())['prs']},
                         {self.key: False, 'owner/repo#2': True})
        with patch.object(h, 'codex_client', return_value=None), self.assertRaisesRegex(h.Die, 'verified Codex client'):
            h.bind_codex_owner(rec)
        self.assertIn('owner', rec)
        rival = dict(st, prs={self.key: dict(rec, owner=dict(rec['owner'], start=h.proc_stat(self.owner.pid)[19]))})
        (self.root / 'codex-rival.json').write_text(json.dumps(rival))
        with h.lock() as claim_lock, patch.object(h, 'lock', return_value=claim_lock), self.assertRaises(h.Die):
            h.cmd_set(Namespace(key=self.key, state='active', question=None, note=None))
        self.assertEqual(h.load()['prs'][self.key], rec)

    def test_expired_legacy_claim_with_live_sibling(self):
        st = h.load()
        rec = st['prs'][self.key]
        rec.update(repo='owner/repo', number=1)
        old = 'owner/repo#2'
        legacy = dict(rec, state='active', number=2, branch='old', push_head='a' * 40)
        del legacy['owner']
        st['prs'][old] = legacy
        h.save(st)
        Path(h.writer_path(self.sid, self.root)).unlink()
        self.assertTrue(h.loop_watching(st))
        with h.lock() as claim_lock, patch.object(h, 'lock', return_value=claim_lock), \
                patch.object(h, 'gh_json', return_value={'state': 'OPEN'}) as lookup, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            h.cmd_sweep(None)
        lookup.assert_called_once_with('pr', 'view', '1', '-R', 'owner/repo', '--json', 'state')
        self.assertEqual(json.loads(out.getvalue())['active'], [])
        with patch.object(h, 'resolve') as resolve, self.assertRaisesRegex(h.Die, 'expired'):
            h.snapshot(Namespace(key=old))
        resolve.assert_not_called()
        self.assertNotIn('push_head', h.load()['prs'][old])

    def test_reopening_legacy_thread_after_takeover(self):
        old = 'codex-old'
        writer = Path(h.writer_path(old, self.root))
        legacy = dict(state='active', branch='fix', dir=str(self.root), url='url')
        sibling = 'owner/repo#3'
        prs = {self.key.upper(): dict(legacy, branch='old'), 'owner/repo#2': legacy,
               sibling: dict(legacy, branch='other')}
        file = self.root / (old + '.json')
        h.write_state(file, dict(session=old, host='codex', config_dir=str(self.root),
                                 verified_writer=[str(writer), h.machine_id()], prs=prs))
        original = file.read_bytes()
        st = h.load()
        st['prs'][self.key]['state'] = 'stopped'
        h.save(st)
        with h.lock() as claim_lock, patch.object(h, 'lock', return_value=claim_lock), \
                contextlib.redirect_stdout(io.StringIO()):
            h.cmd_set(Namespace(key=self.key, state='active', question=None, note=None))
        binary = self.root / 'bin' / 'codex'
        with self.client(['flock', '-F', writer, binary, '-c', self.wait_script]) as resumed:
            h.check_claim(self.key, h.load()['prs'][self.key])
            self.assertEqual(file.read_bytes(), original)
            with patch.multiple(h, SESSION=old, STATE_FILE=str(file)):
                self.assertEqual(h.owned_keys(h.load(), 'active'), [sibling])
                with patch.object(h, 'resolve') as resolve, self.assertRaisesRegex(h.Die, 'expired|shepherded'):
                    h.snapshot(Namespace(key=self.key))
                resolve.assert_not_called()
            with contextlib.redirect_stdout(io.StringIO()):
                h.cmd_remove(Namespace(key=self.key))
            with patch.multiple(h, SESSION=old, STATE_FILE=str(file), CODEX_ID='old'), \
                    h.lock() as claim_lock, patch.object(h, 'lock', return_value=claim_lock), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(h.owned_keys(h.load(), 'active'), [sibling])
                h.cmd_set(Namespace(key=self.key, state='active', question=None, note=None))
                self.assertEqual(h.load()['prs'][self.key.upper()]['owner']['pid'], resumed.pid)

    def test_legacy_resume_requires_live_writer(self):
        st = h.load()
        rec = st['prs'][self.key]
        del rec['owner']
        rec['question'] = 'Continue?'
        h.save(st)
        self.stop_owner()
        Path(h.writer_path(self.sid, self.root)).unlink()
        for live in (False, None):
            if live is None:
                del st['verified_writer']
                h.write_state(self.statefile, st)
            self.assertIs(h.claim_live(self.sid, st, rec), live)
            info = dict(key=self.key, local=dict(dir=rec['dir'], branch=rec['branch']), errors=[])
            with h.lock() as claim_lock, patch.object(h, 'lock', return_value=claim_lock), \
                    patch.object(h, 'resolve', return_value=(info, {})), contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaisesRegex(h.Die, 'expired|verif'):
                    h.cmd_set(Namespace(key=self.key, state='active', question=None, note=None))
                with self.assertRaises(SystemExit) as refusal:
                    h.cmd_add(Namespace(spec=self.key))
                self.assertEqual(refusal.exception.code, 2)
            self.assertEqual(h.load(), st)

    def test_legacy_rollout(self):
        st = h.load()
        del st['prs'][self.key]['owner']
        Path(h.writer_path(self.sid, self.root)).parent.rename(self.root / 'old-locks')
        Path(h.writer_path(self.sid, self.root)).parent.mkdir()  # created by a newer thread
        rollout = self.root / 'sessions/2026/01/01/rollout-1-test.jsonl'
        rollout.parent.mkdir(parents=True)
        rollout.touch()
        self.assertTrue(h.claim_live(self.sid, st, st['prs'][self.key]))
        os.utime(rollout, (0, 0))
        self.assertIsNone(h.claim_live(self.sid, st, st['prs'][self.key]))

    def test_expired_legacy_loop(self):
        st = h.load()
        del st['prs'][self.key]['owner']
        st['cron'] = dict(id='timer', delivery_id='expired', pending=1)
        h.save(st)
        self.stop_owner()
        Path(h.writer_path(self.sid, self.root)).unlink()
        with patch.object(h.subprocess, 'run', return_value=subprocess.CompletedProcess([], 3)) as system:
            with contextlib.redirect_stdout(io.StringIO()) as output:
                h.cmd_loop(Namespace(action='ack', delivery_id='expired'))
            self.assertFalse(json.loads(output.getvalue())['accepted'])
            system.assert_not_called()
            self.assertEqual(h.load()['cron'], st['cron'])
            with contextlib.redirect_stdout(io.StringIO()):
                h.cmd_loop(Namespace(action='ensure', delivery_id=None))
            self.assertIsNone(h.load()['cron'])
            self.assertEqual([call.args[0][2] for call in system.call_args_list], ['is-active'])

    def test_legacy_writer_visibility(self):
        st = h.load()
        with patch.object(h.fcntl, 'flock', side_effect=AssertionError('status took a lock')):
            self.assertIs(h.legacy_session_live(self.sid, st), True)
            stat = os.stat(h.writer_path(self.sid, self.root))
            self.assertIs(h.legacy_session_live(self.sid, st, {(stat.st_dev + 1, stat.st_ino): self.owner.pid}), True)
            self.assertIsNone(h.legacy_session_live(self.sid, st, {(stat.st_dev + 1, stat.st_ino): os.getpid()}))
            self.assertEqual(h.writer_pid(h.writer_path(self.sid, self.root),
                                          {(stat.st_dev + 1, stat.st_ino): self.owner.pid}), self.owner.pid)
            with open(h.writer_path(self.sid, self.root)):
                self.assertIsNone(h.writer_pid(h.writer_path(self.sid, self.root),
                                               {(stat.st_dev + 1, stat.st_ino): os.getpid()}))
            self.assertIsNone(h.legacy_session_live(self.sid, st, {}))
            del st['prs'][self.key]['owner']
            h.save(st)
            for inode, expected in ((0xEFFFFFFC, False), (1, None)):
                real_stat = os.stat
                def stat(path):
                    return Namespace(st_ino=inode) if path == '/proc/self/ns/pid' else real_stat(path)
                with patch.object(os, 'stat', side_effect=stat):
                    self.assertIs(h.legacy_session_live(self.sid, st, {}), expected)

    def test_claude_claim_across_timezones(self):
        key = 'owner/repo#2'
        st = dict(prs={key: dict(state='active', dir=str(self.root), branch='claude')})
        with patch.object(h, 'HOST', 'claude'), patch.object(h, 'STATE_FILE', self.root / 'claude.json'), \
                patch.dict(os.environ, CLAUDE_PID=str(os.getpid()), TZ='UTC-10'):
            h.save(st)
            legacy = dict(st, pid_start=h.pid_start(os.getpid(), utc=False))
            del legacy['pid_start_utc']
            self.assertIs(h.legacy_session_live('claude', legacy), True)
        with patch.dict(os.environ, TZ='UTC0'):
            self.assertIs(h.legacy_session_live('claude', st), True)
            self.assertTrue(h.other_shepherds(key))
            self.assertIsNone(h.legacy_session_live('claude', legacy))

    def test_claude_claim_namespace(self):
        rec = dict(state='active', dir=str(self.root), branch='claude')
        st = dict(prs={'owner/repo#2': rec})
        with patch.object(h, 'HOST', 'claude'), patch.object(h, 'STATE_FILE', self.root / 'claude.json'), \
                patch.dict(os.environ, CLAUDE_PID=str(os.getpid())):
            h.save(st)
        self.assertTrue(h.legacy_session_live('claude', st))
        with patch.object(h, 'pid_namespace', return_value='different'):
            self.assertTrue(h.other_shepherds('owner/repo#3', (str(self.root), 'claude')))
        st['pid_start'] = 'previous process'
        self.assertIs(h.legacy_session_live('claude', st), False)
        # another user's process may have reused the PID
        with patch.object(h.os, 'kill', side_effect=PermissionError):
            self.assertIs(h.legacy_session_live('claude', st), False)
            with patch.object(h, 'pid_start', return_value=None):
                self.assertIsNone(h.legacy_session_live('claude', st))
        with patch.object(h, 'boot_id', return_value='another boot'):
            self.assertIs(h.legacy_session_live('claude', st), False)
            self.assertIs(h.legacy_session_live('claude', dict(st, pid=None)), False)
            with patch.object(h, 'machine_id', return_value='another machine'):
                self.assertIsNone(h.legacy_session_live('claude', st))
            del st['machine']
            self.assertIsNone(h.legacy_session_live('claude', st))
        del st['pid_boot']
        self.assertIsNone(h.legacy_session_live('claude', st))
        del st['pid_namespace']
        self.assertIsNone(h.legacy_session_live('claude', st))

    def test_codex_status_without_config_dir(self):
        st = h.load()
        del st['config_dir'], st['prs'][self.key]['owner']
        h.write_state(self.statefile, st)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            h.status_all(Namespace(json=True, cached=True, stale=True, done=True))
        row, = json.loads(output.getvalue())['prs']
        self.assertIsNone(row['live'])
        self.assertIsNone(row['where']['resume'])

    def test_malformed_session_with_owner(self):
        broken = self.root / 'broken.json'
        for prs in ({}, {'prs': None}):
            broken.write_text(json.dumps(dict(owner={}, **prs)))
            self.assertEqual([sid for sid, _ in h.all_sessions()], [self.sid])
        # a malformed record must not release the session's valid claims
        valid = 'owner/repo#2'
        broken.write_text(json.dumps(dict(prs={self.key: [], valid: h.load()['prs'][self.key]})))
        self.assertEqual(list(dict(h.all_sessions())['broken']['prs']), [valid])
        self.assertTrue(h.other_shepherds(valid))
        with broken.open() as f, self.assertRaisesRegex(ValueError, 'PR record'):
            h.read_state(f)

    def test_status_ignores_malformed_cron(self):
        st = h.load()
        st['cron'] = ['broken']
        h.write_state(self.statefile, st)
        other = 'owner/repo#2'
        (self.root / 'other.json').write_text(json.dumps(dict(prs={other: st['prs'][self.key]})))
        with contextlib.redirect_stdout(io.StringIO()) as output:
            h.status_all(Namespace(json=True, cached=True, stale=False, done=False))
        rows = json.loads(output.getvalue())['prs']
        self.assertEqual([p['key'] for p in rows], [self.key, other])
        self.assertIs(rows[0]['loop'], False)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            h.cmd_status(Namespace(json=False, all=False, cached=True))
        self.assertIn(self.key, output.getvalue())
        self.assertEqual(h.load(), st)

    def test_ensure_repairs_malformed_cron(self):
        for code in (0, 3):
            st = h.load()
            st['cron'] = ['broken']
            h.write_state(self.statefile, st)
            with patch.object(h, 'TIMER_HELPER', h.__file__), contextlib.redirect_stdout(io.StringIO()), \
                    patch.object(h.subprocess, 'run', return_value=subprocess.CompletedProcess([], code)) as system:
                h.cmd_loop(Namespace(action='ensure', delivery_id=None))
            self.assertEqual(system.call_args.args[0][0], 'systemd-run')
            self.assertEqual(h.load()['cron']['id'], 'shepherd-codex-test.timer')

    def test_delivery_repairs_malformed_cron(self):
        st = h.load()
        st['cron'] = ['broken']
        h.write_state(self.statefile, st)
        with patch.object(h.subprocess, 'run') as queue:
            with contextlib.redirect_stdout(io.StringIO()) as output:
                h.cmd_loop(Namespace(action='ack', delivery_id='old'))
            self.assertFalse(json.loads(output.getvalue())['accepted'])
            h.cmd_loop(Namespace(action='fire', delivery_id=None))
            cron = h.load()['cron']
            self.assertEqual(cron['id'], 'shepherd-codex-test.timer')
            self.assertEqual(queue.call_args.args[0][-1], '$shepherd tick ' + cron['delivery_id'])

    def test_status_skips_incomplete_records(self):
        valid = 'owner/repo#4'
        (self.root / 'broken.json').write_text(json.dumps(dict(prs={
            'owner/repo#2': {'state': 'active'}, 'owner/repo#3': {'url': 'url'},
            valid: h.load()['prs'][self.key]})))
        with contextlib.redirect_stdout(io.StringIO()) as output:
            h.status_all(Namespace(json=True, cached=True, stale=True, done=True))
        data = json.loads(output.getvalue())
        self.assertEqual([p['key'] for p in data['prs']], [self.key, valid])
        self.assertEqual(sum('incomplete record' in note for note in data['notes']), 2)
        # it still reserves the PR
        self.assertTrue(h.other_shepherds('owner/repo#2'))

    def test_snapshot_checks_claim_before_lookup(self):
        st = h.load()
        rec = st['prs'][self.key]
        rec.update(state='active', push_head='a' * 40, push_target={})
        h.save(st)
        rival = dict(st, prs={'owner/repo#2': dict(rec, state='blocked')})
        h.write_state(self.root / 'rival.json', rival)
        with patch.object(h, 'resolve') as resolve, self.assertRaisesRegex(h.Die, 'shepherded'):
            h.snapshot(Namespace(key=self.key))
        resolve.assert_not_called()
        for field in h.APPROVAL:
            self.assertNotIn(field, h.load()['prs'][self.key])

    def test_snapshot_does_not_revive_expired_claim(self):
        # the setUp session took over this Claude session's expired claim
        file = self.root / 'claude.json'
        rec = dict(state='active', dir=str(self.root), branch='fix', url='url', push_head='a' * 40)
        with patch.multiple(h, HOST='claude', SESSION='claude', STATE_FILE=str(file)), \
                patch.dict(os.environ, CLAUDE_PID=str(os.getpid())), patch.object(h, 'resolve') as resolve:
            h.save(dict(session='claude', cron=None, prs={self.key: rec}))
            st = h.load()
            st['pid_start'] = 'previous process'
            h.write_state(file, st)
            with self.assertRaisesRegex(h.Die, 'shepherded'):
                h.snapshot(Namespace(key=self.key))
            resolve.assert_not_called()
            after = h.load()
            self.assertEqual(after['pid_start'], 'previous process')
            self.assertIs(h.legacy_session_live('claude', after), False)
            self.assertNotIn('push_head', after['prs'][self.key])

    def test_superseded_sibling_keeps_expired_identity(self):
        # the setUp session took over two of this Claude session's three expired claims
        sibling, third = 'owner/repo#2', 'owner/repo#3'
        st = h.load()
        st['prs'][third] = dict(st['prs'][self.key], branch='third')
        h.save(st)
        rival = self.statefile.read_bytes()
        rec = dict(state='active', dir=str(self.root), branch='fix', url='url')
        prs = {self.key: rec, third: dict(rec, branch='third'),
               sibling: dict(rec, branch='other', push_head='a' * 40)}
        file = self.root / 'claude.json'

        def stop(key):
            with h.lock() as claim_lock, patch.object(h, 'lock', return_value=claim_lock), \
                    contextlib.redirect_stdout(io.StringIO()):
                h.cmd_set(Namespace(key=key, state='stopped', question=None, note=None))
            return h.load()

        with patch.multiple(h, HOST='claude', SESSION='claude', STATE_FILE=str(file)), \
                patch.dict(os.environ, CLAUDE_PID=str(os.getpid())), \
                patch.object(h, 'resolve', side_effect=h.Die('looked up')) as resolve:
            h.save(dict(session='claude', cron=None, prs=prs))
            st = h.load()
            st['pid_start'] = 'previous process'
            h.write_state(file, st)
            with self.assertRaisesRegex(h.Die, self.key + ' is now being shepherded'):
                h.snapshot(Namespace(key=sibling))
            resolve.assert_not_called()
            st = h.load()
            self.assertEqual(st['pid_start'], 'previous process')
            self.assertNotIn('push_head', st['prs'][sibling])
            # a cron job that already exists is still recorded
            with h.lock() as claim_lock, patch.object(h, 'lock', return_value=claim_lock), \
                    contextlib.redirect_stdout(io.StringIO()):
                h.cmd_cron(Namespace(id='job'))
            st = h.load()
            self.assertEqual(st['cron']['id'], 'job')
            self.assertEqual(st['pid_start'], 'previous process')
            # each superseded claim can be stopped while the other remains
            st = stop(self.key)
            self.assertEqual(st['prs'][self.key]['state'], 'stopped')
            self.assertEqual(st['pid_start'], 'previous process')
            st = stop(third)
            self.assertEqual(st['prs'][third]['state'], 'stopped')
            self.assertIs(h.legacy_session_live('claude', st), True)
            with self.assertRaisesRegex(h.Die, 'looked up'):
                h.snapshot(Namespace(key=sibling))
        self.assertEqual(self.statefile.read_bytes(), rival)

    def test_release_orphan(self):
        args = Namespace(session='claude-old', key=self.key, confirm=None)
        file = self.root / (args.session + '.json')
        other = 'owner/repo#2'
        rec = dict(state='active', dir=str(self.root), branch='fix')
        st = dict(session=args.session, config_dir=str(self.root), prs={self.key: rec, other: dict(rec, branch='old')})
        file.write_text(json.dumps(st))
        trans = self.root / 'projects' / 'project' / (args.session + '.jsonl')
        trans.parent.mkdir(parents=True)
        trans.touch()
        with self.assertRaisesRegex(h.Die, 'unverifiable'):
            h.cmd_release(args)
        trans.unlink()
        with contextlib.redirect_stdout(io.StringIO()) as preview:
            h.cmd_release(args)
        args.confirm = json.loads(preview.getvalue())['confirm']
        self.assertEqual(json.loads(file.read_text()), st)
        with contextlib.redirect_stdout(io.StringIO()):
            h.cmd_release(args)
        self.assertNotIn(self.key, json.loads(file.read_text())['prs'])
        st.update(pid=os.getpid(), pid_start=h.pid_start(os.getpid()))
        file.write_text(json.dumps(st))
        with self.assertRaisesRegex(h.Die, 'matches'):
            h.cmd_release(args)
        st['pid_namespace'] = 'previous boot'
        file.write_text(json.dumps(st))
        with self.assertRaisesRegex(h.Die, 'claim changed'):
            h.cmd_release(args)
        with contextlib.redirect_stdout(io.StringIO()) as preview:
            args.confirm = None
            h.cmd_release(args)
            args.confirm = json.loads(preview.getvalue())['confirm']
            h.cmd_release(args)
        released = json.loads(file.read_text())
        self.assertEqual(released['prs'], {other: st['prs'][other]})
        self.assertEqual(released['released_claims'][0]['key'], self.key)
        self.assertEqual(released['pid_start'], st['pid_start'])

    def test_release_legacy_reused_pid(self):
        args = Namespace(session='claude-old', key=self.key, confirm=None)
        file = self.root / (args.session + '.json')
        st = dict(session=args.session, config_dir=str(self.root), pid=os.getpid(),
                  pid_start='Wed Jan  1 20:00:00 2025', prs={self.key: dict(state='active')})
        file.write_text(json.dumps(st))
        for start in ('Thu Jan  2 22:00:00 2025', 'unreadable'):
            with patch.object(h, 'pid_start', return_value=start), self.assertRaisesRegex(h.Die, 'matches'):
                h.cmd_release(args)
        with patch.object(h, 'pid_start', return_value='Sun Jun  1 12:00:00 2025'), \
                contextlib.redirect_stdout(io.StringIO()) as preview:
            h.cmd_release(args)
            args.confirm = json.loads(preview.getvalue())['confirm']
            h.cmd_release(args)
        self.assertNotIn(self.key, json.loads(file.read_text())['prs'])

    def test_darwin_pid_scope(self):
        with patch.object(sys, 'platform', 'darwin'), patch.object(h, 'run', return_value='boot-id'):
            scope = h.pid_namespace()
            self.assertTrue(scope)
            st = dict(pid=os.getpid(), pid_namespace=scope, pid_start='boot-id')
            self.assertIs(h.legacy_session_live('claude', st), True)
            with patch.object(h.os, 'kill', side_effect=ProcessLookupError):
                self.assertIs(h.legacy_session_live('claude', st), False)
                st['pid_namespace'] = 'another boot'
                self.assertIsNone(h.legacy_session_live('claude', st))

    def test_release_legacy_codex_from_claude(self):
        st = h.load()
        rec = st['prs'][self.key]
        sibling = 'owner/repo#2'
        st['prs'][sibling] = dict(rec, branch='other')
        del rec['owner']
        h.save(st)
        original = self.statefile.read_bytes()
        args = Namespace(session=self.sid, key=self.key, confirm=None)
        writer = Path(h.writer_path(self.sid, self.root))
        self.stop_owner()
        with patch.multiple(h, HOST='claude', SESSION='reviewer'), patch.object(h, 'writer_locks', return_value=None):
            with contextlib.redirect_stdout(io.StringIO()) as preview:
                h.cmd_release(args)
            args.confirm = json.loads(preview.getvalue())['confirm']
            with writer.open() as holder:
                h.fcntl.flock(holder, h.fcntl.LOCK_EX | h.fcntl.LOCK_NB)
                with self.assertRaisesRegex(h.Die, 'writer lock is held'):
                    h.cmd_release(args)
            rollout = self.root / 'sessions/2026/01/01/rollout-1-test.jsonl'
            rollout.parent.mkdir(parents=True)
            rollout.touch()
            with self.assertRaisesRegex(h.Die, 'transcript'):
                h.cmd_release(args)
            os.utime(rollout, (0, 0))
            self.assertEqual(self.statefile.read_bytes(), original)
            with self.assertRaisesRegex(h.Die, 'process owner'):
                h.cmd_release(Namespace(session=self.sid, key=sibling, confirm=args.confirm))
            save = h.write_state
            def write(path, state):
                with writer.open() as contender, self.assertRaises(BlockingIOError):
                    h.fcntl.flock(contender, h.fcntl.LOCK_EX | h.fcntl.LOCK_NB)
                save(path, state)
            with patch.object(h, 'write_state', side_effect=write), contextlib.redirect_stdout(io.StringIO()):
                h.cmd_release(args)
        released = h.load()
        self.assertEqual(released['prs'], {sibling: st['prs'][sibling]})
        self.assertEqual(released['released_claims'][0]['key'], self.key)
        self.assertEqual(released['host'], 'codex')

    def test_release_codex_predating_writer_locks(self):
        st = h.load()
        del st['prs'][self.key]['owner']
        h.write_state(self.statefile, st)
        self.stop_owner()
        locks = Path(h.writer_path(self.sid, self.root)).parent
        locks.rename(self.root / 'old-locks')
        args = Namespace(session=self.sid, key=self.key, confirm=None)
        with patch.object(h, 'SESSION', 'codex-reviewer'), contextlib.redirect_stdout(io.StringIO()) as preview:
            h.cmd_release(args)
            args.confirm = json.loads(preview.getvalue())['confirm']
            st['prs'][self.key]['state'] = 'active'
            h.write_state(self.statefile, st)
            with self.assertRaisesRegex(h.Die, 'claim changed'):
                h.cmd_release(args)
            args.confirm = None
            with contextlib.redirect_stdout(io.StringIO()) as fresh:
                h.cmd_release(args)
            args.confirm = json.loads(fresh.getvalue())['confirm']
            h.cmd_release(args)
        self.assertNotIn(self.key, h.load()['prs'])
        self.assertFalse(locks.exists())

    def test_both_views_and_claims(self):
        legacy = {'pid': os.getpid(), 'pid_start': h.pid_start(os.getpid()),
                  'prs': {'owner/repo#2': {'state': 'active', 'branch': 'other', 'url': 'url'}}}
        (self.root / 'test.json').write_text(json.dumps(legacy))
        with patch.object(h, 'SESSION', 'test'):
            self.assertTrue(h.other_shepherds(self.key))
            self.assertTrue(h.other_shepherds('owner/repo#3', (str(self.root), 'fix')))
            args = Namespace(json=True, stale=False, done=False, cached=True)
            with contextlib.redirect_stdout(io.StringIO()) as output:
                h.status_all(args)
            rows = json.loads(output.getvalue())['prs']
            self.assertEqual([p['host'] for p in rows], ['claude', 'codex'])
            self.assertIn('codex resume test', rows[1]['where']['resume'])
            args.json = False
            with contextlib.redirect_stdout(io.StringIO()) as output:
                h.status_all(args)
            for row in rows:
                self.assertIn(row['key'], output.getvalue())
            self.stop_owner()
            self.assertFalse(h.other_shepherds(self.key))

    def test_only_clean_reviewed_snapshot_enables_push(self):
        st = h.load()
        rec = st['prs'][self.key]
        rec.update(state='active', remote='fork')
        h.save(st)
        head = 'a' * 40
        local = dict(dir=str(self.root), remote='fork', branch='fix', checked_out=True, dirty=False,
                     relation='ahead 1', local_head=head, push_urls='digest')
        info = dict(repo='owner/repo', local=local, head='b' * 40, mergeable='MERGEABLE', errors=[])
        goals = dict(claude='pass', codex='pass')

        def snapshot():
            h.cmd_snapshot(Namespace(key=self.key))
            return h.load()['prs'][self.key].get('push_head')

        with patch.object(h, 'resolve', return_value=(info, {})) as resolve, \
                patch.object(h, 'goals', return_value=(goals, None, None)), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(snapshot(), head)
            info['mergeable'] = 'CONFLICTING'
            self.assertIsNone(snapshot())
            st = h.load()
            base = 'c' * 40
            with patch.object(h, 'merge_conflict', return_value=False):
                resolve.return_value = info, {'baseRefOid': base}
                self.assertEqual(snapshot(), head)
                self.assertEqual(h.load()['prs'][self.key]['last_goals']['merge'], 'ok')
                # live status describes the same local update
                goals['merge'] = 'CONFLICT'
                live = h.pr_data(self.key, h.load()['prs'][self.key], False, [])
                self.assertEqual(live['goals']['merge'], 'ok')
            # the published head merges, but the unpushed update conflicts with the base
            info['mergeable'] = 'MERGEABLE'
            with patch.object(h, 'merge_conflict', return_value=True):
                self.assertIsNone(snapshot())
            self.assertEqual(h.load()['prs'][self.key]['last_goals']['merge'], 'CONFLICT')
            info['mergeable'] = 'CONFLICTING'
            local['relation'] = 'diverged'
            st['prs'][self.key].update(rewritten=head, rewritten_from=info['head'],
                                       reviews={'codex': {'merge_base': base}})
            h.save(st)
            with patch.object(h, 'git', return_value=''), patch.object(h, 'merge_conflict', return_value=False):
                resolve.return_value = info, {'baseRefOid': base}
                self.assertEqual(snapshot(), head)
                resolve.return_value = info, {'baseRefOid': 'd' * 40}
                with patch.object(h, 'merge_conflict', return_value=True):
                    self.assertIsNone(snapshot())
                self.assertEqual(snapshot(), head)
                goals['codex'] = 'stale (merge-base changed or unknown)'
                self.assertIsNone(snapshot())
                goals['codex'] = 'pass'
            st['prs'][self.key] = rec
            h.save(st)
            local['relation'] = 'ahead 1'
            resolve.return_value = info, {}
            info['mergeable'] = 'MERGEABLE'
            self.assertEqual(snapshot(), head)
            target = h.load()['prs'][self.key]['push_target']
            self.assertEqual({k: target[k] for k in ('dir', 'remote', 'branch', 'urls')},
                             dict(dir=os.path.realpath(self.root), remote='fork', branch='fix', urls='digest'))
            # a lookup that fails must not leave the earlier approval behind
            resolve.side_effect = h.Die('gh pr view failed')
            with self.assertRaises(h.Die):
                snapshot()
            for field in h.APPROVAL:
                self.assertNotIn(field, h.load()['prs'][self.key])
            resolve.side_effect = None
            self.assertEqual(snapshot(), head)
            def overlapping_lookup(key):
                resolve.side_effect = h.Die('newer lookup failed')
                with self.assertRaisesRegex(h.Die, 'newer lookup failed'):
                    snapshot()
                return info, {}

            resolve.side_effect = overlapping_lookup
            with self.assertRaisesRegex(h.Die, 'superseded'):
                snapshot()
            self.assertNotIn('push_head', h.load()['prs'][self.key])
            resolve.side_effect = None
            # the allow-listed target moved since add: that is not the claim being approved
            for field, value in (('remote', 'elsewhere'), ('dir', str(self.root / 'thread-writer-locks'))):
                saved, local[field] = local[field], value
                self.assertIsNone(snapshot())
                self.assertNotIn('push_target', h.load()['prs'][self.key])
                self.assertIn('run add again', info['errors'].pop())
                local[field] = saved
            self.assertEqual(snapshot(), head)
            local['dirty'] = True
            self.assertIsNone(snapshot())
            local['dirty'] = False
            goals['codex'] = 'stale'
            self.assertIsNone(snapshot())
            goals['codex'] = 'pass'
            info['errors'].append('PR is no longer a draft')
            self.assertIsNone(snapshot())
            info['errors'].clear()
            self.assertEqual(snapshot(), head)
            st = h.load()
            h.log_event(st['prs'][self.key], 'review changed')
            self.assertNotIn('push_head', st['prs'][self.key])

    def test_claude_snapshot_reports_changed_checkout(self):
        rec = dict(state='active', dir=str(self.root / 'old'), remote='fork', branch='other', url='url')
        local = dict(dir=str(self.root / 'old'), remote='fork', branch='other', relation='in-sync')
        info = dict(repo='owner/repo', local=local, head='b' * 40, mergeable='MERGEABLE', errors=[])
        key = 'owner/repo#2'
        with patch.multiple(h, HOST='claude', SESSION='claude', STATE_FILE=str(self.root / 'claude.json')), \
                patch.dict(os.environ, CLAUDE_PID=str(os.getpid())), \
                patch.object(h, 'resolve', return_value=(info, {})), \
                patch.object(h, 'goals', return_value=(dict(claude='pass', codex='pass'), None, None)):
            h.save(dict(session='claude', cron=None, prs={key: rec}))
            self.assertEqual(h.snapshot(Namespace(key=key))['pr']['errors'], [])
            local['dir'] = str(self.root / 'new')
            st = h.load()
            rewrite = dict(rewritten='c' * 40, rewritten_from='b' * 40)
            st['prs'][key].update(rewrite)
            h.save(st)
            self.assertIn('run add again', h.snapshot(Namespace(key=key))['pr']['errors'][0])
            # an in-sync replacement says nothing about the claimed checkout's rewrite
            after = h.load()['prs'][key]
            self.assertEqual({k: after.get(k) for k in rewrite}, rewrite)

    def test_fetch_base_skips_submodules(self):
        base = 'c' * 40
        with patch.object(h, 'matching_remotes', return_value=['upstream']), \
                patch.object(h, 'git', side_effect=[None, '']) as git:
            h.fetch_base(self.root, 'owner/repo', base)
        self.assertEqual(git.call_args.args[1], 'fetch')
        self.assertIn('--no-recurse-submodules', git.call_args.args)

    def test_status_unfetched_base(self):
        head, base = 'a' * 40, 'b' * 40
        review = dict(head=head, base='master', merge_base=base, result='pass')
        rec = dict(h.load()['prs'][self.key], remote='fork', reviews=dict(claude=review, codex=review))
        local = dict(dir=rec['dir'], remote='fork', branch='fix', dirty=False, relation='ahead 1', local_head=head)
        info = dict(head='c' * 40, base='master', local=local, mergeable='MERGEABLE', errors=[])
        pr = dict(baseRefOid='d' * 40, mergeable='MERGEABLE')
        with patch.object(h, 'resolve', return_value=(info, pr)), patch.object(h, 'git', return_value=None) as git, \
                patch.object(h, 'merge_conflict', return_value=True) as merge:
            goals = h.pr_data(self.key, rec, False, [])['goals']
            for kind in ('claude', 'codex', 'merge'):
                self.assertIn('base not fetched', goals[kind])
            merge.assert_not_called()
            git.return_value = base
            goals = h.pr_data(self.key, rec, False, [])['goals']
            self.assertEqual((goals['claude'], goals['codex'], goals['merge']), ('pass', 'pass', 'CONFLICT'))
            merge.assert_called_once_with(rec['dir'], pr['baseRefOid'], head)

    def test_status_ignores_unclaimed_checkout(self):
        head, base = 'a' * 40, 'b' * 40
        review = dict(head=head, base='master', merge_base=base, result='pass')
        rec = dict(h.load()['prs'][self.key], remote='fork', reviews=dict(claude=review, codex=review))
        local = dict(dir=str(self.root), remote='fork', branch='fix', dirty=False, relation='ahead 1', local_head=head)
        info = dict(head='c' * 40, base='master', local=local, mergeable='MERGEABLE', errors=[])
        pr = dict(baseRefOid=base, mergeable='MERGEABLE')
        with patch.object(h, 'resolve', return_value=(info, pr)), patch.object(h, 'git', return_value=base), \
                patch.object(h, 'merge_conflict', return_value=True) as merge:
            goals = h.pr_data(self.key, rec, False, [])['goals']
            self.assertEqual((goals['claude'], goals['codex'], goals['merge']), ('pass', 'pass', 'CONFLICT'))
            merge.reset_mock()
            local['dir'] = str(self.root / 'other')
            notes = []
            goals = h.pr_data(self.key, rec, False, notes)['goals']
            for kind in ('claude', 'codex'):
                self.assertTrue(goals[kind].startswith('stale'))
            self.assertEqual(goals['merge'], 'ok')
            merge.assert_not_called()
            self.assertEqual(len(notes), 1)
            self.assertIn('run add again', notes[0])

    def test_merge_check_leaves_repository_unchanged(self):
        repo = self.root / 'repo:"1"'  # needs quoting as an alternate object directory
        subprocess.run(['git', 'init', '-q', '-b', 'base', repo], check=True)
        def commit(name, text):
            (repo / name).write_text(text)
            h.git(repo, 'add', name)
            self.assertIsNotNone(h.git(repo, '-c', 'user.name=Test', '-c', 'user.email=test@example.org',
                                       'commit', '-qm', text))
            return h.git(repo, 'rev-parse', 'HEAD')
        root = commit('file', 'root')
        base = commit('file', 'base')
        heads = []
        for name in ('other', 'file'):
            self.assertIsNotNone(h.git(repo, 'checkout', '-q', '--detach', root))
            heads.append(commit(name, 'fix'))
        def objects():
            return sorted((repo / '.git/objects').rglob('*'))
        before = objects()
        real_run = subprocess.run
        stores = []
        def run(cmd, **kwargs):
            result = real_run(cmd, **kwargs)
            if 'merge-tree' in cmd:
                store = Path(kwargs['env']['GIT_OBJECT_DIRECTORY'])
                self.assertTrue(any(p.is_file() for p in store.rglob('*')))  # the merge wrote here
                stores.append(store)
            return result
        with patch.object(h.subprocess, 'run', side_effect=run):
            for scratch, root in ((os.environ['SHEPHERD_SCRATCH'], self.root / 'new/scratch'),
                                  ('', self.root / '.cache/shepherd')):
                with self.subTest(root=root), patch.dict(os.environ, HOME=str(self.root), SHEPHERD_SCRATCH=scratch):
                    self.assertFalse(root.exists())
                    stores.clear()
                    self.assertEqual([h.merge_conflict(str(repo), base, head) for head in heads], [False, True])
                    self.assertEqual([s.parent for s in stores], [root, root])
                    self.assertEqual(list(root.iterdir()), [])
        self.assertEqual(objects(), before)

    def test_merge_tree_errors_are_not_conflicts(self):
        with patch.object(h, 'git', return_value='objects'), patch.object(h.subprocess, 'run') as run:
            for code, conflict in ((0, False), (1, True)):
                run.return_value = subprocess.CompletedProcess([], code, '', '')
                self.assertIs(h.merge_conflict(str(self.root), 'base', 'head'), conflict)
            run.return_value = subprocess.CompletedProcess([], 128, '', 'fatal: unknown rev --write-tree')
            with self.assertRaisesRegex(h.Die, 'unknown rev'):
                h.merge_conflict(str(self.root), 'base', 'head')
        self.assertEqual(os.listdir(os.environ['SHEPHERD_SCRATCH']), [])

    def test_codex_reviews_need_the_full_head(self):
        args = Namespace(key=self.key, kind='codex', result='pass', head='a' * 40, base='master',
                         merge_base='b' * 40, note=None, review_id='review')
        st = h.load()
        pending = dict(review_id=args.review_id, head=args.head, base=args.base, merge_base=args.merge_base)
        st['prs'][self.key].update(state='active', pending_reviews=dict(codex=pending))
        h.save(st)
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(h.Die, 'full reviewed SHA'):
                h.cmd_record(Namespace(**dict(vars(args), head=args.head[:12])))
            h.cmd_record(args)
        self.assertEqual(h.load()['prs'][self.key]['reviews']['codex']['head'], 'a' * 40)
        rec = h.load()['prs'][self.key]
        rec['reviews']['codex']['head'] = 'a' * 10
        info = dict(head='a' * 40, base='master', local=dict(dir=str(self.root)))
        with patch.object(h, 'git', return_value='b' * 40):
            for legacy in (False, True):
                if legacy:
                    del rec['owner']
                goals, _, _ = h.goals(rec, info, dict(baseRefOid='b' * 40))
                self.assertTrue(goals['codex'].startswith('stale'))
            # the record's host decides, not the observer's
            goals, _, _ = h.goals(rec, info, dict(baseRefOid='b' * 40), 'claude')
            self.assertEqual(goals['codex'], 'pass')
            with patch.object(h, 'HOST', 'claude'):
                goals, _, _ = h.goals(rec, info, dict(baseRefOid='b' * 40), 'codex')
            self.assertTrue(goals['codex'].startswith('stale'))

    def review_checkout(self):
        head, base = 'a' * 40, 'b' * 40
        st = h.load()
        st['prs'][self.key].update(state='active', remote='fork', reviews={
            kind: dict(head=head, base='main', merge_base=base, result='pass') for kind in h.CODERS})
        h.save(st)
        local = dict(dir=str(self.root), remote='fork', branch='fix', checked_out=True, dirty=False,
                     relation='ahead 1', local_head=head)
        info = dict(repo='owner/repo', title='Title', local=local, head=base, base='main', errors=[],
                    mergeable='MERGEABLE')
        return info, head, base

    def test_record_matches_latest_review_once_per_kind(self):
        info, head, base = self.review_checkout()

        def review(kind):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                h.cmd_review(Namespace(key=self.key, kind=kind, head=head))
            return Namespace(**json.loads(out.getvalue()), result='pass', note=None)

        with patch.object(h, 'resolve', return_value=(info, dict(baseRefOid=base))), \
                patch.object(h, 'git', return_value=base), contextlib.redirect_stdout(io.StringIO()), \
                patch.object(h, 'run_review', return_value=('VERDICT: CLEAN', 'CLEAN')) as reviewer:
            first = review('codex')
            claude = review('claude')
            reviewer.return_value = ('VERDICT: ISSUES', 'ISSUES')
            latest = review('codex')
            latest.result = 'fail'
            for invalid in (first, Namespace(**dict(vars(latest), base='other'))):
                with self.assertRaisesRegex(h.Die, 'review ID'):
                    h.cmd_record(invalid)
            h.cmd_record(latest)
            h.cmd_record(claude)
            latest.result = 'pass'
            for delayed in (first, latest):
                with self.assertRaisesRegex(h.Die, 'review ID'):
                    h.cmd_record(delayed)
        reviews = h.load()['prs'][self.key]['reviews']
        self.assertEqual(reviews['codex']['result'], 'fail')
        self.assertEqual(reviews['claude']['result'], 'pass')

    def test_failed_repeat_review_withdraws_pass(self):
        info, head, base = self.review_checkout()
        args = Namespace(key=self.key, kind='codex', head=head)
        with patch.object(h, 'resolve', return_value=(info, dict(baseRefOid=base))), \
                patch.object(h, 'git', return_value=base), patch.object(h, 'merge_conflict', return_value=False), \
                patch.object(h, 'run_review', side_effect=h.Die('review failed')):
            self.assertEqual(h.snapshot(args)['record']['push_head'], head)
            reviews = h.load()['prs'][self.key]['reviews']
            for wrong in (base, head[:12]):
                with self.assertRaisesRegex(h.Die, 'current local head'):
                    h.cmd_review(Namespace(key=self.key, kind='codex', head=wrong))
                self.assertEqual(h.load()['prs'][self.key]['reviews'], reviews)
            with self.assertRaisesRegex(h.Die, 'review failed'):
                h.cmd_review(args)
            snap = h.snapshot(args)
        self.assertEqual(snap['goals']['claude'], 'pass')
        self.assertEqual(snap['goals']['codex'], 'todo')
        self.assertNotIn('push_head', snap['record'])

    def test_review_both_clients(self):
        directory = self.root / 'checkout'
        subprocess.run(['git', 'init', '-q', '-b', 'fix', directory], check=True)
        def commit(text, repo=directory):
            (repo / 'file').write_text(text)
            h.git(repo, 'add', 'file')
            self.assertIsNotNone(h.git(repo, '-c', 'user.name=Test', '-c', 'user.email=test@example.org',
                                       'commit', '-qm', text))
            return h.git(repo, 'rev-parse', 'HEAD')
        base = commit('base')
        upstream = self.root / 'upstream'
        subprocess.run(['git', 'clone', '-q', directory, upstream], check=True)
        advanced = commit('advanced', upstream)
        head = commit('fix')
        st = h.load()
        rec = st['prs'][self.key]
        rec.update(dir=str(directory), state='active', remote='fork', log=['earlier finding'])
        h.save(st)
        info = dict(repo='owner/repo', title="PR's title", head=head, base='main', errors=[], mergeable='MERGEABLE')
        args = Namespace(key=self.key, kind='claude', head=head)
        def resolve(_):
            local = h.local_state(dict(dir=str(directory), remote='fork', pushurls=['url']),
                                  dict(headRefName='fix', headRefOid=head))
            return dict(info, local=local), dict(baseRefOid=base)

        with patch.object(h, 'resolve', side_effect=resolve), \
                patch.dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ['PATH']):
            for kind in ('claude', 'codex'):
                args.kind = kind
                cli = self.root / kind
                cli.write_text('#!/bin/sh\necho "$@" > args\ncat > prompt\necho "VERDICT: CLEAN"\n')
                cli.chmod(0o700)
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    h.cmd_review(args)
                data = json.loads(out.getvalue())
                self.assertEqual((data['kind'], data['verdict']), (kind, 'CLEAN'))
                self.assertEqual((data['head'], data['base'], data['merge_base']), (head, 'main', base))
                prompt = (directory / 'prompt').read_text()
                self.assertIn(f'{base}..{head}', prompt)
                self.assertIn(info['title'], prompt)
                self.assertNotIn('earlier finding', prompt)
                flags = (directory / 'args').read_text()
                if kind == 'claude':
                    self.assertIn('--permission-mode plan', flags)
                    self.assertIn('--no-session-persistence', flags)
                else:
                    self.assertIn('--sandbox read-only', flags)
                    self.assertIn('--ephemeral', flags)
                self.assertNotIn('reviews', h.load()['prs'][self.key])
            with patch.object(h, 'run_review') as reviewer:
                (directory / 'file').write_text('dirty')
                with self.assertRaisesRegex(h.Die, 'clean checkout'):
                    h.cmd_review(args)
                (directory / 'file').write_text('fix')
                with self.assertRaisesRegex(h.Die, 'current local head'):
                    h.cmd_review(Namespace(key=self.key, kind='codex', head=base))
                reviewer.assert_not_called()
                def stop(*_):
                    st = h.load()
                    st['prs'][self.key]['state'] = 'stopped'
                    h.save(st)
                    return 'VERDICT: CLEAN', 'CLEAN'
                reviewer.side_effect = stop
                with self.assertRaisesRegex(h.Die, 'record changed'):
                    h.cmd_review(args)
                with self.assertRaisesRegex(h.Die, 'active claim'):
                    h.cmd_review(args)
                self.assertEqual(reviewer.call_count, 1)
            h.save(st)
            for changed in (dict(info, head=base), dict(info, base='new'), dict(info, errors=['no label'])):
                before, pr = resolve(self.key)
                after = dict(changed, local=before['local'])
                with patch.object(h, 'resolve', side_effect=[(before, pr), (after, pr)]), \
                        self.assertRaisesRegex(h.Die, 'PR or checkout changed'):
                    h.cmd_review(args)
            # the base advanced to an unfetched commit, leaving the merge-base alone
            self.assertIsNone(h.git(directory, 'cat-file', '-e', advanced))
            self.assertIsNotNone(h.git(directory, 'remote', 'add', 'upstream', str(upstream)))
            before, pr = resolve(self.key)
            with patch.object(h, 'resolve', side_effect=[(before, pr), (before, dict(baseRefOid=advanced))]), \
                    patch.object(h, 'matching_remotes', return_value=['upstream']), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                h.cmd_review(args)
            self.assertEqual(json.loads(out.getvalue())['merge_base'], base)
            with patch.object(h, 'resolve', side_effect=[(before, pr), (before, dict(baseRefOid=head))]), \
                    self.assertRaisesRegex(h.Die, 'merge-base changed'):
                h.cmd_review(args)
            cli.write_text('#!/bin/sh\necho dirty > file\necho "VERDICT: CLEAN"\n')
            with self.assertRaisesRegex(h.Die, 'checkout changed'):
                h.cmd_review(args)

    def test_review_errors(self):
        cli = self.root / 'claude'
        def run(script):
            cli.write_text('#!/bin/sh\n' + script)
            cli.chmod(0o700)
            return h.run_review('claude', self.root, 'Title', 'a' * 40, 'b' * 40)
        with patch.dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ['PATH']):
            self.assertEqual(run('echo "file:42 High actionable"\necho "VERDICT: ISSUES"\n'),
                             ('file:42 High actionable\nVERDICT: ISSUES', 'ISSUES'))
            with self.assertRaisesRegex(h.Die, 'missing final verdict'):
                run('echo "VERDICT: CLEAN"\necho "Could not read commits"\n')
            with self.assertRaisesRegex(h.Die, 'exited 1: failed'):
                run('echo "VERDICT: CLEAN"\necho failed >&2\nexit 1\n')
            # a timeout must also kill what a launcher started
            with patch.object(h, 'REVIEW_TIMEOUT', 2), self.assertRaisesRegex(h.Die, 'timed out'):
                run('sleep 120 &\necho $! > child\nwait\n')
        self.assert_exits(int((self.root / 'child').read_text()))
        cli.unlink()
        with patch.dict(os.environ, PATH=str(self.root)), self.assertRaisesRegex(h.Die, 'could not start'):
            h.run_review('claude', self.root, 'Title', 'a' * 40, 'b' * 40)

    def assert_exits(self, pid):
        def exited():
            try:
                return h.proc_stat(pid)[0] == 'Z'
            except (FileNotFoundError, ProcessLookupError):
                return True
        for _ in range(100):
            if exited():
                break
            time.sleep(.01)
        self.assertTrue(exited())

    def test_terminated_review_kills_reviewer(self):
        cli, child = self.root / 'claude', self.root / 'child'
        cli.write_text('#!/bin/sh\nsleep 120 &\necho $! > child\nwait\n')
        cli.chmod(0o700)
        env = dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ['PATH'],
                   PYTHONPATH=str(Path(h.__file__).resolve().parent))
        # the signal may be ignored where the tests run
        script = ('import signal, sys, shepherd as h; signal.signal(int(sys.argv[1]), signal.SIG_DFL); '
                  'h.run_review("claude", ".", "Title", "a", "b")')
        for sig in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(sig=sig):
                child.write_text('')
                with subprocess.Popen([sys.executable, '-c', script, str(int(sig))], cwd=self.root, env=env) as helper:
                    try:
                        for _ in range(1000):
                            if child.read_text().endswith('\n'):
                                break
                            time.sleep(.01)
                        pid = int(child.read_text())
                        helper.send_signal(sig)
                        self.assertEqual(helper.wait(10), 128 + sig)
                    finally:
                        helper.kill()
                self.assert_exits(pid)

    def test_ignored_signal_stays_ignored(self):
        previous = signal.signal(signal.SIGHUP, signal.SIG_IGN)
        try:
            with h.exit_on_signals(signal.SIGHUP):
                self.assertEqual(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)
        finally:
            signal.signal(signal.SIGHUP, previous)

    def test_snapshot_retries_changed_review(self):
        st = h.load()
        st['prs'][self.key]['reviews'] = {'codex': {'result': 'pass'}}
        h.save(st)
        def resolve(_):
            st = h.load()
            st['prs'][self.key]['reviews']['codex']['result'] = 'fail'
            h.save(st)
            return dict(local=None, mergeable='MERGEABLE', head='abc'), {}
        def goals(rec, *_):
            return {'all_pass': rec['reviews']['codex']['result'] == 'pass'}, None, None
        with patch.object(h, 'resolve', side_effect=resolve) as lookup, patch.object(h, 'goals', goals), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            h.cmd_snapshot(Namespace(key=self.key))
        self.assertEqual(lookup.call_count, 2)
        self.assertFalse(json.loads(output.getvalue())['goals']['all_pass'])
        self.assertFalse(h.load()['prs'][self.key]['last_goals']['all_pass'])

    def test_codex_display_directory(self):
        cwd = os.path.join(os.path.expanduser('~'), 'my project')
        st = dict(h.load(), cwd=cwd, label=None)
        self.assertEqual(h.session_label(self.sid, st), '~/my project')
        where = h.session_where(self.sid, st, True)
        self.assertEqual(where['cwd'], '~/my project')
        self.assertIn(cwd, where['resume'])
        class Python38Str(str):
            removeprefix = None
        self.assertEqual(h.session_where(Python38Str(self.sid), st, True), where)

    def test_inherited_ids_need_an_explicit_host(self):
        env = dict(os.environ, CLAUDE_CODE_SESSION_ID='outer', CODEX_THREAD_ID='inner', HOME=str(self.root))
        env.pop('SHEPHERD_HOST', None)
        run = subprocess.run([sys.executable, h.__file__, 'list'], env=env, capture_output=True, text=True)
        self.assertEqual(run.returncode, 1)
        self.assertIn('SHEPHERD_HOST', json.loads(run.stdout)['error'])
        self.assertEqual(list(self.root.glob('.claude/shepherd/*.json')), [])

    def test_timer_lifecycle(self):
        active = True  # migrate an existing checkout-based timer
        calls = []
        home = self.root / 'home'
        home.symlink_to(self.root, target_is_directory=True)
        installed = home / 'installed.py'
        installed.touch()

        def loop(action, delivery_id=None):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                h.cmd_loop(Namespace(action=action, delivery_id=delivery_id))
            if action == 'ack':
                return json.loads(output.getvalue())['accepted']
            if action == 'ensure':
                return json.loads(output.getvalue())['cron']

        def system(argv, **kwargs):
            nonlocal active
            with open(h.LOCK_FILE) as f:
                h.fcntl.flock(f, h.fcntl.LOCK_EX | h.fcntl.LOCK_NB)
            calls.append(argv)
            if argv[0] == 'systemd-run':
                active = True
            elif 'is-failed' in argv:
                return subprocess.CompletedProcess(argv, 1)
            elif 'stop' in argv:
                if argv[-1].endswith('.service'):
                    self.assertFalse(active)
                    return subprocess.CompletedProcess(argv, 5)
                active = False
                return subprocess.CompletedProcess(argv, 0)
            elif 'queue' in argv:
                self.assertEqual(kwargs['env']['PATH'], h.TIMER_PATH)
            return subprocess.CompletedProcess(argv, 0 if active else 3)

        with patch.object(h.subprocess, 'run', side_effect=system), patch.object(h, 'TIMER_HELPER', str(installed)), \
                contextlib.redirect_stdout(io.StringIO()):
            linked = home / 'linked.py'
            linked.symlink_to(installed)
            with patch.object(h, 'TIMER_HELPER', str(linked)), self.assertRaises(h.Die):
                loop('ensure')
            self.assertTrue(active)
            loop('ensure')
            with patch.dict(os.environ, PATH=str(self.root)):
                loop('ensure')
            self.assertIn(['systemctl', '--user', 'stop', 'shepherd-codex-test.service'], calls)
            self.assertEqual(sum(cmd[0] == 'systemd-run' for cmd in calls), 1)
            self.assertIn(str(installed), next(cmd for cmd in calls if cmd[0] == 'systemd-run'))
            self.assertIn('--setenv=PATH=' + h.load()['cron']['path'],
                          next(cmd for cmd in calls if cmd[0] == 'systemd-run'))
            self.assertEqual(h.load()['cron']['id'], 'shepherd-codex-test.timer')
            with patch.object(h.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)):
                with self.assertRaisesRegex(h.Die, 'last timer service failed'):
                    loop('ensure')
            for error in (FileNotFoundError('missing codex'), subprocess.CalledProcessError(1, 'codex')):
                with patch.object(h.subprocess, 'run', side_effect=error), self.assertRaises(h.Die):
                    loop('fire')
                self.assertNotIn('pending', h.load()['cron'])
                self.assertNotIn('retry_delay', h.load()['cron'])
            with patch.object(h.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)):
                self.assertEqual(loop('ensure')['error'], h.load()['cron']['error'])
            loop('fire')
            delivery = h.load()['cron']['delivery_id']
            message = [h.TIMER_CODEX, 'queue', '--thread', 'test', '--message', '$shepherd tick ' + delivery]
            self.assertEqual(calls[-1], message)
            loop('fire')
            self.assertEqual(sum(cmd[0] == h.TIMER_CODEX for cmd in calls), 1)
            queued = h.load()['cron']['pending']
            with patch.object(h.time, 'time', return_value=queued + 3539):
                loop('fire')
            self.assertEqual(sum(cmd[0] == h.TIMER_CODEX for cmd in calls), 1)
            with patch.object(h.time, 'time', return_value=queued + 3540), \
                    patch.object(h.subprocess, 'run', side_effect=subprocess.TimeoutExpired('codex', 60)), \
                    self.assertRaises(h.Die):
                loop('fire')
            self.assertEqual(h.load()['cron']['retry_delay'], 7200)
            with patch.object(h.time, 'time', return_value=queued + 3540 + 7139):
                loop('fire')
            with patch.object(h.time, 'time', return_value=queued + 3540 + 7140):
                loop('fire')
            self.assertEqual(sum(cmd[0] == h.TIMER_CODEX for cmd in calls), 2)
            self.assertEqual(calls[-1], message)
            st = h.load()
            del st['cron']['helper']
            h.save(st)
            loop('ensure')
            self.assertTrue(loop('ack', delivery))
            reset = ['systemctl', '--user', 'reset-failed', 'shepherd-codex-test.service']
            self.assertEqual(calls[-1], reset)
            self.assertFalse(loop('ack', delivery))
            self.assertEqual(calls.count(reset), 1)
            loop('fire')
            self.assertEqual(sum(cmd[0] == h.TIMER_CODEX for cmd in calls), 3)
            next_delivery = h.load()['cron']['delivery_id']
            self.assertNotEqual(next_delivery, delivery)
            self.assertFalse(loop('ack', delivery))
            self.assertTrue(loop('ack', next_delivery))
            self.stop_owner()
            loop('fire')
            self.assertFalse(active)
            self.assertIsNone(h.load()['cron'])

    def test_failed_retry_keeps_delivery_backoff(self):
        fire = Namespace(action='fire', delivery_id=None)
        with patch.object(h.subprocess, 'run', side_effect=subprocess.TimeoutExpired('codex', 60)), \
                self.assertRaises(h.Die):
            h.cmd_loop(fire)
        cron = h.load()['cron']
        retry = cron['pending'] + 3600
        with patch.object(h.time, 'time', return_value=retry), \
                patch.object(h.subprocess, 'run', side_effect=subprocess.CalledProcessError(1, 'codex')), \
                self.assertRaises(h.Die):
            h.cmd_loop(fire)
        after = h.load()['cron']
        self.assertEqual(after['delivery_id'], cron['delivery_id'])
        self.assertEqual((after['pending'], after['retry_delay']), (retry, 7200))
        with patch.object(h.time, 'time', return_value=retry + 1800), patch.object(h.subprocess, 'run') as queue:
            h.cmd_loop(fire)
            queue.assert_not_called()

    def test_ack_during_queue(self):
        def queue(argv, **kwargs):
            with open(h.LOCK_FILE) as f:
                h.fcntl.flock(f, h.fcntl.LOCK_EX | h.fcntl.LOCK_NB)
            if argv[0] == 'systemctl':
                raise subprocess.TimeoutExpired('systemctl', 60)  # must not undo the acknowledgement
            delivery = h.load()['cron']['delivery_id']
            h.cmd_loop(Namespace(action='ack', delivery_id=delivery))
            raise subprocess.TimeoutExpired('codex', 60)

        with patch.object(h.subprocess, 'run', side_effect=queue), contextlib.redirect_stdout(io.StringIO()):
            h.cmd_loop(Namespace(action='fire', delivery_id=None))
        cron = h.load()['cron']
        self.assertNotIn('pending', cron)
        self.assertNotIn('error', cron)
        self.assertEqual((cron['path'], cron['codex']), (h.TIMER_PATH, h.TIMER_CODEX))

    def test_dashboard_timer_health(self):
        st = h.load()
        st['cron'] = {'id': 'shepherd-codex-test.timer'}
        h.save(st)
        for codes, expected, saved, reported in (
                ([0, 1], True, 'queue failed', 'queue failed'),
                ([0, 0], True, None, 'last timer service failed'),
                ([0, 2], True, None, 'could not verify last timer service result'),
                ([3], False, None, None), ([1], None, None, None)):
            st['cron']['error'] = saved
            h.save(st)
            with patch.object(h.subprocess, 'run', side_effect=[subprocess.CompletedProcess([], rc)
                                                                for rc in codes]) as system, \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                h.status_all(Namespace(json=True, cached=True, stale=False, done=False))
            for call in system.call_args_list:
                self.assertEqual(call.kwargs['env']['XDG_RUNTIME_DIR'],
                                 os.environ.get('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}'))
            self.assertIn(st['cron']['id'], system.call_args_list[0].args[0])
            data = json.loads(output.getvalue())
            self.assertEqual(data['prs'][0]['delivery_error'], reported)
            self.assertIs(data['prs'][0]['loop'], expected)
            self.assertEqual(any('no working loop' in note for note in data['notes']), expected is False)

    def test_dead_session_with_active_timer(self):
        st = h.load()
        st['cron'] = {'id': 'recorded'}
        h.save(st)
        self.stop_owner()
        with patch.object(h, 'timer_status', return_value=(True, None)), contextlib.redirect_stdout(io.StringIO()) as out:
            h.status_all(Namespace(json=True, cached=True, stale=True, done=False))
        row, = json.loads(out.getvalue())['prs']
        self.assertIs(row['loop'], True)
        self.assertIs(row['live'], False)

    def test_timer_checks_are_bounded(self):
        st = h.load()
        st['cron'] = {'id': 'recorded'}
        h.save(st)
        other = dict(h.load(), session='codex-second')
        other['prs'] = {'owner/repo#2': other['prs'][self.key]}
        (self.root / 'codex-second.json').write_text(json.dumps(other))
        def slow(_):
            time.sleep(1.1)
            return True, None
        with patch.object(h, 'TIMER_BUDGET', 1), patch.object(h, 'timer_status', side_effect=slow) as check, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            h.status_all(Namespace(json=True, cached=True, stale=True, done=True))
        check.assert_called_once_with(self.sid)
        self.assertEqual([p['loop'] for p in json.loads(out.getvalue())['prs']], [True, None])

    def test_slow_lookup_does_not_spend_timer_budget(self):
        st = h.load()
        st['cron'] = {'id': 'recorded'}
        h.save(st)
        other = dict(st, session='codex-second', prs={'owner/repo#2': st['prs'][self.key]})
        with patch.object(h, 'all_sessions', return_value=[(self.sid, st), (other['session'], other)]), \
                patch.object(h.time, 'monotonic', return_value=0) as clock, \
                patch.object(h, 'timer_status', return_value=(True, None)), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            def slow_lookup(key):
                clock.return_value += h.TIMER_BUDGET + 1
                raise h.Die('lookup timed out')
            with patch.object(h, 'resolve', side_effect=slow_lookup) as lookup:
                h.status_all(Namespace(json=True, cached=False, stale=False, done=False))
        self.assertEqual(lookup.call_count, 2)
        self.assertEqual([p['loop'] for p in json.loads(out.getvalue())['prs']], [True, True])

    def test_removed_claim_supersedes_older_done(self):
        st = h.load()
        st['prs'][self.key].update(state='done', updated=100)
        h.save(st)
        def shown(as_json=True):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                h.status_all(Namespace(json=as_json, cached=True, stale=True, done=True))
            return self.key in out.getvalue()
        later = self.root / 'later.json'
        # only work after the result counts, not when the claim was removed
        for worked, expected in ((200, False), (50, True)):
            other = dict(session='later', prs={})
            h.remember_claim(other, self.key.upper(), dict(dir='dir', branch='fix', updated=worked))
            later.write_text(json.dumps(other))
            self.assertIs(shown(), expected)
            self.assertTrue(shown(as_json=False))
        for claims in (None, 1, [None], [{}], [{'key': self.key}]):
            later.write_text(json.dumps(dict(prs={}, released_claims=claims)))
            self.assertTrue(shown())

    def test_removed_claim_supersedes_unverified_claim(self):
        st = h.load()
        other = dict(session='later', prs={})
        h.remember_claim(other, self.key.upper(), dict(updated=200))
        (self.root / 'later.json').write_text(json.dumps(other))
        args = Namespace(json=True, cached=True, stale=True, done=True)
        for state in ('active', 'blocked'):
            for updated, live, shown in ((100, None, False), (100, True, True), (300, None, True)):
                st['prs'][self.key].update(state=state, updated=updated)
                h.save(st)
                with patch.object(h, 'claim_live', return_value=live), contextlib.redirect_stdout(io.StringIO()) as out:
                    h.status_all(args)
                data = json.loads(out.getvalue())
                self.assertEqual(bool(data['prs']), shown)
                self.assertEqual(any('session owner' in note for note in data['notes']), shown and live is None)

    def test_unverified_status(self):
        st = h.load()
        st['cron'] = {'id': 'recorded'}
        for state in h.STATES:
            st['prs'][self.key]['state'] = state
            h.save(st)
            args = Namespace(json=True, cached=True, stale=True, done=True)
            with patch.object(h, 'claim_live', return_value=None), contextlib.redirect_stdout(io.StringIO()) as output:
                h.status_all(args)
                data = json.loads(output.getvalue())
                self.assertIsNone(data['prs'][0]['loop'])
                self.assertEqual(any('session owner' in note for note in data['notes']), state in ('active', 'blocked'))
                args.json = False
                h.status_all(args)
                self.assertNotIn('no loop', output.getvalue())

    def test_base_target(self):
        pr = dict(headRefOid='a' * 40, baseRefName='main')
        base = dict(pr, baseRefOid='b' * 40, baseRef={'target': {'oid': 'c' * 40}}, timelineItems={'nodes': []})
        errors = []
        rc = 0
        def graphql(argv, **kw):
            self.assertIn('baseRef { target { oid } }', ' '.join(argv))
            data = dict(data={'repository': {'pullRequest': base}})
            return subprocess.CompletedProcess(argv, rc, json.dumps(dict(data, errors=errors)))
        with patch.object(h, 'gh_json', return_value=pr), patch.object(h.subprocess, 'run', side_effect=graphql):
            self.assertEqual(h.pr_view('owner/repo', 1)['baseRefOid'], 'c' * 40)
            base['baseRef'] = None
            self.assertIsNone(h.pr_view('owner/repo', 1)['baseRefOid'])
            for rc, errors in ((1, []), (0, [{'message': 'lookup failed'}])):
                with self.assertRaisesRegex(h.Die, 'retry'):
                    h.pr_view('owner/repo', 1)

    def test_removed_and_legacy_claims(self):
        gate = runpy.run_path(str(Path(h.__file__).parent / 'push-gate' / 'claude-push-gate'))
        claim = gate['check_claims']
        args = (self.root, 'other-session', self.key, str(self.root), 'fix')
        broken = self.root / 'broken.json'
        for released in (None, [None], [{}], [{'key': 1}]):
            broken.write_text(json.dumps({'prs': {}, 'released_claims': released}))
            with self.assertRaisesRegex(gate['Deny'], 'session broken has .*unreadable released claim'):
                claim(*args, 51)
            claim(*args, broken.stat().st_ctime + 2)
        broken.write_text(json.dumps({'prs': {self.key: []}}))
        with self.assertRaisesRegex(gate['Deny'], 'unreadable claim'):
            claim(*args, 51)
        broken.write_text(json.dumps({'prs': {'unrelated/pr#2': []}}))
        os.utime(self.statefile, (50, 50))
        claim(*args, 51)
        with self.assertRaises(gate['Deny']):
            claim(*args, 49)
        st = h.load()
        rec = st['prs'][self.key]
        rec['state'] = 'done'
        h.save(st)
        claim(*args, 49)
        rec['updated'] = 50
        h.save(st)
        with self.assertRaises(gate['Deny']):
            claim(*args, 49)
        with contextlib.redirect_stdout(io.StringIO()):
            h.cmd_remove(Namespace(key=self.key))
        released = h.load()['released_claims'][0]['updated']
        with self.assertRaises(gate['Deny']):
            claim(*args, released - 1)
        claim(*args, released + 1)

    def test_codex_object_lookup(self):
        hook = Path(h.__file__).parent / 'push-gate' / 'claude-push-gate'
        lookup = 'git show a533a391:Shepherd/push-gate/claude-push-gate'
        for event in ('PreToolUse', 'PermissionRequest'):
            for command, allowed in ((lookup, True), (lookup.replace('show', 'cat-file -p'), True),
                                     (lookup + ' && git push', False),
                                     ('git show --output=push HEAD:file', False)):
                data = dict(hook_event_name=event, tool_name='Bash', tool_input={'command': command})
                result = subprocess.run([hook, '--codex', event], input=json.dumps(data), cwd=self.root,
                                        text=True, capture_output=True, check=True)
                if allowed:
                    self.assertEqual(result.stdout, '')
                else:
                    output = json.loads(result.stdout)['hookSpecificOutput']
                    decision = output.get('permissionDecision') or output['decision']['behavior']
                    self.assertEqual(decision, 'deny')

    def test_gate_value_errors(self):
        main = runpy.run_path(str(Path(h.__file__).parent / 'push-gate' / 'claude-push-gate'))['main']
        command = json.dumps(dict(tool_name='Bash', tool_input={'command': 'git push'}))
        def fail(*_):
            raise ValueError('invalid value')
        for failing, reason in [('suspicious', 'internal error'), ('parse_push', 'standalone'),
                                ('check_allowed', 'internal error')]:
            mocks = dict(suspicious=lambda *_: True, parse_push=lambda *_: ('dir', 'remote', [], []),
                         load_allow=lambda: [], check_allowed=fail)
            mocks[failing] = fail
            with patch.dict(main.__globals__, mocks), patch.object(sys, 'stdin', io.StringIO(command)), \
                    contextlib.redirect_stdout(io.StringIO()) as output, self.assertRaises(SystemExit):
                main()
            self.assertIn(reason, json.loads(output.getvalue())['hookSpecificOutput']['permissionDecisionReason'])

    def test_rewrite_baseline_only_required_for_non_fast_forward(self):
        check = runpy.run_path(str(Path(h.__file__).parent / 'push-gate' / 'claude-push-gate'))['check_shepherd']
        directory = os.path.realpath(self.root)
        previous, head, old = (letter * 40 for letter in 'abc')
        opts = ['--no-follow-tags', '--force-with-lease=refs/heads/fix:' + previous]
        specs = [head + ':refs/heads/fix']
        cmd = ' '.join(['git', '-C', directory, 'push', *opts, '--', 'fork', *specs])
        st = h.load()
        rec = st['prs'][self.key]
        rec.update(state='active', remote='fork', push_head=head, last_head=previous, rewritten_from=old,
                   reviews={k: dict(result='pass', head=head) for k in ('claude', 'codex')},
                   push_target=dict(dir=directory, remote='fork', branch='fix', at=time.time(),
                                    urls=hashlib.sha256(b'url').hexdigest()))
        state = self.root / '.claude' / 'shepherd' / self.statefile.name
        state.parent.mkdir(parents=True)
        replies = {'remote': 'url', 'symbolic-ref': 'refs/heads/fix', 'rev-parse': head, 'merge-base': ''}
        args = ({'session_id': 'test'}, cmd, directory, 'fork', specs, opts)
        with patch.dict(os.environ, HOME=directory), \
                patch.dict(check.__globals__, git=lambda _, command, *args: replies[command],
                           check_hooks=lambda _: None):
            alias = self.root / 'linked'
            alias.symlink_to(directory, target_is_directory=True)
            with self.assertRaisesRegex(check.__globals__['Deny'], 'resolved checkout path') as denial:
                check(args[0], cmd.replace(directory, str(alias)), *args[2:])
            self.assertIn(directory, str(denial.exception))
            other = dict(rec, owner=dict(rec['owner'], start='0'))
            st['prs'] = {'owner/repo#2': other, self.key: rec}
            state.write_text(json.dumps(st))
            check(*args)
            other['owner'] = rec['owner']
            state.write_text(json.dumps(st))
            with self.assertRaisesRegex(check.__globals__['Deny'], 'multiple Shepherd claims'):
                check(*args)
            del st['prs']['owner/repo#2']
            state.write_text(json.dumps(st))
            check(*args)
            replies['merge-base'] = None
            with self.assertRaisesRegex(check.__globals__['Deny'], 'non-fast-forward'):
                check(*args)
            rec['rewritten_from'] = previous
            state.write_text(json.dumps(st))
            check(*args)
            rec['owner']['namespace'] = 'other PID namespace'
            state.write_text(json.dumps(st))
            with self.assertRaisesRegex(check.__globals__['Deny'], 'PID namespace'):
                check(*args)
            rec['owner']['namespace'] = os.readlink('/proc/self/ns/pid')
            self.stop_owner()
            state.write_text(json.dumps(st))
            with self.assertRaisesRegex(check.__globals__['Deny'], 'Codex client'):
                check(*args)

    def test_default_hook_paths(self):
        gate = runpy.run_path(str(Path(h.__file__).parent / 'push-gate' / 'claude-push-gate'))
        check = gate['check_hooks']
        hooks = self.root / 'hooks'
        hooks.mkdir()
        def repo_config(_, command, *args):
            return str(self.root) if command == 'rev-parse' else None
        with patch.dict(check.__globals__, git=repo_config):
            check(str(self.root))
            for name in ('pre-push', 'reference-transaction'):
                hook = hooks / name
                hook.symlink_to(self.root / 'inert')
                with self.assertRaises(gate['Deny']):
                    check(str(self.root))
                hook.unlink()
        with patch.dict(os.environ, GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_CONFIG_COUNT='1', GIT_CONFIG_KEY_0='hook.example.event',
                        GIT_CONFIG_VALUE_0='reference-transaction'), self.assertRaisesRegex(gate['Deny'], 'configured hook'):
            check(str(self.root))


if __name__ == '__main__':
    unittest.main()

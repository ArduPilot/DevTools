"""Cross-host ownership and status regressions. Uses only temporary local state."""
import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from argparse import Namespace
from unittest.mock import patch

import shepherd as h


class HostTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.sid = 'codex-test'
        self.statefile = self.root / (self.sid + '.json')
        settings = patch.multiple(h, STATE_DIR=tmp.name, LOCK_FILE=str(self.root / '.lock'),
                                  STATE_FILE=str(self.statefile), HOST='codex', SESSION=self.sid,
                                  CODEX_HOME=tmp.name, CODEX_ID='test')
        settings.start()
        self.addCleanup(settings.stop)
        self.key = 'owner/repo#1'
        rec = {'state': 'blocked', 'branch': 'fix', 'dir': tmp.name, 'url': 'https://github.com/' + self.key}
        h.save({'session': self.sid, 'prs': {self.key: rec}, 'cron': None})
        locks = self.root / 'thread-writer-locks'
        locks.mkdir()
        self.writer = (locks / 'test.lock').open('w')
        self.addCleanup(self.writer.close)
        fcntl.flock(self.writer, fcntl.LOCK_EX)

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
            self.writer.close()
            self.assertFalse(h.other_shepherds(self.key))

    def test_only_clean_reviewed_snapshot_enables_push(self):
        st = h.load()
        rec = st['prs'][self.key]
        rec['state'] = 'active'
        h.save(st)
        head = 'a' * 40
        local = dict(dir=str(self.root), branch='fix', checked_out=True, dirty=False,
                     relation='ahead 1', local_head=head)
        info = dict(local=local, head='b' * 40, errors=[])
        goals = dict(claude='pass', codex='pass')

        def snapshot():
            h.cmd_snapshot(Namespace(key=self.key))
            return h.load()['prs'][self.key].get('push_head')

        with patch.object(h, 'resolve', return_value=(info, {})), \
                patch.object(h, 'goals', return_value=(goals, None, None)), \
                patch.object(h, 'lock', return_value=None), contextlib.redirect_stdout(io.StringIO()):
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

    def test_timer_lifecycle(self):
        active = False
        calls = []

        def system(argv, **kwargs):
            nonlocal active
            calls.append(argv)
            if argv[0] == 'systemd-run':
                active = True
            elif 'stop' in argv:
                active = False
            return subprocess.CompletedProcess(argv, 0 if active else 3)

        with patch.object(h.subprocess, 'run', side_effect=system), contextlib.redirect_stdout(io.StringIO()):
            for _ in range(2):
                h.cmd_loop(Namespace(action='ensure'))
            self.assertEqual(sum(cmd[0] == 'systemd-run' for cmd in calls), 1)
            self.assertEqual(h.load()['cron']['id'], 'shepherd-codex-test.timer')
            h.cmd_loop(Namespace(action='fire'))
            self.assertEqual(calls[-1], ['codex', 'queue', '--thread', 'test', '--message', '$shepherd tick'])
            self.writer.close()
            h.cmd_loop(Namespace(action='fire'))
            self.assertFalse(active)
            self.assertIsNone(h.load()['cron'])


if __name__ == '__main__':
    unittest.main()

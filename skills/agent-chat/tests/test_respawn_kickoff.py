"""respawn.sh: any kickoff text must survive, the session must come back in the
account (CLAUDE_CONFIG_DIR) it ran in, any mistake must leave it running.

The real respawn.sh and watcher run end to end against stubs: a fake agent-chat,
a fake `claude` that records its arguments, a private tmux server, and a fake
osascript that hands the typed line to a real zsh on Enter. No real session,
iTerm window or claude binary is touched.

Run: python3 -m unittest discover -s skills/agent-chat/tests -v
"""
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import time
import unittest

SCRIPTS = Path(__file__).resolve().parents[3]/'skills/respawn/scripts'
SID = '01a16db1-81c3-7cd1-8f70-f5e8af3ee33a'
JOB = 'f7e9d242'
MESSAGES = {
    'apostrophe': "it's Bob's turn",
    'double quote': 'a 5" screen, say "hi"',
    'backtick': 'run `echo EXECUTED` now',
    'dollar': 'cost $5 in $HOME $(echo EXECUTED)',
    'backslash': 'C:\\new\\table \\n end\\',
    'exclamation': 'wow!! !x !$',
    'newline and tab': "line 1\nit's line 2\n\tindented",
    'leading dash': '--resume it',
    'cyrillic': "Привет, 'мир' \"и\" ёжик",
    'long': "it's long " * 2000,
}
ALL = '\n'.join(MESSAGES.values())

# pids that cannot exist, so no stray signal can hit a real process
FAKE_AC = r'''#!/usr/bin/env python3
import os, pathlib, sys
state = pathlib.Path(os.environ['STATE']).read_text().strip()
backend, sid = os.environ['BACKEND'], os.environ['TEST_SID']
cmd, *args = sys.argv[1:]
old, new = '99999991 100', '99999992 200'
def out(s): print(s); sys.exit(0)
if cmd == 'whereami': out(f"claude {sid} {backend} {os.environ['ADDR']} test")
if cmd == '_process-token' and state == 'old' and args[0] == '99999991': out('100')
if cmd == '_session-proof' and state in ('old', 'new'): out(f"/dev/mock {old if state == 'old' else new} 99999993 90")
if cmd == '_shell-proof': sys.exit(0 if state == 'shell' else 1)
if cmd == '_cc-holder' and state in ('old', 'new'):
    out(f"{old if state == 'old' else new} bg f7e9d242 idle {os.environ['TEST_CWD']}")
if cmd == '_launch-cmd': out("claude --model 'x y'")
sys.exit(0 if cmd in ('_screen', '_job-flags') else 1)
'''
FAKE_CLAUDE = r'''#!/usr/bin/env python3
import json, os, pathlib, sys
home = pathlib.Path(os.environ['HOME']); state = pathlib.Path(os.environ['STATE'])
root = pathlib.Path(os.environ.get('CLAUDE_CONFIG_DIR') or home/'.claude')     # like the real CLI
if sys.argv[1:2] == ['stop']:
    if not (root/'jobs/f7e9d242/state.json').exists(): sys.exit('No job matching f7e9d242')
    state.write_text('shell')
    with open(root/'daemon.log', 'a') as f: f.write('bg settled f7e9d242 (killed)\n')
else:
    (home/'argv.json').write_text(json.dumps(sys.argv[1:]))
    (home/'env.json').write_text(json.dumps(dict(os.environ)))
    (root/'sessions/99999992.json').write_text('{}')
    state.write_text('new')
'''
OLD_CLI = '#!/bin/sh\nread -r line\necho "$line" > "$HOME/quit"\necho shell > "$STATE"\n'
FAKE_OSASCRIPT = r'''#!/usr/bin/env python3
import os, pathlib, subprocess, sys
home = pathlib.Path(os.environ['HOME']); state = pathlib.Path(os.environ['STATE']); line = home/'line'
if sys.argv[3] != '\r':
    line.write_text(sys.argv[3])
    with open(home/'typed', 'a') as f: f.write(sys.argv[3] + '\n')
elif line.read_text() == '/exit': state.write_text('shell')
else:
    env = dict(os.environ); env.pop('CLAUDE_CONFIG_DIR', None)      # a pane has its own environment
    if os.environ['PANE_CONFIG']: env['CLAUDE_CONFIG_DIR'] = os.environ['PANE_CONFIG']
    subprocess.run([os.environ['PANE_SHELL'], '-c', line.read_text()], env=env)
print('ok')
'''


class Fixture(unittest.TestCase):
    backend = 'bg'
    account = 'a'

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='respawn kickoff ')   # a space in every path
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.state = self.home/'state'; self.state.write_text('old')
        self.roots = {'a': self.home/'.claude', 'b': self.home/'.claude-b'}
        for root in self.roots.values():
            (root/'sessions').mkdir(parents=True); (root/'jobs').mkdir(); (root/'daemon.log').touch()
        self.root = self.roots[self.account]
        self.record = self.root/'sessions/99999991.json'
        self.record.write_text(json.dumps({'pid': 99999991, 'sessionId': SID, 'jobId': JOB}))
        self.job = self.root/'jobs'/JOB/'state.json'
        self.job.parent.mkdir(); self.job.write_text(json.dumps({'sessionId': SID}))
        self.log = self.home/'.claude/respawn/respawn.log'
        self.scripts = self.home/'skills/respawn/scripts'
        shutil.copytree(SCRIPTS, self.scripts)
        self.bin = self.home/'bin'; self.bin.mkdir()
        self.tool(self.home/'skills/agent-chat/scripts/agent-chat', FAKE_AC)
        self.tool(self.home/'skills/session-stripper/scripts/stripper.py', 'raise SystemExit(1)\n')
        self.tool(self.bin/'claude', FAKE_CLAUDE)
        self.tool(self.bin/'oldcli', OLD_CLI)
        self.tool(self.bin/'osascript', FAKE_OSASCRIPT)
        self.tool(self.bin/'ps', '#!/bin/sh\necho zsh\n')
        self.tool(self.bin/'tmux', '#!/bin/sh\nexit 97\n')
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(('CLAUDE', 'TMUX', 'CODEX', 'ITERM'))}
        self.env.update(HOME=str(self.home), STATE=str(self.state), TEST_SID=SID, BACKEND=self.backend,
                        ADDR=JOB, TEST_CWD=str(self.home), PANE_SHELL='/bin/bash',
                        PATH=f"{self.bin}:{os.environ['PATH']}",
                        # what a session's own shell carries: its identity and user settings
                        CLAUDE_CODE_SESSION_ID=SID, CLAUDE_JOB_DIR='/old/job', CLAUDE_CODE_MESSAGING_SOCKET='/old.sock',
                        CLAUDE_CODE_USER_SETTING='kept')
        # the pane's shell points at the OTHER account, so nothing passes by luck
        self.env['PANE_CONFIG'] = '' if self.account == 'b' else str(self.roots['b'])
        if self.account == 'b': self.env['CLAUDE_CONFIG_DIR'] = str(self.root)
        self.pane_env = {k: v for k, v in self.env.items() if not k.startswith('CLAUDE')}
        if self.env['PANE_CONFIG']: self.pane_env['CLAUDE_CONFIG_DIR'] = self.env['PANE_CONFIG']

    def tool(self, path, body):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body); path.chmod(0o755)

    def respawn(self, *args):
        return subprocess.run(['/bin/bash', str(self.scripts/'respawn.sh'), '--grace', '0', *args],
                              env=self.env, cwd=self.home, text=True, capture_output=True, timeout=30)

    def message_file(self, text):
        p = self.home/"kick 'off'.txt"; p.write_text(text); return p

    def wait_log(self, *words):
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            text = self.log.read_text() if self.log.exists() else ''
            if any(w in text for w in words): return text
            time.sleep(.1)
        self.fail('watcher did not finish: ' + text)

    def assert_delivered(self, text):
        self.assertIn('done: resumed', self.wait_log('done: resumed', 'ABORT'))
        argv = json.loads((self.home/'argv.json').read_text())
        prompt = argv[-1]
        self.assertEqual(argv[-3:-1], ['--resume', SID])
        env = json.loads((self.home/'env.json').read_text())
        self.assertEqual(env.get('CLAUDE_CONFIG_DIR'), str(self.root) if self.account == 'b' else None)
        for k in ('CLAUDE_CODE_SESSION_ID', 'CLAUDE_JOB_DIR', 'CLAUDE_CODE_MESSAGING_SOCKET'): self.assertNotIn(k, env)
        if self.backend == 'bg': self.assertEqual(env['CLAUDE_CODE_USER_SETTING'], 'kept')
        m = re.search(r'[Rr]ead the file (/.*/\.claude/respawn/kickoff/\S+) and continue from there\.$', prompt)
        self.assertTrue(m, prompt)
        self.assertTrue(prompt.startswith('[respawn] ') and prompt.isascii() and '\n' not in prompt, prompt)
        kick = Path(m.group(1))
        self.assertEqual(kick.read_text().rstrip('\n'), text.rstrip('\n'))
        self.assertEqual(stat.S_IMODE(kick.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(kick.parent.stat().st_mode), 0o700)
        return prompt


class DeliveryCases:
    """Shared by every backend."""

    def test_prompt_file_with_every_nasty_character(self):
        r = self.respawn('--prompt-file', str(self.message_file(ALL)))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('Respawn scheduled', r.stdout)
        self.assert_delivered(ALL)

    def test_inline_prompt_takes_the_same_safe_route(self):
        r = self.respawn('--prompt', ALL)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assert_delivered(ALL)


class BackgroundTest(DeliveryCases, Fixture):
    def test_each_nasty_message(self):
        for name, text in MESSAGES.items():
            with self.subTest(name):
                self.state.write_text('old')
                if self.log.exists(): self.log.write_text('')
                r = self.respawn('--prompt-file', str(self.message_file(text)))
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assert_delivered(text)

    def test_refused_swap_still_names_the_kickoff_file(self):
        (self.home/f'{SID}.jsonl').write_text('x')
        pending = self.home/f'{SID}.jsonl.pending'; pending.write_text('x')
        r = self.respawn('--swap', str(pending), '--prompt', "it's")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('strip was NOT applied', self.assert_delivered("it's"))

    def test_default_and_no_prompt(self):
        for args, check in (((), lambda a: a[-1].startswith('[respawn] ') and a[-1].isascii()),
                            (('--no-prompt',), lambda a: a[-1] == SID)):
            with self.subTest(args):
                self.state.write_text('old')
                if self.log.exists(): self.log.write_text('')
                self.assertEqual(self.respawn(*args).returncode, 0)
                self.assertIn('done: resumed', self.wait_log('done: resumed', 'ABORT'))
                self.assertTrue(check(json.loads((self.home/'argv.json').read_text())))

    def test_mistakes_are_refused_while_the_old_session_runs(self):
        good = str(self.message_file('ok'))
        empty = self.home/'empty'; empty.write_text(' \n')
        latin = self.home/'latin'; latin.write_bytes(b'caf\xe9')
        locked = self.home/'locked'; locked.write_text('x'); locked.chmod(0)
        cases = [('missing', ['--prompt-file', str(self.home/'nope')], 'not a regular file'),
                 ('folder', ['--prompt-file', str(self.home)], 'not a regular file'),
                 ('empty', ['--prompt-file', str(empty)], 'is empty'),
                 ('encoding', ['--prompt-file', str(latin)], 'not valid UTF-8'),
                 ('no value', ['--prompt-file'], 'needs a value'),
                 ('both', ['--prompt', 'x', '--prompt-file', good], 'not both'),
                 ('stray quote in --cmd', ['--cmd', "claude --model 'x", '--prompt-file', good], 'not valid shell syntax'),
                 ('newline in --cmd', ['--cmd', 'claude\nfoo', '--prompt-file', good], 'control characters')]
        if os.geteuid() != 0:
            cases.append(('unreadable', ['--prompt-file', str(locked)], 'not readable'))
        for name, args, error in cases:
            for dry in ([], ['--dry-run']):
                with self.subTest(name, dry=dry):
                    r = self.respawn(*dry, *args)
                    self.assertNotEqual(r.returncode, 0)
                    self.assertIn(error, r.stderr)
        self.env['TEST_CWD'] = str(self.home/'gone')
        self.assertIn('folder is gone', self.respawn('--prompt-file', good).stderr)
        self.assertEqual(self.state.read_text(), 'old')
        self.assertFalse(self.log.exists())                  # no watcher was ever started

    def test_wrong_account_is_refused_before_anything_stops(self):
        other = self.env.copy()
        if self.account == 'b': other.pop('CLAUDE_CONFIG_DIR')
        else: other['CLAUDE_CONFIG_DIR'] = str(self.roots['b'])
        mine = self.env
        for dry in ([], ['--dry-run']):
            self.env = other
            r = self.respawn(*dry)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn('is not running in the account', r.stderr)
        self.env = {**mine, 'CLAUDE_CONFIG_DIR': 'relative/dir'}
        self.assertIn('absolute path', self.respawn().stderr)
        self.env = mine
        self.job.unlink()
        r = self.respawn()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(f'job {JOB} not found in the account', r.stderr)
        self.assertEqual(self.state.read_text(), 'old')
        self.assertFalse(self.log.exists())

    def test_job_lost_during_grace_leaves_the_session_running(self):
        r = self.respawn('--grace', '2')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.job.unlink()
        self.assertIn('session left running', self.wait_log('ABORT'))
        self.assertEqual(self.state.read_text(), 'old')

    def test_command_that_cannot_carry_the_account_is_refused(self):
        for cmd, error in (('cd /tmp && claude', 'one plain command'), ('myalias --model x', 'command not found')):
            r = self.respawn('--cmd', cmd)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn(error, r.stderr)
        self.assertEqual(self.state.read_text(), 'old')

    def test_kickoff_file_lost_during_grace_leaves_the_session_running(self):
        r = self.respawn('--grace', '2', '--prompt', 'x')
        self.assertEqual(r.returncode, 0, r.stderr)
        for p in (self.home/'.claude/respawn/kickoff').iterdir(): p.unlink()
        self.assertIn('session left running', self.wait_log('ABORT'))
        self.assertEqual(self.state.read_text(), 'old')

    def test_dry_run_validates_but_writes_and_starts_nothing(self):
        r = self.respawn('--dry-run', '--prompt-file', str(self.message_file(ALL)))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('Read the file', r.stdout)
        self.assertEqual(list((self.home/'.claude/respawn/kickoff').iterdir()), [])
        self.assertFalse(self.log.exists())


class ItermTest(DeliveryCases, Fixture):
    """The line reaches the fake iTerm unchanged and runs in a real shell."""
    backend = 'iterm'

    def setUp(self):
        super().setUp()
        if Path('/bin/zsh').exists(): self.env['PANE_SHELL'] = '/bin/zsh'

    def assert_delivered(self, text):
        super().assert_delivered(text)
        typed = (self.home/'typed').read_text()
        self.assertNotIn('Bob', typed)                       # the message itself is never typed
        self.assertEqual(typed.count('\n'), 2)               # /exit and one launch line


@unittest.skipUnless(shutil.which('tmux'), 'requires tmux')
class TmuxTest(DeliveryCases, Fixture):
    """A real interactive shell in a pane of a private tmux server."""
    backend = 'tmux'
    shell = '/bin/bash --noprofile --norc'

    def setUp(self):
        super().setUp()
        real = shutil.which('tmux')
        socket = f'respawn-test-{os.getpid()}-{time.time_ns()}'
        self.tool(self.bin/'tmux', f'#!/bin/sh\nexec {real} -L {socket} -f /dev/null "$@"\n')
        def tmux(*a):
            return subprocess.run([str(self.bin/'tmux'), *a], env=self.pane_env, cwd=self.home, text=True,
                                  capture_output=True, timeout=15)
        self.addCleanup(tmux, 'kill-server')
        r = tmux('new-session', '-d', '-P', '-F', '#{pane_id}', '-x', '100', self.shell)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.env['ADDR'] = r.stdout.strip()
        tmux('send-keys', '-t', self.env['ADDR'], '-l', '--', 'oldcli')
        tmux('send-keys', '-t', self.env['ADDR'], 'Enter')
        deadline = time.monotonic() + 10
        while tmux('display', '-p', '-t', self.env['ADDR'], '#{pane_current_command}').stdout.strip() == 'bash':
            self.assertLess(time.monotonic(), deadline, 'old CLI did not start'); time.sleep(.1)


@unittest.skipUnless(shutil.which('tmux') and Path('/bin/zsh').exists(), 'requires tmux and zsh')
class TmuxZshTest(TmuxTest):
    shell = '/bin/zsh -f'


class BackgroundAccountBTest(BackgroundTest):
    account = 'b'

    def test_attached_terminal_is_reattached_in_the_same_account(self):
        self.tool(self.bin/'ps', '#!/bin/sh\ncase "$*" in *-axo*) '
                                 f'echo "99999994 99999995 ttys999 claude attach {JOB}";; *) echo zsh;; esac\n')
        ac = self.home/'skills/agent-chat/scripts/agent-chat'
        ac.write_text(FAKE_AC.replace("if cmd == '_launch-cmd'", "if cmd == '_term-by-tty': out('iterm PANE')\n"
                      "if cmd == '_process-token' and args[0] == '99999995': out('90')\n"
                      "if cmd == '_shell-proof': sys.exit(0)\nif cmd == '_launch-cmd'")
                      .replace("if cmd == '_shell-proof': sys.exit(0 if state == 'shell' else 1)\n", ''))
        self.assertEqual(self.respawn('--prompt', 'x').returncode, 0)
        self.wait_log('re-attached', 'ABORT')
        typed = (self.home/'typed').read_text()
        self.assertIn(f"CLAUDE_CONFIG_DIR={self.root}", typed)
        self.assertTrue(typed.endswith(f'claude attach {JOB}\n'), typed)


class ItermAccountBTest(ItermTest):
    account = 'b'

    def test_provider_login_from_the_pane_does_not_replace_the_account(self):
        r = self.respawn('--prompt', 'x')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assert_delivered('x')
        self.assertIn('-u ANTHROPIC_API_KEY', (self.home/'typed').read_text())


class TmuxAccountBTest(TmuxTest):
    account = 'b'


if __name__ == '__main__':
    unittest.main()

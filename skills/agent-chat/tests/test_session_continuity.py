"""Hermetic coverage for session identity, spawn records and hook delivery."""
import json
import shlex
import subprocess
import time

from test_background_sessions import BackgroundCase, JOB, proc_start_utc
from test_terminal_ownership import FixtureCase, OTHER, TID


class ClaudeRebindTest(BackgroundCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(self.proc.wait)
        self.addCleanup(self.proc.terminate)
        self.record(sessionId=OTHER)
        project = self.home / '.claude/projects/project'
        project.mkdir(parents=True)
        self.transcript = project / f'{OTHER}.jsonl'
        self.transcript.write_text(json.dumps({'sessionId': OTHER, 'forkedFrom': {'sessionId': TID}}) + '\n')

    def start_hook(self, registration=None, source='resume', setup=''):
        hook = shlex.quote(json.dumps({
            'session_id': OTHER, 'source': source, 'hook_event_name': 'SessionStart',
            'transcript_path': str(self.transcript), 'permission_mode': 'default',
        }))
        return self.shell(
            (registration or self.reg('bg', JOB))
            + f'ancestry() {{ printf "{self.pid}\\t??\\tclaude bg-spare\\n"; }}\n'
            + 'printf "3\\n" > "$CUR/peer@general"\n'
            + setup
            + f'printf %s {hook} | (cmd_hook SessionStart)\n'
            + 'reg_get peer session_id\nreg_get peer term_addr\ncat "$CUR/peer@general"\n'
        )

    def test_same_job_fork_rebinds_without_advancing_cursor(self):
        result = self.start_hook()
        self.assertEqual(result.stdout.splitlines(), [OTHER, JOB, '3'], result.stderr)

    def test_stripper_sidecar_takes_precedence_over_copied_lineage(self):
        self.transcript.write_text(json.dumps({
            'sessionId': OTHER, 'forkedFrom': {'sessionId': 'aaaaaaaa-aaaa-4aaa-aaaa-aaaaaaaaaaaa'},
        }) + '\n')
        self.transcript.with_suffix('.jsonl.stripper.json').write_text(json.dumps({
            'source': str(self.transcript.with_name(f'{TID}.jsonl')),
        }))
        result = self.start_hook(source='startup')
        self.assertEqual(result.stdout.splitlines(), [OTHER, JOB, '3'], result.stderr)

    def test_different_job_or_fresh_transcript_does_not_inherit_name(self):
        result = self.start_hook(registration=self.reg('bg', 'different'))
        self.assertEqual(result.stdout.splitlines(), [TID, 'different', '3'], result.stderr)
        self.transcript.write_text(json.dumps({'sessionId': OTHER}) + '\n')
        result = self.start_hook(source='startup')
        self.assertEqual(result.stdout.splitlines(), [TID, JOB, '3'], result.stderr)

    def test_any_other_live_source_holder_blocks_rebind(self):
        for _ in range(2):
            holder = subprocess.Popen(['sleep', '60'])
            self.addCleanup(holder.wait)
            self.addCleanup(holder.terminate)
            (self.home / '.claude/sessions' / f'{holder.pid}.json').write_text(json.dumps({
                'pid': holder.pid, 'sessionId': TID, 'kind': 'interactive',
                'procStart': proc_start_utc(holder.pid),
            }))
        result = self.start_hook()
        self.assertEqual(result.stdout.splitlines(), [TID, JOB, '3'], result.stderr)

    def test_same_terminal_requires_the_verified_tty_and_shell(self):
        self.record(sessionId=OTHER, kind='interactive', jobId='')
        entry = self.reg('tmux', '%4').replace(
            'registered_at:"x"', 'term_verified_session:$sid,term_tty:"/dev/mock",'
            'term_shell_pid:"123",term_shell_birth:"456",registered_at:"x"',
        )
        result = self.start_hook(registration=entry, setup=f'''
session_proof() {{ echo "/dev/different {self.pid} 789 123 456"; }}
''')
        self.assertEqual(result.stdout.splitlines(), [TID, '%4', '3'], result.stderr)
        result = self.start_hook(registration=entry, setup=f'''
session_proof() {{ echo "/dev/mock {self.pid} 789 123 456"; }}
''')
        self.assertEqual(result.stdout.splitlines(), [OTHER, '%4', '3'], result.stderr)

    def test_session_start_can_run_before_claude_switches_ids(self):
        self.record(sessionId=TID)
        result = self.start_hook()
        self.assertEqual(result.stdout.splitlines(), [TID, JOB, '3'], result.stderr)
        self.record(sessionId=OTHER)
        registry = self.home / 'chat/registry/peer.json'
        for _ in range(50):
            entry = json.loads(registry.read_text())
            if entry['session_id'] == OTHER:
                break
            time.sleep(0.1)
        self.assertEqual(entry['session_id'], OTHER)


class HookDeliveryTest(FixtureCase):
    def test_permission_hook_stamps_waiting_and_leaves_mail_unread(self):
        result = self.shell(r'''
make_reg
append_msg general sender peer 'one DM'
printf '{"session_id":"%s"}' "$TID" | (cmd_hook PermissionRequest)
read -r state _ < "$STATUS/peer"
printf '%s\n' "$state"
printf '{"session_id":"%s"}' "$TID" | (cmd_hook PostToolUse)
''')
        self.assertEqual(result.stdout.splitlines()[0], 'waiting', result.stderr)
        self.assertIn('one DM', result.stdout)


class DaemonMailTest(FixtureCase):
    def test_registration_with_an_attached_pane_keeps_daemon_mail(self):
        result = self.shell(r'''
self_identity() { echo "codex $TID"; }
detect_term() { echo 'tmux %attached title'; }
session_proof() { echo '/dev/mock 123 456 789 111'; }
python3() { [ "$2" = known ] && [ -z "$UNREACHABLE" ]; }
cmd_register peer >/dev/null
reg_get peer delivery
reg_get peer term_addr
UNREACHABLE=1 cmd_register peer >/dev/null
reg_get peer delivery
''')
        self.assertEqual(result.stdout.splitlines(), ['codexd', '%attached', 'codexd'], result.stderr)

    def test_codex_send_switches_to_queue_when_the_pane_closes(self):
        result = self.shell(r'''
make_reg
"$JQ" '.delivery="codexd"' "$REG/peer.json" > "$REG/peer.test"
mv "$REG/peer.test" "$REG/peer.json"
cmd_register sender >/dev/null
AS_NAME=sender
codex_locate() { [ -z "$DETACHED" ]; }
agent_state() { printf 'idle\tfixture\n'; }
nudge_request() { echo 'used terminal' >> "$TRACE"; }
cx_push() { echo 'used queue' >> "$TRACE"; }
cmd_send first --to peer
DETACHED=1 cmd_send second --to peer
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.trace.read_text().splitlines(), ['used terminal', 'used queue'])

    def test_large_backlog_only_advances_accepted_batches_then_wakes(self):
        codex = self.home / 'codex'
        codex.write_text("""#!/usr/bin/env python3
import os
import pathlib
import sys

trace = pathlib.Path(os.environ["TRACE"])
batch = sys.argv[sys.argv.index("--message") + 1]
if len(batch.encode()) > 65536:
    sys.exit(10)
if os.environ.get("FAIL_SECOND") and trace.stat().st_size:
    sys.exit(11)
with trace.open("a") as out:
    out.write(("wake " if "--resume" in sys.argv else "queue ") + batch + "\\n")
""")
        codex.chmod(0o755)
        result = self.shell(r'''
export PATH="$HOME:$PATH"
CODEXD_PY="$PWD/skills/agent-chat/scripts/codexd.py"
make_reg
"$JQ" '.delivery="codexd"' "$REG/peer.json" > "$REG/peer.test"
mv "$REG/peer.test" "$REG/peer.json"
for n in 1 2 3 4; do
  append_msg general sender peer "message-$n $(printf '%012000d' 0)"
done
FAIL_SECOND=1 cx_push peer 1
echo "failed=$? cursor=$(cat "$CUR/peer@general")"
cx_push peer 1
echo "retry=$? cursor=$(cat "$CUR/peer@general")"
''')
        self.assertIn('failed=2 cursor=1', result.stdout, result.stderr)
        self.assertIn('retry=0 cursor=4', result.stdout, result.stderr)
        trace = self.trace.read_text()
        for n in range(1, 5):
            self.assertEqual(trace.count(f'message-{n}'), 1)
        self.assertEqual(trace.count('wake '), 1)


class SpawnRecordTest(FixtureCase):
    def test_same_name_spawn_keeps_records_for_both_real_children(self):
        result = self.shell(r'''
python3() {
  case "$1 $2" in
    *" start") printf '%s\n' "${!#}" >> "$TRACE"; printf '%s\n' "$CHILD"; return "${FAIL:-0}";;
    *) return 96;;
  esac
}
CODEX_THREAD_ID="$OTHER" CHILD="$TID" cmd_spawn kid --bg --worker --cmd codex --prompt $'line one\nline two'
CODEX_THREAD_ID="$TID" FAIL=1 CHILD='' cmd_spawn kid --bg --worker --cmd codex
CODEX_THREAD_ID="$TID" CHILD="$OTHER" cmd_spawn kid --bg --worker --cmd codex
"$JQ" -r '[.session_id,.spawned_by.session_id] | @tsv' "$BASE/spawns/$TID.json" "$BASE/spawns/$OTHER.json"
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines()[-2:], [f'{TID}\t{OTHER}', f'{OTHER}\t{TID}'])
        self.assertIn('Your task: line one\nline two\n', self.trace.read_text())

    def test_value_options_fail_if_last(self):
        for option in ('--dir', '--cmd', '--prompt'):
            with self.subTest(option=option):
                result = self.shell(f'cmd_spawn kid --bg {option}\n')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f'{option} needs a value', result.stderr)

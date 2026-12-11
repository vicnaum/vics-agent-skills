"""Context full ("Prompt is too long"): a Claude Code session whose every new
turn fails, while its session record keeps saying idle. A background job's own
record says "blocked"; a pane shows the error as its latest output. Hermetic:
fake records around a real `sleep`, fake screens through a stubbed term_screen.

Run: python3 -m unittest discover -s skills/agent-chat/tests -v
"""
import json
import time
import unittest

from test_background_sessions import BackgroundCase, JOB
from test_terminal_ownership import TID

NEEDS = 'request too large — /compact or trim · Prompt is too long'
HUMAN_DETAIL = 'debug server unreachable; cold-start run waiting on Victor'
HUMAN_NEEDS = 'Victor: run the cold-start procedure on the camera, then tc-lead sends "done"'

# idle pane whose latest output is the API error (Claude Code 2.1 layout)
PANE_FULL = '''● Stripped 40% of the tool output; reloading now.

❯ continue with the merge
  ⎿  Prompt is too long

──────────────────────────────────────────────────────────── merger ─
❯
───────────────────────────────────────────────────────────────────────────
  Opus 5.5 (medium) [99% ×1.02]     2%      2a17e27f-5444  ~/github/x
  ⏵⏵ bypass permissions on · ⧉ 2
'''
# a tool merely printed the phrase: an assistant reply follows it
TOOL_PRINTS_IT = '''● Bash(grep -rn "Prompt is too long" docs/)
  ⎿  Prompt is too long

● The phrase appears once, in the troubleshooting doc.

✻ Worked for 3s

───────────────────────────────────────────────────────────────────────────
❯
───────────────────────────────────────────────────────────────────────────
  Opus 5.5 (medium) [9% ×1.02]     56%      2a17e27f-5444  ~/github/x
  ⏵⏵ bypass permissions on · ⧉ 2
'''
# the user typed it; the reply follows
USER_TYPED_IT = TOOL_PRINTS_IT.replace('● Bash(grep -rn "Prompt is too long" docs/)\n  ⎿  Prompt is too long\n',
                                       '❯ why do I get Prompt is too long?\n')
# still working: never classified
WORKING = PANE_FULL.replace('  ⏵⏵ bypass permissions on · ⧉ 2', '  ⏵⏵ bypass permissions on · esc to interrupt')


class ContextFullCase(BackgroundCase):
    def blocked_job(self, detail='Prompt is too long', needs=NEEDS):
        (self.home/'.claude/jobs'/JOB/'state.json').write_text(json.dumps(
            {'state': 'blocked', 'detail': detail, 'needs': needs, 'sessionId': TID}))

    def human_job(self, updated=None):
        # blocked, but merely waiting for a human: it still takes messages
        rec = {'state': 'blocked', 'detail': HUMAN_DETAIL, 'needs': HUMAN_NEEDS, 'sessionId': TID}
        if updated is not None:
            rec['updatedAt'] = time.strftime('%Y-%m-%dT%H:%M:%S.123Z', time.gmtime(updated))
        (self.home/'.claude/jobs'/JOB/'state.json').write_text(json.dumps(rec))

    def pane(self, screen):
        self.record(kind='interactive', jobId=None, status='idle')
        return (self.reg('tmux', '%5') +
                "term_screen() { cat <<'SCREEN'\n" + screen + "SCREEN\n}\n")

    def watch(self, pre, args='', polls=0):
        # polls>0: stop the (otherwise endless) watch after that many quiet polls
        stop = f'sleep() {{ _p=$((${{_p:-0}}+1)); [ "$_p" -ge {polls} ] && exit 7; }}\n' if polls else ''
        return self.shell(pre + 'warm_terms() { return 0; }\nmkdir -p "$AGENT_CHAT_HOME/watch"\n'
                          'cmd_respawn() { echo respawned >> "$TRACE"; }\n'
                          + stop + f'cmd_watch peer --interval 0 {args}\n')


class ScreenTest(ContextFullCase):
    def match(self, screen):
        return self.shell("screen_context_full \"$(cat <<'SCREEN'\n" + screen + "SCREEN\n)\"\n")

    def test_latest_error_above_the_input_box_matches(self):
        r = self.match(PANE_FULL)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), '⎿  Prompt is too long')

    def test_phrase_in_tool_output_or_a_typed_prompt_does_not_match(self):
        for name, screen in (('tool', TOOL_PRINTS_IT), ('typed', USER_TYPED_IT), ('working', WORKING),
                             ('no prompt', PANE_FULL.replace('❯', '>'))):
            with self.subTest(screen=name):
                self.assertNotEqual(self.match(screen).returncode, 0)


class StateTest(ContextFullCase):
    def test_blocked_background_job_is_its_own_state_with_needs(self):
        self.blocked_job()
        r = self.shell(self.reg() + 'agent_state peer\n')
        st, why = r.stdout.rstrip('\n').split('\t')
        self.assertEqual(st, 'blocked', r.stdout + r.stderr)
        self.assertTrue(why.startswith('Prompt is too long — claude, background job ' + JOB), why)
        self.assertIn('needs: ' + NEEDS, why)
        r = self.shell(self.reg() + 'cmd_status peer\n')
        self.assertRegex(r.stdout, r'^peer +blocked  \(Prompt is too long')

    def test_job_blocked_on_a_human_is_waiting_not_blocked(self):
        self.human_job()
        r = self.shell(self.reg() + 'agent_state peer\n')
        self.assertEqual(r.stdout.rstrip('\n'),
                         f'waiting\tblocked: {HUMAN_DETAIL}; needs: {HUMAN_NEEDS} — claude, background job {JOB}',
                         r.stderr)
        r = self.shell(self.reg() + 'cmd_status peer\n')
        self.assertRegex(r.stdout, r'^peer +waiting  \(blocked: debug server unreachable')

    def test_context_full_marker_in_needs_alone_is_blocked(self):
        self.blocked_job(detail='', needs='request too large — /compact or trim')
        r = self.shell(self.reg() + 'agent_state peer\n')
        self.assertEqual(r.stdout.split('\t')[0], 'blocked', r.stdout + r.stderr)

    def test_working_or_busy_job_is_not_blocked(self):
        self.assertEqual(self.shell(self.reg() + 'agent_state peer\n').stdout.split('\t')[0], 'idle')
        self.blocked_job(); self.record(status='busy')
        self.assertEqual(self.shell(self.reg() + 'agent_state peer\n').stdout.split('\t')[0], 'busy')

    def test_idle_pane_showing_the_error_is_blocked(self):
        r = self.shell(self.pane(PANE_FULL) + 'agent_state peer\n')
        self.assertTrue(r.stdout.startswith('blocked\tPrompt is too long — claude pane'), r.stdout + r.stderr)
        r = self.shell(self.pane(TOOL_PRINTS_IT) + 'agent_state peer\n')
        self.assertTrue(r.stdout.startswith('idle\t'), r.stdout)


class WatchTest(ContextFullCase):
    def test_background_context_full_fires_once_and_is_never_respawned(self):
        self.blocked_job()
        r = self.watch(self.reg('bg', JOB), '--respawn')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('peer: CONTEXT FULL', r.stdout)
        self.assertIn('session-stripper', r.stdout)
        self.assertIn('mostly dialogue', r.stdout)
        self.assertIn('fresh session plus a handoff', r.stdout)
        self.assertIn(f'claude attach {JOB} and /compact', r.stdout)
        self.assertEqual(self.trace.read_text(), '')     # never auto-respawned
        sig = (self.home/'chat/watch/peer.reported').read_text()
        self.assertEqual(sig, f'context-full|{TID}|Prompt is too long')
        # re-armed: same condition, same signature -> quiet
        r = self.watch(self.reg('bg', JOB), '--respawn', polls=5)
        self.assertEqual(r.returncode, 7, r.stdout + r.stderr)
        self.assertNotIn('needs attention', r.stdout)

    def test_needs_two_polls_in_a_row(self):
        self.blocked_job()
        r = self.watch(self.reg('bg', JOB), polls=1)       # exits after the first poll
        self.assertEqual(r.returncode, 7)
        self.assertNotIn('CONTEXT FULL', r.stdout)
        self.assertTrue((self.home/'chat/watch/peer.pending').exists())

    def test_waiting_on_human_is_not_context_full_nor_immediate(self):
        self.human_job(updated=time.time() - 30)
        for args in ('', '--idle-alert 5'):
            with self.subTest(args=args):
                r = self.watch(self.reg('bg', JOB), args, polls=4)
                self.assertEqual(r.returncode, 7, r.stdout + r.stderr)
                self.assertNotIn('needs attention', r.stdout)

    def test_waiting_on_human_past_idle_alert_fires_once(self):
        since = int(time.time()) - 2 * 3600
        self.human_job(updated=since)
        r = self.watch(self.reg('bg', JOB), '--idle-alert 30 --respawn')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('peer: WAITING ON A HUMAN for 120m — blocked: ' + HUMAN_DETAIL, r.stdout)
        self.assertNotIn('CONTEXT FULL', r.stdout)
        self.assertEqual(self.trace.read_text(), '')     # never auto-respawned
        sig = (self.home/'chat/watch/peer.reported').read_text()
        self.assertEqual(sig, f'waiting-on-human|{TID}|{since}')
        # re-armed, and its record updated meanwhile: same spell -> quiet
        self.human_job(updated=since + 600)
        r = self.watch(self.reg('bg', JOB), '--idle-alert 30', polls=4)
        self.assertEqual(r.returncode, 7, r.stdout + r.stderr)
        self.assertNotIn('needs attention', r.stdout)

    def test_pane_context_full_fires(self):
        r = self.watch(self.pane(PANE_FULL))
        self.assertIn('peer: CONTEXT FULL', r.stdout)
        self.assertIn('/compact', r.stdout)
        r = self.watch(self.pane(TOOL_PRINTS_IT), polls=4)
        self.assertNotIn('needs attention', r.stdout)


class SendTest(ContextFullCase):
    def send(self, pre):
        return self.shell(pre +
                          '"$JQ" -n \'{name:"me",session_id:"x",cli:"claude",home_room:"general",rooms:["general"]}\' > "$REG/me.json"\n'
                          'AS_NAME=me\nnudge_request() { echo "WAKE $1 $2" >> "$TRACE"; }\n'
                          'cmd_send "hello" --to peer\n')

    def test_send_warns_and_does_not_wake_a_blocked_agent(self):
        self.blocked_job()
        r = self.send(self.reg())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('WARNING: peer is BLOCKED (Prompt is too long', r.stdout)
        self.assertIn("won't process this message until its context is reduced", r.stdout)
        self.assertEqual(self.trace.read_text(), '')

    def test_nudge_warns(self):
        self.blocked_job()
        r = self.shell(self.reg() + 'cc_inbound_accepts() { return 1; }\ncmd_nudge peer\n')
        self.assertIn('WARNING: peer is BLOCKED', r.stderr)

    def test_send_delivers_and_wakes_a_job_waiting_on_a_human(self):
        self.human_job()
        # the real wake path, down to the inbox push
        r = self.shell(self.reg('bg', JOB) +
                       '"$JQ" -n \'{name:"me",session_id:"x",cli:"claude",home_room:"general",rooms:["general"]}\' > "$REG/me.json"\n'
                       'AS_NAME=me\ncc_push() { echo "PUSH $1" >> "$TRACE"; return 0; }\n'
                       'cmd_send "done" --to peer\n')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn('WARNING', r.stdout + r.stderr)
        self.assertNotIn('BLOCKED', r.stdout + r.stderr)
        self.assertIn('peer is waiting (blocked: ' + HUMAN_DETAIL, r.stdout)
        self.assertIn('delivered to its inbox (woken without typing)', r.stdout)
        self.assertEqual(self.trace.read_text(), 'PUSH peer\n')

    def test_nudge_wakes_a_job_waiting_on_a_human_without_warning(self):
        self.human_job()
        r = self.shell(self.reg('bg', JOB) +
                       'cc_inbound_accepts() { return 0; }\ncc_inbox() { echo /tmp/fake.sock; }\n'
                       'nc() { cat >/dev/null; echo "NC $*" >> "$TRACE"; }\ncmd_nudge peer\n')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn('WARNING', r.stderr)
        self.assertIn('ok (inbox)', r.stdout)
        self.assertEqual(self.trace.read_text(), 'NC -U -w 2 /tmp/fake.sock\n')


if __name__ == '__main__':
    unittest.main()

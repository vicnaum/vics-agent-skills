import os
"""Worker watchdog fixtures. No app-server connections, inbox sockets or live agents."""
from contextlib import redirect_stdout
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import plistlib
from subprocess import CompletedProcess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import workerwatch as watch
REAL_RPC = watch.codexd.RPC
real_attached_viewer = watch.attached_viewer
from test_terminal_ownership import FixtureCase, OTHER, TID


class WorkerWatchTest(unittest.TestCase):
    now = 1_800_000_000

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.base = Path(scratch.name) / 'chat'
        self.claude = Path(scratch.name) / '.claude'
        for folder in ('registry', 'spawns', 'rooms', 'cursors', 'status'):
            (self.base / folder).mkdir(parents=True)
        self.parent = dict(name='lead', cli='claude', session_id='parent', cwd='/project',
                           home_room='project', rooms=['project', 'general'])
        self.worker = dict(name='kid', cli='claude', session_id='child', cwd='/project/sub',
                           home_room='sub', rooms=['sub', 'general'], term_backend='bg')
        self.spawn = dict(name='kid', session_id='child', cli='claude', role='auto', dir='/project/sub',
                          at=self.stamp(-500), spawned_by={'name': 'lead', 'session_id': 'parent', 'cli': 'claude'})
        self.records = [dict(sessionId='parent', cwd='/project', status='idle'),
                        dict(sessionId='child', cwd='/project/sub', status='idle', kind='bg')]
        self.threads = {}
        self.rpc = self.enterContext(patch.object(watch.codexd, 'RPC')).return_value
        # The real one asks this Mac: its processes and the "ps is frozen" marker of the live watchdog.
        self.enterContext(patch.object(watch, 'attached_viewer', return_value=False))
        self.rpc.call.side_effect = lambda method, args: {'thread': self.threads[args['threadId']]}
        self.enterContext(patch.dict('os.environ', {'SESS_DIR': str(self.claude / 'sess')}))
        self.put(self.base / 'registry/lead.json', self.parent)
        self.put(self.base / 'registry/kid.json', self.worker)
        self.put(self.base / 'spawns/child.json', self.spawn)
        self.turn(-300, -20)
        self.parent_cache(-40)

    def stamp(self, offset):
        return datetime.fromtimestamp(self.now + offset, timezone.utc).isoformat()

    def put(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value))
        os.utime(path, (self.now, self.now))   # the tests' clock, not today's

    def parent_cache(self, request_at):
        path = self.claude / 'projects/-project/parent.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = [
            {'type': 'api-request', 'id': 'parent-request', 'timestamp': self.stamp(request_at)},
            {'type': 'assistant', 'requestRef': 'parent-request', 'timestamp': self.stamp(request_at + 1),
             'message': {'model': 'claude-test', 'usage': {'input_tokens': 100}, 'content': []}},
        ]
        path.write_text(''.join(json.dumps(row) + '\n' for row in rows))

    def turn(self, start, end, prompt='Do the work', reply='Last useful line.', **prompt_meta):
        path = self.claude / 'projects/-project-sub/child.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('a') as f:
            f.write(json.dumps({'type': 'user', 'timestamp': self.stamp(start),
                                'message': {'content': prompt}, **prompt_meta}) + '\n')
            if end is not None:
                f.write(json.dumps({'type': 'assistant', 'timestamp': self.stamp(end), 'message': {
                    'stop_reason': 'end_turn', 'content': [{'type': 'text', 'text': reply}]}}) + '\n')

    def mail(self, offset, to='lead', room='general', message='finished'):
        with (self.base / 'rooms' / f'{room}.jsonl').open('a') as f:
            f.write(json.dumps({'ts': self.stamp(offset), 'from': 'kid', 'to': to, 'msg': message}) + '\n')

    def notices(self):
        path = self.base / 'rooms/project.jsonl'
        if not path.exists():
            return []
        return [r['msg'] for r in map(json.loads, path.read_text().splitlines()) if r['from'] == 'watchdog']

    def run_watch(self, elapsed=0, dry=False):
        with patch.object(watch.keepalive, 'live_sessions', side_effect=lambda home: iter(self.records)), \
             patch.object(watch, 'push_mail', return_value=0) as push:
            watch.run(self.base, self.claude, now=self.now + elapsed, dry=dry)
        return [call.args[1]['session_id'] for call in push.call_args_list]

    def make_retireable_claude(self, idle_minutes=71):
        path = self.claude / 'projects/-project-sub/child.jsonl'
        path.write_text('')
        request = -idle_minutes * 60
        end = request + 5
        with path.open('a') as f:
            f.write(json.dumps({'type': 'user', 'timestamp': self.stamp(request - 5),
                                'message': {'content': 'Do the work'}}) + '\n')
            f.write(json.dumps({'type': 'api-request', 'id': 'child-request',
                                'timestamp': self.stamp(request)}) + '\n')
            f.write(json.dumps({'type': 'assistant', 'requestRef': 'child-request',
                                'timestamp': self.stamp(end), 'message': {
                                    'model': 'claude-test', 'usage': {'input_tokens': 100},
                                    'stop_reason': 'end_turn',
                                    'content': [{'type': 'text', 'text': 'Done.'}]}}) + '\n')
        self.spawn.update(at=self.stamp(end - 300), placement='bg')
        self.worker.update(term_addr='job-child')
        self.records[-1].update(jobId='job-child')
        self.put(self.base / 'registry/kid.json', self.worker)
        self.put(self.base / 'spawns/child.json', self.spawn)

    def test_latest_unread_report_in_a_shared_room_wakes_once(self):
        self.mail(-100)
        self.mail(-30)
        self.assertEqual(self.run_watch(), ['parent'])
        self.assertEqual(self.run_watch(300), [])
        self.assertEqual(len(self.notices()), 1)
        self.assertIn('read: agent-chat read', self.notices()[0])
        self.mail(301)
        self.assertEqual(self.run_watch(310), ['parent'])

    def test_already_read_report_and_other_recipient(self):
        self.mail(-200)
        self.mail(-50, to='somebody-else')
        (self.base / 'cursors/lead@general').write_text('1')
        self.assertEqual(self.run_watch(), [])
        self.assertEqual(self.notices(), [])

    def test_parent_home_room_broadcast_counts_as_report(self):
        self.mail(-200, to='*', room='project')
        self.assertEqual(self.run_watch(), ['parent'])
        self.assertIn('unread report', self.notices()[0])

    def test_only_long_finished_workers_leave_the_list(self):
        self.spawn['role'] = 'worker'
        self.put(self.base / 'spawns/child.json', self.spawn)
        kid, lead = self.base / 'registry/kid.json', self.base / 'registry/lead.json'
        def aged(days):
            for path in (kid, lead):
                os.utime(path, (self.now - days * 86400,) * 2)
        aged(4)
        self.run_watch()
        self.assertTrue(kid.exists(), 'still running')
        self.records.pop()
        aged(2)
        self.run_watch()
        self.assertTrue(kid.exists(), 'active two days ago')
        aged(4)
        self.run_watch(dry=True)
        self.assertTrue(kid.exists(), 'dry run')
        self.run_watch()
        self.assertFalse(kid.exists())
        self.assertTrue((self.base / 'retired/kid.json').exists())
        self.assertTrue(lead.exists(), 'a lead is never removed')

    def test_silent_idle_is_reported_once_per_busy_spell(self):
        self.assertEqual(self.run_watch(), ['parent'])
        self.assertEqual(self.run_watch(300), [])
        self.assertIn('went idle without reporting (last line: Last useful line.)', self.notices()[0])
        self.turn(400, 420)
        self.assertEqual(self.run_watch(600), ['parent'])
        self.assertEqual(len(self.notices()), 2)

    def test_keepalive_reply_does_not_finish_an_interrupted_work_spell(self):
        path = self.claude / 'projects/-project-sub/child.jsonl'
        path.write_text('')
        self.turn(-300, None)
        self.turn(-30, -20, 'Another Claude session sent a message:\n\n[agent-chat keepalive] Check in.',
                  'KEEPALIVE: stop')
        self.run_watch()
        self.assertEqual(self.notices(), [])

    def test_maintenance_after_report_does_not_create_a_new_silent_spell(self):
        self.mail(-200)
        (self.base / 'cursors/lead@general').write_text('1')
        self.turn(10, 20, '[agent-chat keepalive] Check in.', 'KEEPALIVE: stop')
        self.run_watch(30)
        self.turn(40, 50, '📨 agent-chat (kid):\n[#sub] [2026-01-01 10:00] watchdog → you: '
                  'watchdog: another worker needs attention. read: agent-chat read', 'I will check.')
        self.run_watch(60)
        self.assertEqual(self.notices(), [])

    def test_seen_busy_without_real_prompt_does_not_report_silent_idle(self):
        path = self.claude / 'projects/-project-sub/child.jsonl'
        path.write_text('')
        self.turn(-40, None, '[agent-chat keepalive] Check in.')
        self.records[-1]['status'] = 'busy'
        self.run_watch()
        self.records[-1]['status'] = 'idle'
        self.turn(-40, 20, '[agent-chat keepalive] Check in.', 'KEEPALIVE: stop')
        self.run_watch(30)
        self.assertEqual(self.notices(), [])

    def test_cold_parent_silent_notice_is_stored_without_wake(self):
        self.parent_cache(-3601)
        self.assertEqual(self.run_watch(), [])
        self.assertIn('went idle without reporting', self.notices()[0])
        self.assertEqual(self.run_watch(300), [])
        self.assertEqual(len(self.notices()), 1)

    def test_silent_notice_rechecks_parent_cache_before_delivery(self):
        sessions = watch.Sessions.get
        fresh_checks = []

        def parent_restarted_after_validation(sessions_self, agent, refresh=False):
            state = sessions(sessions_self, agent, refresh=refresh)
            if agent['name'] == 'lead' and refresh:
                fresh_checks.append(state)
                if len(fresh_checks) == 2:
                    state.proc_start = self.now - 5
            return state

        with patch.object(watch.Sessions, 'get', parent_restarted_after_validation):
            self.assertEqual(self.run_watch(), [])
        self.assertIn('went idle without reporting', self.notices()[0])

    def test_cold_parent_still_wakes_for_attention(self):
        self.parent_cache(-3601)
        self.records.pop()
        self.assertEqual(self.run_watch(), ['parent'])
        self.assertIn('stopped before reporting', self.notices()[0])

    def test_cold_parent_still_wakes_for_unread_report(self):
        self.parent_cache(-3601)
        self.mail(-100)
        self.assertEqual(self.run_watch(), ['parent'])
        self.assertIn('has an unread report', self.notices()[0])

    def test_mixed_watchdog_and_real_peer_prompt_can_start_a_spell(self):
        self.mail(-200)
        (self.base / 'cursors/lead@general').write_text('1')
        self.turn(10, 20, '📨 agent-chat (kid):\n[#sub] [2026-01-01 10:00] watchdog → you: '
                  'watchdog: check worker. read: agent-chat read\n'
                  '[#sub] [2026-01-01 10:00] peer → you: Please investigate the failing build.',
                  isMeta=True, origin={'kind': 'peer'})
        self.run_watch(30)
        self.assertIn('went idle without reporting', self.notices()[0])

    def test_waiting_requires_more_than_ten_minutes_and_rearms(self):
        self.records[-1].update(status='waiting', waitingFor='permission')
        self.assertEqual(self.run_watch(), [])
        self.assertEqual(self.run_watch(600), [])
        self.assertEqual(self.run_watch(601), ['parent'])
        self.assertEqual(self.run_watch(700), [])
        self.records[-1]['status'] = 'busy'
        self.run_watch(800)
        self.records[-1]['status'] = 'waiting'
        self.run_watch(900)
        self.assertEqual(self.run_watch(1501), ['parent'])

    def test_stopped_unreported_worker_alerts_but_finished_worker_does_not(self):
        self.records.pop()
        self.assertEqual(self.run_watch(), ['parent'])
        self.assertIn('stopped before reporting', self.notices()[0])
        self.assertEqual(self.run_watch(300), [])
        self.mail(350)
        self.assertEqual(self.run_watch(400), [])

    def test_archived_parent_or_worker_and_paused_pass(self):
        state = self.claude / 'sess/state.json'
        for alive in ('parent', 'child'):
            self.put(state, {'branches': {alive: {'state': 'done'}}})
            self.assertEqual(self.run_watch(), [])
        self.put(state, {'branches': {}})
        (self.base / 'workerwatch.off').touch()
        self.assertEqual(self.run_watch(), [])
        self.assertEqual(self.notices(), [])

    def test_stopped_parent_is_never_messaged(self):
        self.records.pop(0)
        self.assertEqual(self.run_watch(), [])
        self.assertEqual(self.notices(), [])

    def test_dry_pass_does_not_send_or_consume_condition(self):
        printed = io.StringIO()
        with redirect_stdout(printed):
            self.assertEqual(self.run_watch(dry=True), [])
        self.assertEqual(self.notices(), [])
        self.assertFalse((self.base / 'workerwatch.lock').exists())
        self.assertIn('1 proposed notices from 1 spawn records', printed.getvalue())
        self.assertEqual(self.run_watch(), ['parent'])

    def test_hibernate_policy_requires_every_safety_gate(self):
        eligible = dict(status='idle', raw_status='idle', turn_ended=True, idle_seconds=7201,
                        retire_seconds=7200, background_work=False, held=False,
                        stuck_warm=False, pending_dialog=False, pending_outbox=False,
                        attached_viewer=False, target_ready=True)
        self.assertIsNone(watch.hibernate_blocker(**eligible))
        blocked = {
            'status': ('busy', 'status busy'),
            'raw_status': ('shell', 'raw status shell'),
            'turn_ended': (False, 'turn not ended'),
            'idle_seconds': (7200, 'idle under threshold'),
            'background_work': (True, 'background work'),
            'held': (True, 'keepalive hold'),
            'stuck_warm': (True, 'sess stuck warm'),
            'pending_dialog': (True, 'pending dialog'),
            'pending_outbox': (True, 'sess outbox pending'),
            'attached_viewer': (True, 'attached viewer'),
            'target_ready': (False, 'no resumable retirement target'),
        }
        for field, (value, reason) in blocked.items():
            with self.subTest(field=field):
                facts = dict(eligible, **{field: value})
                self.assertEqual(watch.hibernate_blocker(**facts), reason)

    def test_reaper_pause_does_not_pause_watchdog_alerts(self):
        (self.base / 'workerreaper.off').touch()
        self.assertEqual(self.run_watch(), ['parent'])
        self.assertIn('went idle without reporting', self.notices()[0])

    def test_hibernate_minutes_are_configurable_and_invalid_values_are_safe(self):
        with patch.dict('os.environ', {'HIBERNATE_AFTER_MIN': '80'}):
            self.assertEqual(watch.hibernate_after_seconds(), 80 * 60)
        for value in ('0', '-1', 'nope', 'nan', 'inf'):
            with self.subTest(value=value), patch.dict('os.environ', {'HIBERNATE_AFTER_MIN': value}):
                self.assertEqual(watch.hibernate_after_seconds(), 70 * 60)

    def test_outbox_queued_handed_and_sending_items_block_hibernation(self):
        path = self.claude / 'sess/outbox.json'
        for state in ('queued', 'handed', 'sending'):
            with self.subTest(state=state):
                self.put(path, {'child': [{'state': state}]})
                self.assertTrue(watch.outbox_pending(path, 'child'))
        self.put(path, {'child': [{'state': 'delivered'}]})
        self.assertFalse(watch.outbox_pending(path, 'child'))

    def test_attach_viewer_matches_only_the_exact_background_job(self):
        listing = ('101 /opt/claude attach job-child\n'
                   '102 /opt/claude attach job-other\n'
                   '103 /bin/zsh -c echo claude attach job-child\n')
        result = CompletedProcess([], 0, listing, '')
        with patch.object(watch.subprocess, 'run', return_value=result), \
             patch.object(watch.os.path, 'expanduser', return_value=str(self.base)):
            self.assertTrue(real_attached_viewer('job-child'))
            self.assertFalse(real_attached_viewer('missing-job'))

    def test_second_profile_and_duplicate_holder(self):
        b = self.claude.parent / "b"
        self.put(self.claude / "sess/settings.json", {"claude_profile_b": str(b)})
        self.worker.update(term_addr="job-child")
        self.put(b / "jobs/job-child/state.json", {"sessionId": "child", "detail": "B stopped"})
        with patch.object(watch.keepalive, "live_sessions", side_effect=lambda root: self.records if root == b else []):
            sessions = watch.Sessions(self.claude)
            self.assertEqual(sessions.get(self.parent).home, b)
            self.assertEqual(sessions.get(self.worker, refresh=True).status, "idle")
        with patch.object(watch.keepalive, "live_sessions", return_value=self.records):
            self.assertEqual(sessions.get(self.worker, refresh=True).status, "unknown")
        with patch.object(watch.keepalive, "live_sessions", return_value=[]):
            self.assertEqual(sessions.get(self.worker, refresh=True).detail, "B stopped")
        with patch.object(watch.subprocess, "run", return_value=CompletedProcess([], 0, "", "")) as run:
            watch.stop_claude_job("job-child", b)
            self.assertEqual(run.call_args.kwargs["env"]["CLAUDE_CONFIG_DIR"], str(b))

    def test_each_account_is_named_by_its_letter(self):
        b, c = (self.claude.parent.resolve() / name for name in ("b", "c"))
        self.put(self.claude / "sess/settings.json", {"claude_profile_c": str(c), "claude_profile_b": str(b)})
        sessions = watch.Sessions(self.claude)
        self.assertEqual(list(sessions.roots), [self.claude, b, c])
        monitor = Mock(sessions=sessions)
        for home, letter in ((self.claude, "a"), (b, "b"), (c, "c"), (None, None)):
            self.assertEqual(watch.Watchdog.letter(monitor, Mock(home=home)), letter)

    def test_claude_retirement_uses_resumable_stop_command(self):
        result = CompletedProcess([], 0, 'stopped', '')
        with patch.object(watch.subprocess, 'run', return_value=result) as run:
            self.assertEqual(watch.stop_claude_job('job-child'), (True, 'stopped'))
        cmd = run.call_args.args[0]
        self.assertEqual([os.path.basename(cmd[0]), *cmd[1:]], ['claude', 'stop', 'job-child'])
        self.assertNotIn('rm', run.call_args.args[0])

    def test_sess_release_client_uses_saved_token_and_loopback_origin(self):
        self.put(self.claude / 'sess/web.json', {'port': 9876, 'token': 'secret'})

        class Reply:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            @staticmethod
            def read():
                return b'{"ok": true, "released": true}'

        with patch.object(watch, 'urlopen', return_value=Reply()) as open_url:
            self.assertEqual(watch.request_sess_release(self.claude, 'child'), (True, ''))
        request = open_url.call_args.args[0]
        self.assertEqual(request.full_url, 'http://127.0.0.1:9876/api/codex/release')
        self.assertEqual(request.get_header('X-sess-token'), 'secret')
        self.assertEqual(request.get_header('Origin'), 'http://127.0.0.1:9876')
        self.assertEqual(json.loads(request.data), {'sid': 'codex:child'})

    def test_idle_claude_worker_is_stopped_and_parent_is_not_woken(self):
        self.make_retireable_claude()

        def stop(job, home):
            self.assertEqual(job, 'job-child')
            self.records.pop()
            return True, ''

        with patch.object(watch, 'stop_claude_job', side_effect=stop) as stopped:
            self.assertEqual(self.run_watch(), [])
        stopped.assert_called_once_with('job-child', self.claude)
        self.assertEqual(self.notices(), [
            'watchdog: retired idle worker kid after 1h '
            '(resume from sess, or `claude attach job-child`)'])
        self.assertIn('retired idle worker kid [child] after 1h',
                      (self.base / 'workerwatch.log').read_text())
        with patch.object(watch, 'stop_claude_job') as stopped_again:
            self.assertEqual(self.run_watch(300), [])
        stopped_again.assert_not_called()
        self.assertEqual(len(self.notices()), 1)

    def test_resumed_retired_worker_gets_a_fresh_idle_window(self):
        self.make_retireable_claude()

        def stop_first(job, home):
            self.records.pop()
            return True, ''

        with patch.object(watch, 'stop_claude_job', side_effect=stop_first):
            self.run_watch()
        self.run_watch(300)  # observe the stopped state
        self.records.append(dict(sessionId='child', cwd='/project/sub', status='idle', kind='bg',
                                 jobId='job-child'))
        with patch.object(watch, 'stop_claude_job') as stop:
            self.run_watch(600)
            stop.assert_not_called()
            stop.side_effect = lambda job: (self.records.pop() is not None, '')
            self.run_watch(600 + 70 * 60)
            stop.assert_not_called()
            self.run_watch(600 + 70 * 60 + 1)
            stop.assert_called_once_with('job-child', self.claude)

    def test_dry_run_lists_retirements_without_stopping_or_notifying(self):
        self.make_retireable_claude()
        (self.base / 'workerreaper.off').touch()
        printed = io.StringIO()
        with patch.object(watch, 'stop_claude_job') as stop, redirect_stdout(printed):
            self.assertEqual(self.run_watch(dry=True), [])
        stop.assert_not_called()
        self.assertEqual(self.notices(), [])
        self.assertIn('would retire idle worker kid after 1h', printed.getvalue())

    def test_worker_older_than_alert_retention_is_still_retired(self):
        self.make_retireable_claude(idle_minutes=49 * 60)

        def stop(job, home):
            self.records.pop()
            return True, ''

        with patch.object(watch, 'stop_claude_job', side_effect=stop) as stopped:
            self.run_watch()
        stopped.assert_called_once_with('job-child', self.claude)

    def assert_retirement_blocked(self):
        with patch.object(watch, 'stop_claude_job') as stop:
            self.run_watch()
        stop.assert_not_called()

    def retire_claude(self, elapsed=0):
        def stop(job, home):
            self.records.pop()
            return True, ''

        with patch.object(watch, 'stop_claude_job', side_effect=stop) as stopped:
            self.run_watch(elapsed)
        stopped.assert_called_once_with('job-child', self.claude)

    def card(self):
        return json.loads((self.base / 'cards/child.json').read_text())

    def test_unread_worker_report_does_not_keep_a_worker_and_stays_readable(self):
        self.make_retireable_claude()
        self.mail(-100, message='done: see notes')
        self.retire_claude()
        self.assertFalse((self.base / 'cursors/lead@general').exists())   # still unread for the parent
        self.assertEqual([r['text'] for r in self.card()['reports']], ['done: see notes'])

    def test_card_keeps_task_reports_last_message_and_edited_files_with_their_sources(self):
        self.make_retireable_claude()
        path = self.claude / 'projects/-project-sub/child.jsonl'
        kickoff = 'You are a fresh agent. First, register. When done, report. Your task: Fix it.\nYour task: keep this line'
        first = {'type': 'user', 'uuid': 'u1', 'timestamp': self.stamp(-9000), 'message': {'content': kickoff}}
        edit = {'type': 'assistant', 'uuid': 'a1', 'timestamp': self.stamp(-8000), 'message': {'model': 'claude-test', 'content': [
            {'type': 'tool_use', 'id': 't', 'name': 'Edit', 'input': {'file_path': '/project/a.py'}},
            {'type': 'tool_use', 'id': 'r', 'name': 'Read', 'input': {'file_path': '/project/only-read.py'}},
            {'type': 'tool_use', 'id': 'f', 'name': 'Edit', 'input': {'file_path': '/project/failed.py'}},
            {'type': 'tool_use', 'id': 'n', 'name': 'Write', 'input': {'file_path': '/project/no-result.py'}}]}}
        result = {'type': 'user', 'timestamp': self.stamp(-7999), 'message': {'content': [
            {'type': 'tool_result', 'tool_use_id': 't', 'content': 'ok'}, {'type': 'tool_result', 'tool_use_id': 'r', 'content': 'x'},
            {'type': 'tool_result', 'tool_use_id': 'f', 'is_error': True, 'content': 'String not found'}]}}
        path.write_text(json.dumps(first) + '\n' + json.dumps(edit) + '\n' + json.dumps(result) + '\n'
                        + path.read_text())
        self.spawn['at'] = self.stamp(-9100)
        self.put(self.base / 'spawns/child.json', self.spawn)
        self.mail(-9500, message='from an older worker of this name')
        self.mail(-4000, message='halfway')
        self.mail(-3900, to='someone', message='not for the parent')
        self.mail(-3800, message='x' * 100_001)
        self.retire_claude()
        card = self.card()
        self.assertEqual((card['v'], card['name'], card['session_id'], card['account']), (1, 'kid', 'child', 'a'))
        self.assertEqual(card['parent'], {'name': 'lead', 'session_id': 'parent'})
        self.assertEqual(card['transcript'], str(path.resolve()))
        self.assertEqual((card['task']['text'], card['task']['record']), ('Fix it.\nYour task: keep this line', 'u1'))
        self.assertEqual(card['last_message']['text'], 'Done.')
        self.assertEqual(card['files_edited'], ['/project/a.py'])
        halfway, long = card['reports']
        self.assertEqual((halfway['text'], halfway['room'], halfway['line']), ('halfway', 'general', 2))
        self.assertNotIn('cut', halfway)
        self.assertEqual((long['cut'], long['length'], len(long['text'])), (True, 100_001, 100_000))

    def test_idle_worker_of_a_gone_or_done_parent_is_stopped_without_a_note(self):
        for gone in (True, False):
            with self.subTest(gone=gone):
                self.make_retireable_claude()
                self.spawn['role'] = 'worker'
                self.put(self.base / 'spawns/child.json', self.spawn)
                self.mail(-100, message='for a parent that left')
                if gone:
                    self.put(self.base / 'registry/lead.json', dict(self.parent, session_id='another'))
                else:
                    self.put(self.base / 'registry/lead.json', self.parent)
                    self.put(self.claude / 'sess/state.json', {'branches': {'parent': {'state': 'done'}}})
                self.retire_claude()
                self.assertEqual(self.notices(), [])
                self.assertEqual(self.card()['parent'], {'name': 'lead', 'session_id': 'parent'})
                self.assertEqual(self.card()['reports'][-1]['text'], 'for a parent that left')
                (self.base / 'workerwatch-sent.json').unlink()
                self.records.append(dict(sessionId='child', cwd='/project/sub', status='idle', kind='bg', jobId='job-child'))

    def test_auto_worker_without_a_parent_is_left_alone(self):
        self.make_retireable_claude()
        self.put(self.base / 'registry/lead.json', dict(self.parent, session_id='another'))
        self.assert_retirement_blocked()

    def test_second_stop_keeps_reports_of_the_first(self):
        self.make_retireable_claude()
        self.mail(-100, message='first')
        self.retire_claude()
        self.run_watch(300)
        (self.base / 'rooms/general.jsonl').write_text('')       # the room was cut meanwhile
        self.records.append(dict(sessionId='child', cwd='/project/sub', status='idle', kind='bg', jobId='job-child'))
        self.run_watch(600)
        self.mail(700, message='second')
        self.retire_claude(600 + 70 * 60 + 1)
        self.assertEqual([r['text'] for r in self.card()['reports']], ['first', 'second'])

    def test_failing_card_does_not_undo_the_stop(self):
        self.make_retireable_claude()
        (self.base / 'cards').write_text('in the way')
        self.retire_claude()
        self.assertIn('retired idle worker kid', self.notices()[0])
        self.assertIn('no card for kid', (self.base / 'workerwatch.log').read_text())

    def test_keepalive_hold_blocks_retirement(self):
        self.make_retireable_claude()
        self.put(self.base / 'keepalive-holds.json', {'child': self.now + 3600})
        self.assert_retirement_blocked()

    def test_sess_stuck_warm_blocks_retirement(self):
        self.make_retireable_claude()
        self.put(self.claude / 'sess/state.json', {'stuck_warm': {'child': {'since': self.now - 10}}})
        self.assert_retirement_blocked()

    def test_reaper_pause_blocks_retirement(self):
        self.make_retireable_claude()
        (self.base / 'workerreaper.off').touch()
        self.assert_retirement_blocked()

    def test_worker_can_retire_while_registered_parent_is_stopped(self):
        self.make_retireable_claude()
        self.records.pop(0)

        def stop(job, home):
            self.records.pop()
            return True, ''

        with patch.object(watch, 'stop_claude_job', side_effect=stop) as stopped:
            self.run_watch()
        stopped.assert_called_once_with('job-child', self.claude)
        self.assertIn('retired idle worker kid', self.notices()[0])

    def test_worker_with_unread_report_retires_while_parent_is_stopped(self):
        self.make_retireable_claude()
        self.records.pop(0)
        self.mail(-100)
        self.retire_claude()

    def test_reaper_respects_transfer_and_current_holder_start(self):
        self.make_retireable_claude()
        self.spawn.update(role="session", explicit=True)
        self.put(self.base / "spawns/child.json", self.spawn)
        b = self.claude.parent / "b"
        b.mkdir()
        (b / "projects").symlink_to(self.claude / "projects")
        self.put(self.claude / "sess/settings.json", {"claude_profile_b": str(b)})
        marker = self.claude / "sess/claude-transfers/child"
        self.put(marker, {"target": "b"})
        with patch.object(watch.keepalive, "live_sessions", side_effect=lambda home: self.records if home == b else []), \
                patch.object(watch, "stop_claude_job") as stop:
            watch.run(self.base, self.claude, now=self.now)
            stop.assert_not_called()
            marker.unlink()
            self.records[-1]["_proc_start"] = self.now - 5
            watch.run(self.base, self.claude, now=self.now)
            stop.assert_not_called()

    def test_cold_non_worker_background_session_is_hibernated_without_parent_notice(self):
        self.make_retireable_claude()
        self.spawn.update(role='session', explicit=True)
        self.put(self.base / 'spawns/child.json', self.spawn)

        def stop(job, home):
            self.assertEqual(job, 'job-child')
            self.records.pop()
            return True, ''

        with patch.object(watch, 'stop_claude_job', side_effect=stop) as stopped:
            self.assertEqual(self.run_watch(), [])
        stopped.assert_called_once_with('job-child', self.claude)
        self.assertEqual(self.notices(), [])
        self.assertIn('hibernated cold background session kid [child] after 71m',
                      (self.base / 'workerwatch.log').read_text())

    def test_cold_background_session_with_outbox_or_viewer_stays_running(self):
        self.make_retireable_claude()
        self.spawn.update(role='session', explicit=True)
        self.put(self.base / 'spawns/child.json', self.spawn)
        for blocker in ('outbox', 'viewer'):
            with self.subTest(blocker=blocker):
                if blocker == 'outbox':
                    self.put(self.claude / 'sess/outbox.json', {'child': [{'state': 'queued'}]})
                    viewer = False
                else:
                    self.put(self.claude / 'sess/outbox.json', {})
                    viewer = True
                with patch.object(watch, 'attached_viewer', return_value=viewer), \
                     patch.object(watch, 'stop_claude_job') as stop:
                    self.run_watch()
                stop.assert_not_called()

    def test_cold_distiller_of_an_open_smart_distill_stays_running(self):
        self.make_retireable_claude()
        self.spawn.update(role='session', explicit=True)
        self.put(self.base / 'spawns/child.json', self.spawn)
        self.put(self.claude / 'sess/distill/source.work.json', {'id': 'w', 'actor': 'child'})
        with patch.object(watch, 'stop_claude_job') as stop:
            self.run_watch()
        stop.assert_not_called()
        # Once the distill is applied or cancelled (its work file is gone), the cold session is hibernated.
        (self.claude / 'sess/distill/source.work.json').unlink()

        def stopped(job, home):
            self.records.pop()
            return True, ''

        with patch.object(watch, 'stop_claude_job', side_effect=stopped) as stop:
            self.run_watch()
        stop.assert_called_once()

    def test_warm_background_session_stays_running_until_request_is_over_70_minutes_old(self):
        self.make_retireable_claude(idle_minutes=69)
        self.spawn.update(role='session', explicit=True)
        self.put(self.base / 'spawns/child.json', self.spawn)
        with patch.object(watch, 'stop_claude_job') as stop:
            self.run_watch()
        stop.assert_not_called()

    def test_hibernation_pass_is_not_disabled_when_spawn_directory_is_absent(self):
        self.make_retireable_claude()
        self.spawn.update(role='session', explicit=True)
        self.put(self.base / 'spawns/child.json', self.spawn)
        original_is_dir = Path.is_dir

        def no_spawn_directory(path):
            if path == self.base / 'spawns':
                return False
            return original_is_dir(path)

        def stop_job(job, home):
            self.records.pop()
            return True, ''

        with patch.object(Path, 'is_dir', no_spawn_directory), \
             patch.object(watch, 'stop_claude_job', side_effect=stop_job) as stop:
            self.run_watch()
        stop.assert_called_once_with('job-child', self.claude)

    def test_auto_folder_boundary_and_explicit_session(self):
        self.records[-1]['cwd'] = self.spawn['dir'] = '/project-other/child'
        self.put(self.base / 'spawns/child.json', self.spawn)
        self.assertEqual(self.run_watch(), [])
        self.records[-1]['cwd'] = '/project'
        self.spawn.update(role='session', explicit=True)
        self.put(self.base / 'spawns/child.json', self.spawn)
        self.assertEqual(self.run_watch(), [])

    def test_stale_worker_is_ignored_even_with_unread_mail(self):
        self.mail(-100)
        self.assertEqual(self.run_watch(48 * 3600 + 1), [])
        self.assertEqual(self.notices(), [])

    def test_find_registered_parent_by_spawn_session_id(self):
        self.spawn['spawned_by']['name'] = ''
        self.put(self.base / 'spawns/child.json', self.spawn)
        self.assertEqual(self.run_watch(), ['parent'])

    def test_no_notice_when_parent_is_archived_between_scan_and_delivery(self):
        read_mailbox = watch.read_mailbox

        def archive_after_read(*args):
            result = read_mailbox(*args)
            self.put(self.claude / 'sess/state.json', {'branches': {'parent': {'state': 'done'}}})
            return result

        with patch.object(watch, 'read_mailbox', side_effect=archive_after_read):
            self.assertEqual(self.run_watch(), [])
        self.assertEqual(self.notices(), [])

    def test_archived_claude_branch_suppresses_parent_continuation(self):
        self.parent['session_id'] = self.records[0]['sessionId'] = TID
        self.put(self.base / 'registry/lead.json', self.parent)
        self.spawn['spawned_by']['session_id'] = TID
        self.put(self.base / 'spawns/child.json', self.spawn)
        transcript = self.claude / 'projects/-project' / f'{TID}.jsonl'
        self.put(transcript, {'sessionId': TID, 'forkedFrom': {'sessionId': OTHER, 'operation': 'rewind'}})
        self.put(self.claude / 'sess/state.json', {'branches': {OTHER: {'state': 'done'}}})
        self.assertEqual(self.run_watch(), [])
        self.assertEqual(self.notices(), [])

    def test_waiting_hook_timestamp_counts_time_before_first_poll(self):
        self.records[-1].update(status='waiting', waitingFor='permission')
        self.turn(-2000, None)
        self.spawn['at'] = self.stamp(-2500)
        self.put(self.base / 'spawns/child.json', self.spawn)
        (self.base / 'status/kid').write_text(f'waiting {self.now - 601}\n')
        self.assertEqual(self.run_watch(), ['parent'])
        self.assertIn('waiting over 10 min', self.notices()[0])

    def set_codex(self, name, agent, records, kind='idle', archived=False):
        agent.update(cli='codex', delivery='codexd')
        self.put(self.base / 'registry' / f'{name}.json', agent)
        sid = agent['session_id']
        path = self.base / ('archived_sessions' if archived else 'sessions') / f'{sid}.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('w') as f:
            for offset, event in records:
                f.write(json.dumps({'type': 'event_msg', 'timestamp': self.stamp(offset), 'payload': event}) + '\n')
        self.threads[sid] = {'id': sid, 'cwd': agent['cwd'], 'status': {'type': kind}, 'path': str(path),
                             'updatedAt': self.now - 20}

    def make_retireable_codex(self):
        self.spawn.update(cli='codex', placement='bg', at=self.stamp(-12_000))
        self.put(self.base / 'spawns/child.json', self.spawn)
        self.set_codex('kid', self.worker, [
            (-10_900, {'type': 'user_message', 'message': 'Do the work'}),
            (-10_899, {'type': 'task_started'}),
            (-10_800, {'type': 'task_complete', 'last_agent_message': 'Done.'}),
        ])
        self.threads['child']['updatedAt'] = self.now - 10_800

    def test_codex_worker_releases_sess_then_unsubscribes_and_verifies_not_loaded(self):
        self.make_retireable_codex()
        unloaded = {'value': False}

        def rpc(method, args):
            if method == 'thread/backgroundTerminals/list':
                return {'data': []}
            if method == 'thread/unsubscribe':
                unloaded['value'] = True
                return {'status': 'unsubscribed'}
            if method == 'thread/read':
                thread = dict(self.threads[args['threadId']])
                if unloaded['value']:
                    thread['status'] = {'type': 'notLoaded'}
                return {'thread': thread}
            self.fail(f'unexpected RPC: {method}')

        self.rpc.call.side_effect = rpc
        with patch.object(watch, 'request_sess_release', return_value=(True, '')) as release:
            self.assertEqual(self.run_watch(), [])
        release.assert_called_once_with(self.claude, 'child')
        self.assertEqual(self.notices(), [
            'watchdog: retired idle worker kid after 3h '
            '(resume from sess, or `codex resume child`)'])

    def test_codex_refusal_keeps_the_worker_and_is_logged_once(self):
        self.make_retireable_codex()

        def rpc(method, args):
            if method == 'thread/backgroundTerminals/list':
                raise RuntimeError(f'{method}: requires experimentalApi capability')
            if method == 'thread/read':
                return {'thread': self.threads[args['threadId']]}
            self.fail(f'unexpected RPC: {method}')

        self.rpc.call.side_effect = rpc
        self.run_watch()
        self.run_watch(300)
        log = (self.base / 'workerwatch.log').read_text()
        self.assertEqual(log.count('requires experimentalApi capability'), 1)
        printed = io.StringIO()
        with redirect_stdout(printed):
            self.run_watch(600, dry=True)
        self.assertIn('keeps worker kid: background terminals unknown', printed.getvalue())

    def test_codex_answer_of_another_shape_keeps_the_worker_and_is_logged(self):
        for number, answer in enumerate(({}, {'data': None}, {'terminals': [{'pid': 1}]}, [], None)):
            with self.subTest(answer=answer):
                self.make_retireable_codex()
                self.rpc.call.side_effect = lambda method, args: (
                    answer if method == 'thread/backgroundTerminals/list' else {'thread': self.threads[args['threadId']]})
                with patch.object(watch, 'request_sess_release') as release:
                    self.run_watch(number * 300)
                release.assert_not_called()
                self.assertIn(f'unexpected answer {answer}', (self.base / 'workerwatch.log').read_text())

    def test_refusal_at_the_last_look_is_logged_too(self):
        self.make_retireable_codex()
        answers = iter([{'data': []}])

        def rpc(method, args):
            if method == 'thread/backgroundTerminals/list':
                try:
                    return next(answers)
                except StopIteration:
                    raise RuntimeError('refused late') from None
            return {'thread': self.threads[args['threadId']]}

        self.rpc.call.side_effect = rpc
        with patch.object(watch, 'request_sess_release') as release:
            self.run_watch()
        release.assert_not_called()
        self.assertIn('refused late', (self.base / 'workerwatch.log').read_text())

    def test_pass_without_codex_says_so(self):
        self.make_retireable_codex()
        self.rpc.call.side_effect = TimeoutError('timed out')
        self.run_watch()
        self.assertIn('Codex workers not looked at in this pass, no answer for thread child: TimeoutError',
                      (self.base / 'workerwatch.log').read_text())

    def test_codex_connection_asks_for_the_experimental_api(self):
        rpc = object.__new__(REAL_RPC)
        sent = []
        with patch.object(watch.codexd, 'sock_path', return_value='/none'), \
             patch.object(watch.codexd.socket, 'socket'), patch.object(REAL_RPC, '_upgrade'), \
             patch.object(REAL_RPC, '_send', side_effect=sent.append), \
             patch.object(REAL_RPC, '_frame', return_value={'id': 1, 'result': {}}):
            rpc.__init__()
        self.assertEqual(sent[0]['params']['capabilities'], {'experimentalApi': True})

    def test_codex_card_reads_current_rollouts(self):
        path = self.base / 'rollout.jsonl'
        item = lambda **p: json.dumps({'type': 'response_item', 'timestamp': self.stamp(0), 'payload': p}) + '\n'
        say = lambda role, text, kind, rid: item(type='message', role=role, id=rid, content=[{'type': kind, 'text': text}])
        def patch_call(call, text, output):
            return (item(type='custom_tool_call', name='exec', call_id=call, input=text)
                    + item(type='custom_tool_call_output', call_id=call, output=[{'type': 'input_text', 'text': output}]))

        path.write_text(
            say('user', '<environment_context>x</environment_context>', 'input_text', 'm0')
            + say('user', 'You are a fresh agent. Your task: Port it.', 'input_text', 'm1')
            + patch_call('1', 'text(await tools.apply_patch(`*** Begin Patch\n*** Update File: src/a.py\n@@\n*** End Patch`))', 'Script completed\nOutput:')
            + patch_call('2', 'const p = "*** Begin Patch\\n*** Add File: b.md\\n+x\\n*** End Patch"; await tools.apply_patch(p)', 'Script completed')
            + patch_call('3', 'tools.apply_patch(`*** Begin Patch\n*** Update File: failed.py\n@@`)', 'Script failed\nError: no match')
            + patch_call('4', 'exec_command({cmd: "grep -n \'*** Update File: mentioned.py\' apply_patch.log"})', 'Script completed')
            + say('assistant', 'Ported.', 'output_text', 'm2'))
        task, last, files = watch.workercard.read_transcript(path, 'codex')
        self.assertEqual((task['text'], task['record'], last['text'], files), ('Port it.', 'm1', 'Ported.', ['src/a.py', 'b.md']))

    def test_codex_worker_is_not_claimed_retired_while_another_client_holds_it(self):
        self.make_retireable_codex()

        def rpc(method, args):
            if method == 'thread/backgroundTerminals/list':
                return {'data': []}
            if method == 'thread/unsubscribe':
                return {'status': 'unsubscribed'}
            if method == 'thread/read':
                return {'thread': self.threads[args['threadId']]}
            self.fail(f'unexpected RPC: {method}')

        self.rpc.call.side_effect = rpc
        with patch.object(watch, 'request_sess_release', return_value=(True, '')):
            self.run_watch()
        self.assertFalse(any('retired idle worker' in message for message in self.notices()))
        self.assertIn('still loaded by another client', (self.base / 'workerwatch.log').read_text())

    def test_codex_worker_is_not_unsubscribed_when_sess_release_is_unavailable(self):
        self.make_retireable_codex()
        methods = []

        def rpc(method, args):
            methods.append(method)
            if method == 'thread/backgroundTerminals/list':
                return {'data': []}
            if method == 'thread/read':
                return {'thread': self.threads[args['threadId']]}
            self.fail(f'unexpected RPC: {method}')

        self.rpc.call.side_effect = rpc
        with patch.object(watch, 'request_sess_release', return_value=(False, 'sess down')):
            self.run_watch()
        self.assertNotIn('thread/unsubscribe', methods)
        self.assertFalse(any('retired idle worker' in message for message in self.notices()))

    def test_codex_worker_limit_and_stream_diagnostics_are_deduplicated(self):
        self.spawn['cli'] = 'codex'
        self.put(self.base / 'spawns/child.json', self.spawn)
        self.mail(-100)  # isolate the diagnostic from silent-idle reporting
        (self.base / 'cursors/lead@general').write_text('1')
        for start, message, want in (
                (-300, "You've hit your usage limit", 'hit a usage limit'),
                (310, 'stream disconnected before completion', 'encountered a stream error')):
            with self.subTest(message=message):
                self.set_codex('kid', self.worker, [
                    (start, {'type': 'task_started'}),
                    (start + 8, {'type': 'error', 'message': message}),
                    (start + 9, {'type': 'task_complete'})])
                self.assertEqual(self.run_watch(max(0, start + 10)), ['parent'])
                self.assertTrue(any(want in msg for msg in self.notices()))
                self.assertEqual(self.run_watch(max(0, start + 10) + 60), [])

    def test_codex_needs_real_user_prompt_for_silent_idle(self):
        self.spawn['cli'] = 'codex'
        self.put(self.base / 'spawns/child.json', self.spawn)
        maintenance = '📨 agent-chat (kid):\n[#sub] [2026-01-01 10:00] watchdog → you: check worker'
        for prompt in ('', maintenance):
            self.set_codex('kid', self.worker, [
                (-300, {'type': 'task_started'}),
                (-299, {'type': 'user_message', 'message': prompt}),
                (-290, {'type': 'task_complete'})])
            self.assertEqual(self.run_watch(), [])
            self.assertEqual(self.notices(), [])
        self.set_codex('kid', self.worker, [
            (-300, {'type': 'task_started'}),
            (-299, {'type': 'user_message', 'message': 'Investigate the failing build.'}),
            (-290, {'type': 'task_complete', 'last_agent_message': 'Found the failing test.'})])
        self.assertEqual(self.run_watch(), ['parent'])
        self.assertIn('went idle without reporting (last line: Found the failing test.)', self.notices()[0])

    def test_claude_api_error_is_classified_from_synthetic_message(self):
        path = self.claude / 'projects/-project-sub/child.jsonl'
        with path.open('a') as f:
            f.write(json.dumps({'type': 'assistant', 'timestamp': self.stamp(-10), 'isApiErrorMessage': True,
                                'message': {'model': '<synthetic>', 'content': 'API Error: rate_limit_error'}}) + '\n')
        self.assertEqual(self.run_watch(), ['parent'])
        self.assertTrue(any('hit a usage limit' in message for message in self.notices()))

    def test_archived_codex_parent_is_ineligible_even_if_status_reads_idle(self):
        self.set_codex('lead', self.parent, [], archived=True)
        self.spawn['spawned_by']['cli'] = 'codex'
        self.put(self.base / 'spawns/child.json', self.spawn)
        self.assertEqual(self.run_watch(), [])
        self.assertEqual(self.notices(), [])

    def queue_codex_mail(self, wake, stderr):
        args = [str(self.base), 'lead', 'parent', wake]
        with patch.object(watch.codexd, 'codex_bin', return_value='/fixture/codex'), \
             patch.object(watch.codexd.subprocess, 'run', return_value=CompletedProcess([], 0, '', stderr)) as queue, \
             patch.object(watch.codexd.time, 'time', return_value=self.now - 30), \
             self.assertRaises(SystemExit) as result:
            watch.codexd.cmd_mail(args, push=True)
        self.assertEqual('--resume' in queue.call_args.args[0], wake == '1')
        return result.exception.code

    def test_codex_queued_report_can_wake_even_after_cursor_advanced(self):
        self.set_codex('lead', self.parent, [(-400, {'type': 'task_started'})])
        self.spawn['spawned_by']['cli'] = 'codex'
        self.put(self.base / 'spawns/child.json', self.spawn)
        for wake, stderr, status in (
                ('0', '', 0), ('1', 'message was queued, but could not resume', 3)):
            with self.subTest(wake=wake):
                self.mail(-31)
                self.assertEqual(self.queue_codex_mail(wake, stderr), status)
                self.assertEqual(self.run_watch(), ['parent'])
                self.assertEqual(self.run_watch(300), [])
        self.assertEqual((self.base / 'cursors/lead@general').read_text(), '2\n')
        self.assertEqual(len(self.notices()), 2)

    def test_codex_queued_report_with_a_later_parent_turn_is_stale(self):
        self.set_codex('lead', self.parent, [(-20, {'type': 'task_started'}), (-10, {'type': 'task_complete'})])
        self.spawn['spawned_by']['cli'] = 'codex'
        self.put(self.base / 'spawns/child.json', self.spawn)
        self.mail(-31)
        self.assertEqual(self.queue_codex_mail('0', ''), 0)
        self.assertEqual(self.run_watch(), [])
        self.assertEqual(self.notices(), [])

    def test_exiting_codex_parent_is_never_resumed_by_watchdog_mail(self):
        self.set_codex('lead', self.parent, [], kind='notLoaded')
        self.mail(-31)
        args = [str(self.base), 'lead', 'parent', '1', 'idle-only']
        with patch.object(watch.codexd.subprocess, 'run') as queue, self.assertRaises(SystemExit) as result:
            watch.codexd.cmd_mail(args, push=True)
        self.assertEqual(result.exception.code, 4)
        queue.assert_not_called()
        self.assertFalse((self.base / 'cursors/lead@general').exists())

    def test_scheduled_watchdog_still_runs_when_keepalive_is_paused(self):
        ka = watch.keepalive
        paused = self.base / 'keepalive.off'
        paused.touch()
        with patch.multiple(ka, KILL=str(paused), BASE=str(self.base), CC=str(self.claude)), \
             patch.object(sys, 'argv', [ka.__file__, '--workerwatch']), \
             patch.object(watch.time, 'time', return_value=self.now), \
             patch.object(watch, 'push_mail', return_value=0), \
             patch.object(ka, 'live_sessions', side_effect=lambda home: iter(self.records)):
            ka.main()
        self.assertEqual(len(self.notices()), 1)

    def test_keepalive_installer_adds_watchdog_to_existing_schedule(self):
        ka = watch.keepalive
        plist = self.base / 'LaunchAgents/com.agent-chat.keepalive.plist'
        with patch.multiple(ka, PLIST=str(plist), BASE=str(self.base)), \
             patch.object(ka.subprocess, 'run', return_value=CompletedProcess([], 0, '', '')) as launchctl:
            ka.cmd_install(['install'])
        job = plistlib.loads(plist.read_bytes())
        self.assertEqual(job['StartInterval'], 300)
        self.assertEqual(job['ProgramArguments'][-1], '--workerwatch')
        self.assertEqual(launchctl.call_count, 2)


class WorkerKickoffTest(FixtureCase):
    def test_worker_kickoff_includes_plain_parent_dm(self):
        result = self.shell('''
export CLAUDE_CODE_SESSION_ID="$TID"
make_reg
bg_launch() { printf '%s\\n' "$2" >> "$TRACE"; echo abcd1234; }
cmd_spawn kid --bg --worker --cmd claude --no-trust --prompt "Build this."
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('agent-chat send --to peer', self.trace.read_text())
        self.assertIn('Never add --quiet', self.trace.read_text())
        self.assertIn('what you tried that failed', self.trace.read_text())

"""Exercise the read and inbox CLI over disposable in-process service sockets."""
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import datetime
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, call, patch

from relay_engine import adt_cli, api_client, api_keys, api_service, header, strings
from relay_engine.tests import test_api_relay_read as fixtures
from relay_engine.tests import test_xproject_admission as admission
from relay_engine.tests import test_xproject_reads as foreign
from relay_engine.tests.test_api_service import runtime_home
from relay_engine.tests.test_submit import draft


INBOX = 'platform.implementer@project'


@contextmanager
def timezone(name):
    try:
        with patch.dict(os.environ, {'TZ': name}):
            time.tzset()
            yield
    finally:
        time.tzset()


class ArgumentFormTests(unittest.TestCase):
    RELAY = '0192f3a4-5b6c-7d8e-9f01-23456789abcd'

    def setUp(self):
        self.enterContext(patch.dict(os.environ, COLUMNS='200', NO_COLOR='1'))
        for name in ('FORCE_COLOR', 'ADT_READY_FILE', 'ADT_KEY_FILE', 'ADT_SESSION_ID'):
            os.environ.pop(name, None)
        self.resolver = Mock(return_value=adt_cli.WindowSession('key', 'session', 'ready'))
        self.key = self.enterContext(patch.object(api_client, 'read_key_file',
                                                  return_value=api_client.SeatKey('id', 'secret')))
        self.client = self.enterContext(patch.object(adt_cli, '_open_read_endpoint')).return_value

    def command(self, *args):
        with io.TextIOWrapper(io.BytesIO(), encoding='utf-8', write_through=True) as out, io.StringIO() as err:
            with redirect_stdout(out), redirect_stderr(err):
                status = adt_cli.main(args, resolver=self.resolver)
            return status, out.buffer.getvalue(), err.getvalue()

    def assert_usage(self, args, message):
        with patch.object(adt_cli, '_resolve') as resolve, \
                patch.object(adt_cli.lifecycle_paths, 'running_ready_path') as ready, \
                patch.object(adt_cli, '_open_read_endpoint') as endpoint:
            blocked = (self.resolver, resolve, ready, self.key, endpoint)
            for method in blocked:
                method.reset_mock()
                method.side_effect = AssertionError('usage must precede resolution and access')
            status, out, err = self.command(*args)
            for method in blocked:
                method.assert_not_called()
        self.assertEqual((status, out), (2, b''), err)
        self.assertIn('usage: adt ' + args[0], err)
        self.assertIn(message, err)

    def test_inbox_needs_project(self):
        for address in ('team.planner', 'operator', 'team.pair-planner@project', 'team.planner@',
                        'team.planner@@project', 'Team.planner@project', ' team.planner@project', ''):
            for options in ((), ('--json',), ('--ready', 'ready'), ('--json', '--ready', 'ready')):
                with self.subTest(address=address, options=options):
                    self.assert_usage(('inbox', address, *options),
                                      'argument TEAM.ROLE@PROJECT: expected the full address with its project, '
                                      'such as build.planner@shop')

    def test_read_refuses_handle_forms(self):
        for handle in ('#42', '42', '#42@project', '9' * 18, '#' + '9' * 18):
            for options in ((), ('--source-project', 'project'), ('--key', 'key')):
                with self.subTest(handle=handle, options=options):
                    self.assert_usage(('read', handle, *options),
                                      'argument RELAY_UUID: expected the relay UUID from adt inbox, '
                                      'not a handle such as #42')

    def test_qualified_inbox_sends_address(self):
        for unanswered, expected in (('0', 0), ('1', 3)):
            page = dict(total=unanswered, answered='0', unanswered=unanswered, imported='0',
                        rows=[], truncated='false')
            for options in ((), ('--json',), ('--before-handle', '8'), ('--json', '--before-handle', '8')):
                with self.subTest(unanswered=unanswered, options=options):
                    self.client.reset_mock()
                    self.client.call.return_value = page
                    status, out, err = self.command('inbox', INBOX, *options)
                    self.assertEqual((status, err), (expected, ''), out)
                    request = {'seat_address': INBOX, 'limit': '100'}
                    if '--before-handle' in options:
                        request['before_handle'] = '8'
                    self.client.call.assert_called_once_with('relay.inbox', request)
                    if '--json' in options:
                        self.assertEqual(json.loads(out), dict(page, seat_address=INBOX))
                    else:
                        self.assertIn(INBOX.encode(), out)

    def read(self, relay, reply, *options):
        self.client.reset_mock()
        self.client.call.side_effect = [{}, reply]
        result = self.command('read', relay, *options)
        request = {'relay_id': relay}
        if options:
            request['source_project'] = 'project'
        self.assertEqual(self.client.call.call_args_list, [
            call('session.resume', {'key_id': 'id', 'key_secret': 'secret', 'session_id': 'session'}),
            call('relay.read', request),
        ])
        return result

    def test_read_sends_id_unchanged(self):
        envelope = dict(handle='1', kind='SITREP', sender=INBOX, to=[], cc=[], subject='hello',
                        parent=None, parent_id=None, verdict=None, needs='none', created_at='0', imported='false')
        reply = dict(envelope=envelope, unopened=[], refs=[], findings=[], body_base64='')
        for relay in (self.RELAY, 'relay-id', '42@project', '#42@bad@project', '#42@', '#0', '042', '9' * 19):
            for options in ((), ('--source-project', 'project')):
                with self.subTest(relay=relay, options=options):
                    status, out, err = self.read(relay, reply, *options)
                    self.assertEqual((status, err), (0, ''), out)
                    if options:
                        self.assertIn(b'source_project: project\n', out)

    def test_unknown_relay_keeps_answer(self):
        refusal = api_client.ApiErrorValue('E_API_NOT_FOUND', 'lookup', {'kind': 'relay_unknown'}, 'check_relay_id')
        result = {'code': 'E_API_NOT_FOUND', 'class': 'lookup', 'cause': {'kind': 'relay_unknown'},
                  'remedy': 'check_relay_id'}
        self.assertEqual(self.read(self.RELAY, refusal), (1, b'', str(strings.machine_result(result)) + '\n'))

    def require_findings_command(self):
        self.assertTrue(callable(getattr(adt_cli, 'findings_command', None)), 'missing adt findings command')

    def findings_reply(self, rows, total, holding):
        return dict(bundle_id='bundle-id', bundle_name='bundle-A', through_handle='900',
                    through_at='1700000000123', total=total, holding=holding, rows=rows)

    def finding_row(self, number, severity='advisory', status='open', holds='false', **changes):
        row = dict(handle=str(number), severity=severity, status=status, holds=holds, check=None,
                   summary=f'item {number}', raised_in=self.RELAY, raised_handle='17', raiser=INBOX,
                   last_transition='raised', last_in=self.RELAY, last_handle='17', last_seat=INBOX,
                   commit=None, reason=None)
        row.update(changes)
        return row

    def findings_calls(self):
        return [call('session.resume', {'key_id': 'id', 'key_secret': 'secret', 'session_id': 'session'}),
                call('relay.findings', {'relay_id': self.RELAY})]

    def findings(self, reply, options, *, resume=False):
        self.client.reset_mock()
        self.client.call.side_effect = [reply] if resume else [{}, reply]
        result = self.command('findings', self.RELAY, *options)
        expected = self.findings_calls()
        self.assertEqual(self.client.call.call_args_list, expected[:1] if resume else expected)
        self.client.close.assert_called_once_with()
        return result

    def assert_findings_output(self, reply, lines, status):
        for options in ((), ('--json',)):
            expected = (json.dumps(reply, sort_keys=True, separators=(',', ':'))
                        if options else '\n'.join(lines))
            self.assertEqual(self.findings(reply, options), (status, (expected + '\n').encode(), ''))

    def test_findings_lines_and_exits(self):
        self.require_findings_command()
        header = ['bundle: bundle-A (bundle-id)', 'read through: #900 1700000000123']
        self.assert_findings_output(self.findings_reply([], '0', '0'), [
            *header, 'complete: 0 findings, 0 hold the merge before waivers'], 0)

        other = '0192f3a4-5b6c-7d8e-9f01-23456789abce'
        commit = 'a' * 40
        # Fixed answers, independent of the merge rule and the command.
        states = [
            ('blocking', 'open', 'true', 'holds', 'raised', None, None),
            ('blocking', 'fixed', 'true', 'holds', 'fixes', commit, None),
            ('blocking', 'open', 'true', 'holds', 'fix-refused', None, 'still open'),
            ('blocking', 'fix-accepted', 'false', 'clear', 'fix-accepted', None, 'verified'),
            ('blocking', 'withdrawn', 'false', 'clear', 'withdrawn', None, 'obsolete'),
            ('advisory', 'fixed', 'false', 'clear', 'fixes', commit, None),
            ('advisory', 'fix-accepted', 'false', 'clear', 'fix-accepted', None, 'verified'),
            ('advisory', 'withdrawn', 'false', 'clear', 'withdrawn', None, 'obsolete'),
        ] + [('advisory', 'open', 'false', 'clear', 'raised', None, None)] * 19
        rows, lines = [], list(header)
        for n, (severity, status, flag, label, event, revision, reason) in enumerate(states, 1):
            check = '2' if n == 1 else None
            last = ('17', self.RELAY, INBOX) if event == 'raised' else ('87', other, 'build.planner@project')
            handle, relay, seat = last
            rows.append(self.finding_row(n, severity, status, flag, check=check, last_transition=event,
                                         last_in=relay, last_handle=handle, last_seat=seat,
                                         commit=revision, reason=reason))
            lines.extend([
                f'F{n} {severity} {status} {label} raised #17 {self.RELAY} by {INBOX}, '
                f'check {check or "-"}: item {n}',
                f'  last change: {event} #{handle} {relay} by {seat}, commit {revision or "-"}: {reason or "-"}',
            ])
        lines.append('complete: 27 findings, 3 hold the merge before waivers')
        self.assert_findings_output(self.findings_reply(rows, '27', '3'), lines, 3)

    def test_findings_refusals_print_no_list(self):
        self.require_findings_command()
        refusals = [
            ('E_API_NOT_FOUND', 'lookup', 'relay_unknown', 'check_relay_id', 1),
            ('E_API_ADMISSION', 'admission', 'command', 'check_command', 1),
            ('E_API_INTERNAL', 'internal', 'handler_fault', 'report_nonsecret_failure', 1),
            ('E_API_AUTH', 'auth', 'not_signed_in', 'sign_in_first', 1),
            ('E_API_AUTH', 'auth', 'session_not_current', 'sign_in_again', 1),
            ('E_API_AUTH', 'auth', 'key_replaced', 'obtain_current_key', 1),
            ('E_API_AUTH', 'auth', 'seat_stood_down', 'ask_top_seat', 1),
            ('E_API_UNAVAILABLE', 'unavailable', 'runtime_not_ready', 'restore_expected_runtime', 75),
            ('E_API_UNAVAILABLE', 'unavailable', 'findings_too_large', 'ask_top_seat', 75),
        ]
        for options in ((), ('--json',)):
            for code, cls, kind, remedy, status in refusals:
                cause = {'kind': kind}
                if kind == 'command':
                    cause['engine_code'] = 'E-AUTHORITY-NO-BUNDLE'
                refusal = api_client.ApiErrorValue(code, cls, cause, remedy)
                error = {'code': code, 'class': cls, 'cause': cause, 'remedy': remedy}
                expected = (status, b'', json.dumps(error, sort_keys=True, separators=(',', ':')) + '\n')
                self.assertEqual(self.findings(refusal, options), expected)
                if kind in ('session_not_current', 'key_replaced', 'seat_stood_down', 'runtime_not_ready'):
                    self.assertEqual(self.findings(refusal, options, resume=True), expected)

            self.client.reset_mock()
            unavailable = api_client.EndpointUnavailable('not_performed')
            with patch.object(adt_cli, '_open_read_endpoint', side_effect=unavailable):
                self.assertEqual(self.command('findings', self.RELAY, *options),
                                 (75, b'', '{"outcome":"not_performed"}\n'))
            self.client.call.assert_not_called()

            # Let the actual client translate a receive timeout after the resume.
            connection = Mock()
            connection.recv.side_effect = TimeoutError
            transport = api_client.ApiClient(connection, None, '')

            def timed_call(operation, request):
                if operation == 'session.resume':
                    return {}
                return transport.call(operation, request)

            self.client.call.side_effect = timed_call
            self.assertEqual(self.command('findings', self.RELAY, *options), (75, b'', '{"outcome":"unknown"}\n'))
            self.assertEqual(self.client.call.call_args_list, self.findings_calls())
            connection.recv.assert_called_once()
            connection.close.assert_called_once_with()

            self.client.reset_mock()
            self.key.reset_mock()
            with patch.object(adt_cli, '_open_read_endpoint') as opened, \
                    patch.object(self, 'resolver', Mock(return_value=None)):
                self.assertEqual(self.command('findings', self.RELAY, *options),
                                 (1, b'', '{"local":"no_session","remedy":"run adt connect --key PATH"}\n'))
                opened.assert_not_called()
            self.key.assert_not_called()
            self.client.call.assert_not_called()

    def test_findings_wrong_answer_prints_no_list(self):
        self.require_findings_command()
        a = self.finding_row(1, 'blocking', 'open', 'true')
        b, c = self.finding_row(2), self.finding_row(10)
        valid = self.findings_reply([a, b, c], '3', '1')
        for options in ((), ('--json',)):
            for bad in (
                    dict(valid, rows=[a, b]),
                    dict(valid, rows=[a, b, b]),
                    dict(valid, rows=[a, c, b]),
                    dict(valid, total='2'),
                    dict(valid, rows=[dict(a, holds='false'), b, c], holding='0'),
                    dict(valid, rows=[a, b, dict(c, holds='true')], holding='2')):
                status, out, err = self.findings(bad, options)
                self.assertEqual((status, out), (1, b''), err)
            # The holding-total mutant must fail here, with every row intact.
            status, out, err = self.findings(dict(valid, holding='0'), options)
            self.assertEqual((status, out), (1, b''), err)

    def test_findings_escapes_live_values(self):
        self.require_findings_command()
        row = self.finding_row(8, 'blocking', 'withdrawn', 'false', summary='note\ncomplete: forged\x1b',
                               last_transition='withdrawn', last_handle='24', reason='done\rnext\u2028line',
                               last_in='0192f3a4-5b6c-7d8e-9f01-23456789abce')
        self.assert_findings_output(self.findings_reply([row], '1', '0'), [
            'bundle: bundle-A (bundle-id)',
            'read through: #900 1700000000123',
            f'F8 blocking withdrawn clear raised #17 {self.RELAY} by {INBOX}, check -: '
            'note\\u000acomplete: forged\\u001b',
            f'  last change: withdrawn #24 {row["last_in"]} by {INBOX}, commit -: done\\u000dnext\\u2028line',
            'complete: 1 findings, 0 hold the merge before waivers',
        ], 0)

    def test_help_names_both_forms(self):
        for command, phrases in (
                ('inbox', (b'TEAM.ROLE@PROJECT', b'the seat address with its project')),
                ('read', (b'RELAY_UUID', b'the relay UUID that adt inbox TEAM.ROLE@PROJECT lists', b'not a handle'))):
            with self.subTest(command=command):
                status, out, err = self.command(command, '--help')
                self.assertEqual((status, err), (0, ''), out)
                for phrase in phrases:
                    self.assertIn(phrase, out)


class AdtReadsTests(unittest.TestCase):
    def setUp(self):
        runtime_home(self)
        self.store = fixtures.RelayReadTests()
        self.store.setUp()
        self.runtimes = []
        start = self.store.start

        def record_runtime(*args, **kwargs):
            start(*args, **kwargs)
            self.runtimes.append(Path(self.store.ready.path).parent)

        self.store.start = record_runtime
        self.addCleanup(self.check_runtime_folders)
        self.addCleanup(self.store.doCleanups)
        env = patch.dict(os.environ, {})
        env.start()
        self.addCleanup(env.stop)
        for key in ('ADT_READY_FILE', 'ADT_KEY_FILE', 'ADT_SESSION_ID'):
            os.environ.pop(key, None)

    def check_runtime_folders(self):
        allowed = {'api.sock', 'ready.json'}
        extra = []
        for number, runtime in enumerate(self.runtimes, 1):
            try:
                names = {path.name for path in runtime.iterdir()}
            except FileNotFoundError:
                continue
            leftovers = sorted(names - allowed)
            if leftovers:
                extra.append(f'runtime folder {number} has extras: {leftovers}')
        self.assertFalse(extra, '\n'.join(extra))

    def command(self, *args, **kwargs):
        raw, err = io.BytesIO(), io.StringIO()
        out = io.TextIOWrapper(raw, encoding='utf-8', newline='\n', write_through=True)
        try:
            with redirect_stdout(out), redirect_stderr(err):
                status = adt_cli.main(args, **kwargs)
            out.flush()
            return status, raw.getvalue(), err.getvalue()
        finally:
            out.close()
            err.close()

    def window(self, role='implementer'):
        key = self.store.keys[role]
        path = self.store.base / f'{self.store.root.name}-{role}.key'
        if not path.exists():
            fixtures.f._private_file(path,
                f"adt-seat-key-v1 {key['key_id']} {key['key_secret']}\n".encode('ascii'))
        session = self.store.observe(lambda conn: conn.execute(
            'SELECT id FROM seat_sessions WHERE seat_id=? AND ended_at IS NULL',
            (role,),
        ).fetchone()[0])
        return adt_cli.WindowSession(str(path), session, self.store.ready.path)

    def read(self, relay_id, *, role='implementer', session_id=None, ready=None):
        record = self.window(role)
        return self.command('read', relay_id, '--key', record.key_path,
                            '--session-id', session_id or record.session_id,
                            '--ready', ready or record.ready_path)

    def inbox(self, *options, ready=None):
        return self.command('inbox', INBOX, '--ready', ready or self.store.ready.path, *options)

    def success(self, reply, *, status=0):
        self.assertEqual((reply[0], reply[2]), (status, ''), reply)
        return reply[1]

    def seed_live(self, count=3):
        self.store.start()
        writer = self.store.sign_in('planner')
        return [self.store.submit(writer, draft(to='platform.implementer',
                    subject=f'message {n}', bundle=f'b{n}'), f'notice-{n}')
                for n in range(count)]

    def test_adt_read_prints_lines_and_body(self):
        self.store.start()
        payload = 'relay café\n'
        _, row = self.store.simple(payload)
        actual = self.success(self.read(row['relay_id']))
        expected = (
            f"handle: {row['handle']}\nkind: SITREP\nsender: platform.planner@project\n"
            "to: platform.implementer@project\ncc: operator\nsubject: ordinary\n"
            "parent: -\nparent_id: -\nverdict: -\nneeds: none\n"
            f"created_at: {row['created_at']}\nimported: false\n\n{payload}"
        )
        self.assertEqual(actual, expected.encode('utf-8'))

    def test_adt_read_pointer_ids_read(self):
        pair = self.store.review_pair()
        out = self.success(self.read(pair['request']['relay_id'])).decode()
        pointers = [line.split()[1] for line in out.splitlines() if line.startswith('unopened: ')]
        self.assertEqual(pointers, [pair[name]['relay_id'] for name in ('oldest', 'ancestor')])
        for pointer in pointers:
            self.assertTrue(self.success(self.read(pointer)).startswith(b'handle: '))

    def test_adt_read_refs_and_findings_lines(self):
        pair = self.store.review_pair()
        reply = self.store.reply(pair)
        self.store.submit(pair['planner'], draft(kind='REVIEW-FOLD', to='platform.implementer',
            parent='#' + reply['handle'], fixes=('F1 ' + 'c' * 40,)), 'fold')
        out = self.success(self.read(reply['relay_id'], role='planner')).decode()
        lines = out.splitlines()[12:]
        first, second = pair['refs']
        self.assertEqual(lines[:5], [f'ref: 1 {first}', f'ref: 2 {second}',
                         'finding: F1 blocking fixed check 2 a',
                         'finding: F2 advisory open - b', ''])

    def test_adt_inbox_since_local_midnight(self):
        self.seed_live()
        operations = []
        real = api_client.ApiClient.call

        def record(client, name, args):
            if name == 'relay.inbox':
                operations.append(args)
            return real(client, name, args)

        with timezone('UTC+05'), patch.object(api_client.ApiClient, 'call', record):
            self.success(self.inbox('--since', '20261115'), status=0)
            self.assertEqual(self.inbox('--since', '20261131')[0], 2)
        offset = datetime.timezone(datetime.timedelta(hours=-5))
        midnight = datetime.datetime(2026, 11, 15, tzinfo=offset)
        self.assertEqual(operations, [{'seat_address': INBOX, 'limit': '100',
                                      'since_ms': str(int(midnight.timestamp()) * 1000)}])

    def test_adt_inbox_json_and_summary(self):
        rows = self.seed_live()
        expected = self.store.success(self.store.client().call('relay.inbox',
            {'seat_address': INBOX, 'before_handle': '4', 'limit': '1'}))
        opts = ('--before-handle', '4', '--limit', '1')
        data = json.loads(self.success(self.inbox('--json', *opts), status=3))
        self.assertEqual(data, expected | {'seat_address': INBOX})
        out = self.success(self.inbox(*opts), status=3).decode()
        first, only = out.splitlines()
        self.assertEqual(first, f'{INBOX}: 3 relays TO it in this range; 0 answered, '
                         f"3 unanswered, 0 imported; 1 shown; next: --before-handle {rows[-1]['handle']}")
        self.assertRegex(only, rf"^#{rows[-1]['handle']} {rows[-1]['relay_id']} unanswered none "
                               r"platform\.planner@project [0-9]{8}-[0-9]{6} message 2$")

    def test_adt_read_resolver_no_sign_in(self):
        self.store.start()
        _, row = self.store.simple()
        record = self.window()
        sent = []
        real = api_client.ApiClient.call

        def capture(client, name, args):
            sent.append(name)
            return real(client, name, args)

        with patch.object(api_client.ApiClient, 'call', capture):
            out = self.success(self.command('read', row['relay_id'], resolver=lambda: record))
        self.assertIn(b'subject: ordinary\n', out)
        self.assertEqual(sent, ['protocol.connect', 'session.resume', 'relay.read'])

    def test_read_plain_request_unchanged(self):
        self.store.start()
        _, row = self.store.simple()
        sent = []
        real = api_client.ApiClient.call

        def capture(client, name, args):
            sent.append((name, dict(args)))
            return real(client, name, args)

        with patch.object(api_client.ApiClient, 'call', capture):
            out = self.success(self.read(row['relay_id']))
        self.assertEqual(sent[-1], ('relay.read', {'relay_id': row['relay_id']}))
        fields = out.split(b'\n\n', 1)[0].splitlines()
        self.assertEqual([line.split(b':', 1)[0] for line in fields
                          if not line.startswith((b'ref: ', b'unopened: ', b'finding: '))],
                         [key.encode() for key in adt_cli._READ_FIELDS])

    def test_no_service_exit_75(self):
        self.store.start()
        _, row = self.store.simple()
        ready = Path(self.store.ready.path)
        original = json.loads(ready.read_bytes())
        stale, refused, absent = (ready.with_name(name) for name in ('stale.json', 'refused.json', 'absent.json'))
        fixtures.f._private_file(stale, json.dumps(original | {'schema_digest': '0' * 64}).encode())
        self.addCleanup(stale.unlink, missing_ok=True)
        fixtures.f._private_file(refused, json.dumps(original | {'socket': str(ready.parent / 'no.sock')}).encode())
        self.addCleanup(refused.unlink, missing_ok=True)
        with patch.object(subprocess, 'Popen', side_effect=AssertionError('read commands must not launch')) as launch:
            for path in (absent, stale, refused):
                with self.subTest(path=path.name):
                    for reply in (self.read(row['relay_id'], ready=str(path)), self.inbox(ready=str(path))):
                        self.assertEqual((reply[0], reply[1]), (75, b''), reply)
            launch.assert_not_called()
        self.assertFalse(absent.exists())

    def test_present_invalid_ready_file_exit_1(self):
        self.store.start()
        _, row = self.store.simple()
        for command in ('read', 'inbox'):
            with self.subTest(command=command):
                ready = Path(self.store.ready.path).with_name(f'invalid-{command}.json')
                fixtures.f._private_file(ready, b'{')
                self.addCleanup(ready.unlink, missing_ok=True)
                with patch.object(subprocess, 'Popen',
                                  side_effect=AssertionError('read commands must not launch')) as launch:
                    if command == 'read':
                        status, out, err = self.read(row['relay_id'], ready=str(ready))
                    else:
                        status, out, err = self.inbox(ready=str(ready))
                    launch.assert_not_called()
                self.assertEqual(ready.read_bytes(), b'{')
                self.assertEqual((status, out), (1, b''), err)
                self.assertEqual(err, '{"local":"ready_file_invalid"}\n')

    def test_adt_inbox_walk_printed_next(self):
        expected = self.seed_live(5)
        opts = ('--limit', '2')
        found = []
        for _ in range(3):
            summary, *rows = self.success(self.inbox(*opts), status=3).decode().splitlines()
            found.extend(line.split()[1] for line in rows)
            if 'next: --before-handle ' not in summary:
                break
            opts = ('--limit', '2', '--before-handle', summary.rsplit(' ', 1)[-1])
        self.assertEqual(found, [item['relay_id'] for item in reversed(expected)])
        self.assertNotIn('next:', summary)

    def test_adt_inbox_exit_three(self):
        self.store.start()
        writer, reader = (self.store.sign_in(role) for role in ('planner', 'implementer'))
        for mode in ((), ('--json',)):
            self.success(self.inbox(*mode), status=0)
        answered = self.store.submit(writer, draft(to='platform.implementer'), 'answered')
        self.store.submit(reader, draft(to='platform.planner', parent='#' + answered['handle']), 'answer')
        for mode in ((), ('--json',)):
            self.success(self.inbox(*mode), status=0)
        pending = self.store.submit(writer, draft(to='platform.implementer'), 'pending')
        shown = self.store.submit(writer, draft(to='platform.implementer'), 'shown')
        self.store.submit(reader, draft(to='platform.planner', parent='#' + shown['handle']), 'answer-shown')
        self.assertLess(int(pending['handle']), int(shown['handle']))
        for mode in ((), ('--json',)):
            out = self.success(self.inbox('--limit', '1', *mode), status=3)
            self.assertIn(shown['relay_id'].encode(), out)
            self.assertNotIn(pending['relay_id'].encode(), out)
            self.success(self.inbox('--before-handle', '1', *mode), status=0)
        self.store.root = self.store.base / 'only-imported'
        self.store.start(seed=lambda conn: fixtures.f._import(
            conn, next(self.store.clock), 'history', ('implementer',)))
        for mode in ((), ('--json',)):
            self.success(self.inbox(*mode), status=0)

    def test_adt_inbox_fallback_line(self):
        def seed(conn):
            for subject in ('s' * 16385, 'invisible\x00byte'):
                fixtures.f._import(conn, next(self.store.clock), subject, ('implementer',))
        self.store.start(seed=seed)
        out = self.success(self.inbox()).decode()
        lines = out.splitlines()[1:]
        fallback = '(subject not shown: over 16,384 characters or holding a character v3 cannot send)'
        self.assertEqual(len(lines), 2)
        self.assertTrue(all(line.endswith(fallback) for line in lines), lines)

    def test_adt_read_secret_absent(self):
        self.store.start()
        _, row = self.store.simple()
        secret = self.store.keys['implementer']['key_secret']
        success = self.read(row['relay_id'])
        refusal = self.read(row['relay_id'], session_id='not-the-session')
        self.assertEqual((success[0], refusal[0]), (0, 1))
        for _, out, err in (success, refusal):
            self.assertNotIn(secret.encode(), out)
            self.assertNotIn(secret, err)

    def test_subject_line_break_stays_one_line(self):
        self.store.start(seed=lambda conn: fixtures.f._import(
            conn, next(self.store.clock), 'first\nsecond\x85third', ('implementer',)))
        _, *lines = self.success(self.inbox()).decode().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].endswith(r'first\u000asecond\u0085third'))

    def test_since_first_instant_of_local_date(self):
        with timezone('America/Los_Angeles'):
            midnight = adt_cli.local_midnight_ms('20261101')
            self.assertEqual(midnight % 1000, 0)
            self.assertEqual(time.strftime('%Y%m%d %H%M%S', time.localtime(midnight // 1000)),
                             '20261101 000000')
            self.assertEqual(time.strftime('%Y%m%d', time.localtime((midnight - 1) // 1000)),
                             '20261031')
            with self.assertRaises(ValueError):
                adt_cli.local_midnight_ms('20260229')

    def test_adt_read_escapes_live_values(self):
        self.store.start()
        writer = self.store.sign_in('planner')
        self.store.sign_in('implementer')
        ref = self.store.base / 'check\u200b.txt'
        ref.write_bytes(b'check\n')
        subject = 'non\u00a0breaking'
        body = 'body\u00a0\u200b\n'
        row = self.store.submit(writer, draft(to='platform.implementer', subject=subject,
                    refs=('file:' + str(ref),), body=body), 'unicode')
        read = self.success(self.read(row['relay_id']))
        lines, raw = read.split(b'\n\n', 1)
        self.assertIn(b'subject: non\\u00a0breaking', lines.splitlines())
        self.assertIn(b'ref: 1 file:' + str(ref).replace('\u200b', r'\u200b').encode(), lines.splitlines())
        self.assertEqual(raw, body.encode())
        answer = json.loads(self.success(self.inbox('--json'), status=3))
        self.assertEqual(answer['rows'][0]['subject'], subject)

    def test_printable_matches_display_escapes(self):
        for codepoint in range(0x30000):
            if 0xD800 <= codepoint <= 0xDFFF:
                continue
            char = chr(codepoint)
            self.assertEqual(adt_cli.printable(char), header._display(char, limit=1),
                             f'U+{codepoint:04X}')
        self.assertEqual(adt_cli.printable('x' * 200), 'x' * 200)


HIDDEN = '(subject not shown: over 16,384 characters or holding a character v3 cannot send)'


class ForeignCliTests(admission._SubmitServiceFixture, unittest.TestCase):
    """The seat's cross-project forms against Engine's served dispatch.

    The rows, cursors and parent_project come from the cross-project fixtures of
    test_xproject_reads and Engine's own connection loop and operation ports.
    """

    def setUp(self):
        runtime_home(self)
        super().setUp()
        self.without_transfer_recovery()
        env = patch.dict(os.environ, {})
        env.start()
        self.addCleanup(env.stop)
        for key in ('ADT_READY_FILE', 'ADT_KEY_FILE', 'ADT_SESSION_ID'):
            os.environ.pop(key, None)
        self.enterContext(timezone('UTC'))
        self.sent = []
        self.answers = []
        self.seat = None
        self.ready = None

    seed = admission.CrossProjectAdmission.seed
    send = admission.CrossProjectAdmission.send
    durable = admission.CrossProjectAdmission.durable
    admitted = admission.CrossProjectAdmission.admitted
    write = admission.CrossProjectAdmission.write
    first_relay = foreign.ForeignInboxTests.first_relay
    catalogue_rows = foreign.ForeignInboxTests.catalogue_rows
    clones = foreign.ForeignInboxTests.clones
    reply_setup = foreign.ForeignInboxTests.reply_setup
    reply = foreign.ForeignInboxTests.reply
    command = AdtReadsTests.command

    def binding(self):
        issued = []
        real = api_keys.issue_occupant_key

        def keep(*args):
            pair = real(*args)
            issued.append(pair)
            return pair

        with patch.object(api_keys, 'issue_occupant_key', keep):
            binding = foreign.remote_binding(self, lambda: 21000, 'remote')
        (key_id, secret), = issued
        self.seat = self.credentials('seat', key_id, secret, binding.session_id)
        return binding

    def credentials(self, name, key_id, secret, session_id):
        if self.ready is None:
            self.serve()
        key = self.ready.parent / f'{name}.key'
        fixtures.f._private_file(key, f'adt-seat-key-v1 {key_id} {secret}\n'.encode('ascii'))
        return ('--key', str(key), '--session-id', session_id, '--ready', str(self.ready))

    def planner(self):
        key_id, secret = self.keys['planner']
        return self.credentials('planner', key_id, secret, self.states['planner'].binding.session_id)

    def serve(self):
        # An unstarted service runs its own connection loop over the fixture's ports.
        server = api_service.ApiService(str(self.root), clock=self.context.clock)
        server.runtime, server.registry = self.runtime, self.registry
        server.operation_ports = self.ports
        runtime = Path(tempfile.mkdtemp(prefix='adt-xp-', dir='/tmp'))
        self.addCleanup(shutil.rmtree, runtime, ignore_errors=True)
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(runtime / 'api.sock'))
        listener.listen(8)
        listener.settimeout(0.05)
        threads, stopping = [], threading.Event()

        def accept():
            # macOS wakes no blocked accept on close, so the loop polls.
            while not stopping.is_set():
                try:
                    client, _ = listener.accept()
                except TimeoutError:
                    continue
                client.settimeout(None)
                thread = threading.Thread(target=server._connection, args=(client,))
                threads.append(thread)
                thread.start()

        acceptor = threading.Thread(target=accept, name='foreign-cli-fixture')
        acceptor.start()

        def stop():
            stopping.set()
            server._stopping.set()
            acceptor.join(60)
            listener.close()
            for thread in threads:
                thread.join(60)
            self.assertFalse(any(t.is_alive() for t in [acceptor, *threads]))

        self.addCleanup(stop)
        ready = runtime / 'ready.json'
        fixtures.f._private_file(ready, json.dumps({
            'format': 'adt-ready-v1', 'socket': str(runtime / 'api.sock'),
            'store_id': self.runtime.store_id, 'build_id': self.runtime.build_id,
            'schema_digest': self.runtime.schemas['3.0'].digest, 'pid': os.getpid(),
        }).encode())
        self.ready = ready

    def run_cli(self, *args, credentials=True, seat=None):
        real = api_client.ApiClient.call

        def capture(client, name, request):
            self.sent.append((name, dict(request)))
            answer = real(client, name, request)
            self.answers.append(answer)
            return answer

        self.sent.clear()
        self.answers.clear()
        with patch.object(api_client.ApiClient, 'call', capture):
            return self.command(*args, *((seat or self.seat) if credentials else ()))

    def listing(self, *options):
        return self.run_cli('inbox-foreign', *options)

    def page(self):
        self.assertEqual([name for name, _ in self.sent[-1:]], ['relay.inbox-foreign'])
        return self.answers[-1]

    @staticmethod
    def row_line(row):
        stamp = time.strftime('%Y%m%d-%H%M%S', time.localtime(int(row['created_at']) // 1000))
        head = (f"#{row['handle']} {row['relay_id']} {row['state']} {row['needs']} "
                f"{row['sender']} {stamp} from {row['source_project']}")
        if row['subject_over_bound'] == 'true':
            return f'{head} {HIDDEN}'
        return f"{head}: {row['subject']}"

    def header(self, page):
        shown = len(page['rows'])
        if page['next_before_seq'] is None:
            return f'{shown} cross-project relays to this seat shown'
        return f"{shown} cross-project relays to this seat shown; next: --before-seq {page['next_before_seq']}"

    def test_inbox_foreign_call_and_lines(self):
        relay = self.first_relay()
        self.clones(relay, 2)
        self.binding()
        status, out, err = self.listing('--limit', '2')
        self.assertEqual((status, err), (3, ''), out)
        self.assertEqual([name for name, _ in self.sent],
                         ['protocol.connect', 'session.resume', 'relay.inbox-foreign'])
        self.assertEqual(self.sent[-1][1], {'limit': '2'})
        page = self.page()
        self.assertEqual(len(page['rows']), 2)
        self.assertIsNotNone(page['next_before_seq'])
        expected = [self.header(page), *map(self.row_line, page['rows'])]
        self.assertEqual(out.decode().splitlines(), expected)
        self.assertEqual(out, ('\n'.join(expected) + '\n').encode())
        cursor = page['next_before_seq']
        status, out, err = self.listing('--since', '19700101', '--before-seq', cursor)
        self.assertEqual((status, err), (3, ''), out)
        self.assertEqual(self.sent[-1][1], {'limit': '100', 'since_ms': '0', 'before_seq': cursor})
        page = self.page()
        self.assertEqual(len(page['rows']), 1)
        self.assertEqual(out.decode().splitlines(), [self.header(page), self.row_line(page['rows'][0])])

    def test_inbox_foreign_exit_three_on_unanswered(self):
        _, _, spelling, binding = self.reply_setup()
        status, out, err = self.listing()
        self.assertEqual((status, err), (3, ''), out)
        self.assertEqual([row['state'] for row in self.page()['rows']], ['unanswered'])
        self.reply(binding, 'exit-reply', parent=spelling)
        status, out, err = self.listing()
        self.assertEqual((status, err), (0, ''), out)
        self.assertEqual([row['state'] for row in self.page()['rows']], ['answered'])

    def test_inbox_foreign_empty_page_with_cursor(self):
        relay = self.first_relay()
        self.catalogue_rows(insert=['catalogue-only-1', 'catalogue-only-2'])
        self.binding()
        status, out, err = self.listing('--limit', '2')
        page = self.page()
        self.assertEqual(page['rows'], [])
        cursor = page['next_before_seq']
        self.assertIsNotNone(cursor)
        self.assertEqual((status, out, err),
                         (0, f'0 cross-project relays to this seat shown; next: --before-seq {cursor}\n'.encode(), ''))
        status, out, err = self.listing('--limit', '2', '--before-seq', cursor)
        self.assertEqual((status, err), (3, ''), out)
        self.assertEqual([row['relay_id'] for row in self.page()['rows']], [relay])

    def test_inbox_foreign_walk_visits_each_row_once(self):
        relay = self.first_relay()
        rows = [relay, *self.clones(relay, 4)]
        self.catalogue_rows(insert=['catalogue-only-1', 'catalogue-only-2'])
        self.binding()
        seen, options = [], ('--limit', '2')
        for _ in range(10):
            status, out, err = self.listing(*options)
            self.assertIn(status, (0, 3), err)
            summary, *lines = out.decode().splitlines()
            seen.extend(line.split()[1] for line in lines)
            if '; next: --before-seq ' not in summary:
                break
            options = ('--limit', '2', '--before-seq', summary.rsplit(' ', 1)[-1])
        else:
            self.fail('the walk did not end')
        self.assertEqual(sorted(seen), sorted(rows))
        self.assertEqual(len(seen), len(set(seen)))

    def test_inbox_foreign_hidden_subject(self):
        relay = self.first_relay()
        self.write(lambda conn: conn.execute('UPDATE relays SET subject=? WHERE id=?',
                                             ('s' * 16385, relay)).close())
        self.binding()
        status, out, err = self.listing()
        self.assertEqual((status, err), (3, ''), out)
        row, = self.page()['rows']
        self.assertEqual((row['subject_over_bound'], row['subject']), ('true', None))
        line = out.decode().splitlines()[1]
        self.assertEqual(line, self.row_line(row))
        self.assertTrue(line.endswith(' from project ' + HIDDEN), line)
        self.assertNotIn('sss', line)

    def test_inbox_foreign_json(self):
        _, _, spelling, binding = self.reply_setup()
        for state, expected in (('unanswered', 3), ('answered', 0)):
            with self.subTest(state=state):
                if state == 'answered':
                    self.reply(binding, 'json-reply', parent=spelling)
                status, out, err = self.listing('--json')
                page = self.page()
                self.assertEqual([row['state'] for row in page['rows']], [state])
                self.assertEqual((status, err), (expected, ''), out)
                self.assertEqual(out, (str(strings.machine_result(dict(page))) + '\n').encode())
                self.assertEqual(json.loads(out), page)

    def test_inbox_foreign_refusals(self):
        self.first_relay()
        self.binding()
        real = api_client.ApiClient.call
        for code, expected in (('E_API_UNAVAILABLE', 75), ('E_API_NOT_FOUND', 1)):
            with self.subTest(code=code):
                refusal = api_client.ApiErrorValue(code, 'retryable', {'kind': 'stubbed'}, 'try again')

                def stub(client, name, request):
                    return refusal if name == 'relay.inbox-foreign' else real(client, name, request)

                with patch.object(api_client.ApiClient, 'call', stub):
                    status, out, err = self.command('inbox-foreign', *self.seat)
                result = {'code': code, 'class': 'retryable', 'cause': {'kind': 'stubbed'},
                          'remedy': 'try again'}
                self.assertEqual((status, out), (expected, b''), err)
                self.assertEqual(err, str(strings.machine_result(result)) + '\n')

    def test_inbox_foreign_needs_session(self):
        with patch.object(api_client.ApiClient, 'open',
                          side_effect=AssertionError('no operation may be called')) as opened:
            listing = self.command('inbox-foreign', '--ready', '/nonexistent/ready.json')
            read = self.command('read', 'relay-id', '--ready', '/nonexistent/ready.json')
            opened.assert_not_called()
        self.assertEqual(listing, read)
        self.assertEqual(listing, (1, b'', '{"local":"no_session","remedy":"run adt connect --key PATH"}\n'))

    def read_lines(self, out):
        fields, _body = out.split(b'\n\n', 1)
        return fields.decode().splitlines()

    def test_read_source_project_sends_and_prints(self):
        target, handle, _, _ = self.reply_setup()
        status, out, err = self.run_cli('read', target, '--source-project', 'project')
        self.assertEqual((status, err), (0, ''), out)
        self.assertEqual(self.sent[-1], ('relay.read', {'relay_id': target, 'source_project': 'project'}))
        lines = self.read_lines(out)
        keys = [line.split(':', 1)[0] for line in lines]
        self.assertEqual(keys[:len(adt_cli._READ_FIELDS)], list(adt_cli._READ_FIELDS))
        self.assertEqual(lines[len(adt_cli._READ_FIELDS):][:1], ['source_project: project'])
        self.assertIn(f'handle: {handle}', lines)
        self.assertNotIn('parent_project', keys)

    def test_read_local_reply_prints_parent_project(self):
        target, handle, spelling, binding = self.reply_setup()
        reply = self.reply(binding, 'parent-reply', parent=spelling)
        status, out, err = self.run_cli('read', reply)
        self.assertEqual((status, err), (0, ''), out)
        self.assertEqual(self.sent[-1], ('relay.read', {'relay_id': reply}))
        self.assertEqual(self.answers[-1]['envelope']['parent_project'], 'project')
        lines = self.read_lines(out)
        keys = [line.split(':', 1)[0] for line in lines]
        self.assertEqual(keys[:len(adt_cli._READ_FIELDS)], list(adt_cli._READ_FIELDS))
        self.assertEqual(lines[len(adt_cli._READ_FIELDS):][:1], ['parent_project: project'])
        self.assertIn(f'parent: {handle}', lines)
        self.assertIn(f'parent_id: {target}', lines)
        self.assertNotIn('source_project', keys)

    def test_inbox_foreign_since_or_before_alone(self):
        relay = self.first_relay()
        self.clones(relay, 2)
        self.binding()
        status, out, err = self.listing('--limit', '2')
        cursor = self.page()['next_before_seq']
        self.assertIsNotNone(cursor)
        for options, sent in ((('--since', '19700101'), {'limit': '100', 'since_ms': '0'}),
                              (('--before-seq', cursor), {'limit': '100', 'before_seq': cursor})):
            with self.subTest(options=options):
                status, out, err = self.listing(*options)
                self.assertEqual((status, err), (3, ''), out)
                self.assertEqual(self.sent[-1], ('relay.inbox-foreign', sent))

    def test_inbox_foreign_resume_refusal(self):
        self.first_relay()
        self.binding()
        real = api_client.ApiClient.call
        refusal = api_client.ApiErrorValue('E_API_AUTH', 'refused', {'kind': 'session_not_current'},
                                           'sign in again')
        names = []

        def stub(client, name, request):
            names.append(name)
            return refusal if name == 'session.resume' else real(client, name, request)

        with patch.object(api_client.ApiClient, 'call', stub):
            status, out, err = self.command('inbox-foreign', *self.seat)
        result = {'code': 'E_API_AUTH', 'class': 'refused', 'cause': {'kind': 'session_not_current'},
                  'remedy': 'sign in again'}
        self.assertEqual((status, out, err), (1, b'', str(strings.machine_result(result)) + '\n'))
        self.assertEqual(names, ['protocol.connect', 'session.resume'])

    def test_inbox_foreign_mixed_page_exits_three(self):
        target, _, _, binding = self.reply_setup()
        clone, = self.clones(target, 1)
        handle = self.durable('SELECT handle FROM relays WHERE id=?', (clone,))[0][0]
        self.reply(binding, 'mixed-reply', parent=f'#{handle}@project')
        status, out, err = self.listing()
        rows = self.page()['rows']
        self.assertEqual([(row['relay_id'], row['state']) for row in rows],
                         [(clone, 'answered'), (target, 'unanswered')])
        self.assertEqual((status, err), (3, ''), out)
        self.assertEqual(out.decode().splitlines(), [self.header(self.page()), *map(self.row_line, rows)])

    def test_read_source_project_foreign_with_local_parent(self):
        target, handle, _, _ = self.reply_setup()
        child = self.admitted(self.send(key='xp-child', parent=f'#{handle}'))
        status, out, err = self.run_cli('read', child, '--source-project', 'project')
        self.assertEqual((status, err), (0, ''), out)
        envelope = self.answers[-1]['envelope']
        self.assertEqual((envelope['parent'], envelope['parent_id']), (str(handle), target))
        self.assertNotIn('parent_project', envelope)
        lines = self.read_lines(out)
        keys = [line.split(':', 1)[0] for line in lines]
        self.assertEqual(keys[:len(adt_cli._READ_FIELDS)], list(adt_cli._READ_FIELDS))
        self.assertEqual(lines[len(adt_cli._READ_FIELDS):][:1], ['source_project: project'])
        self.assertIn(f'parent_id: {target}', lines)
        self.assertNotIn('parent_project', keys)

    def test_read_source_project_with_parent_project(self):
        target, handle, spelling, binding = self.reply_setup()
        foreign.ForeignInboxTests.allow_reply(self)
        reply = self.reply(binding, 'both-reply', parent=spelling)
        status, out, err = self.run_cli('read', reply, '--source-project', 'receiver', seat=self.planner())
        self.assertEqual((status, err), (0, ''), out)
        self.assertEqual(self.sent[-1], ('relay.read', {'relay_id': reply, 'source_project': 'receiver'}))
        self.assertEqual(self.answers[-1]['envelope']['parent_project'], 'project')
        lines = self.read_lines(out)
        self.assertEqual(lines[len(adt_cli._READ_FIELDS):][:2],
                         ['source_project: receiver', 'parent_project: project'])
        self.assertIn(f'parent_id: {target}', lines)

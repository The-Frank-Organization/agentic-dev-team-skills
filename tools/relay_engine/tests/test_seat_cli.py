"""The terminal command, with the real confirmation carrier and isolated stores."""
import base64
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime
from io import StringIO
from pathlib import Path
import runpy
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

from relay_engine import (
    act_lookup, adt_cli, api_client, api_seats, api_terminal, jcs, lifecycle_paths, operator_terminal,
    provisioning_cli, seat_cli, store_layout,
)
from relay_engine.api_principals import OperatorPrincipal
from relay_engine.tests import test_api_seats, test_api_service

ADT = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'adt'))
P = test_api_service.P
MAX = str(2**64 - 1)
ACT = 'operator.terminal-act'
CHALLENGE = 'operator.terminal-challenge'


def listed(index, generation='3'):
    return dict(seat_id=str(UUID(int=index + 1)), address='team.agent' + str(index),
                session=dict(generation=generation, signed_in_at='10000', host='codex'))


def answer(args, outcomes=None):
    return {'results': [
        dict(seat_id=row['seat_id'], outcome=status,
             ended_at='11000' if status == 'unseated' else None)
        for row, status in zip(args['seats'], outcomes or ['unseated'] * len(args['seats']), strict=True)
    ]}


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.seats = [listed(i) for i in range(3)]
        self.lines = []
        self.client = Mock()
        self.client.call.side_effect = self.read
        self.confirm = Mock(side_effect=lambda purpose, args, line: answer(args))

    def read(self, op, args):
        if op == 'engine.status':
            self.assertEqual(args, {})
            return {'projects': [dict(name='test', project_id=P, state='served')]}
        self.assertEqual((op, args), ('seat.list', {'project_id': P}))
        return {'seats': self.seats}

    def command(self, *indexes):
        self.lines.clear()
        return provisioning_cli.run_unseat(
            'test', ['team.agent' + str(i) for i in indexes],
            client=self.client, confirm=self.confirm, out=self.lines.append)

    def test_seat_unseat_command_parses(self):
        errors = StringIO()
        with (redirect_stderr(errors), redirect_stdout(StringIO()),
              patch.object(lifecycle_paths, 'console_target', return_value=lifecycle_paths.ConsoleTarget(
                  '/unused', self.client))):
            code = adt_cli.main(['seat', 'unseat', '--project', 'test', '--seat', 'team.agent0',
                                 '--seat', 'team.agent1'],
                                groups=(seat_cli.seat_group(confirm=lambda client, purpose, args, **kw: answer(args)),))
        self.assertEqual(code, 0, errors.getvalue())
        self.assertEqual(self.client.call.call_args_list[0].args, ('engine.status', {}))

    def test_unseat_command(self):
        self.assertEqual(self.command(9), 1)
        self.assertEqual(self.lines, ['No agent team.agent9 in project test. Nothing changed.',
                                     'Agents in this project: team.agent0, team.agent1, team.agent2'])
        self.seats[2]['session'] = None
        self.assertEqual(self.command(2), 0)
        self.assertEqual(self.lines, ['team.agent2 is not signed in, so there is nothing to unseat.',
                                      'Nothing changed.'])
        with patch.object(self.client, 'call', side_effect=api_client.EndpointUnavailable('not_performed')):
            self.assertEqual(self.command(0), 1)
            self.assertEqual(self.lines, ['I could not reach the engine. Nothing changed.',
                                          'Run adt engine status, then run this command again.'])
        with patch.object(self.client, 'call', side_effect=[self.read('engine.status', {}), self.refusal()]):
            self.assertEqual(self.command(0), 1)
            self.assertIn('adt engine start --project test', ' '.join(self.lines))
        self.confirm.assert_not_called()
        self.assertEqual(self.command(0, 1), 0)
        self.assertEqual(self.lines[0], 'Agents to unseat in project test:')
        self.assertEqual(self.lines[3:], [
            'Unseated team.agent0 and team.agent1.',
            'Their windows can no longer send relays, commit or merge as those agents, until each signs in again.',
            'Their seats keep their keys and their go-aheads, which pass to the next window that signs in.',
            "To seat a new window: run adt connect there with the seat's key."])

    def test_unseat_signed_out_selection(self):
        self.seats[0]['session'] = self.seats[2]['session'] = None
        self.assertEqual(self.command(2, 0), 0)
        self.assertEqual(self.lines, ['team.agent2 is not signed in, so there is nothing to unseat.',
                                     'team.agent0 is not signed in, so there is nothing to unseat.',
                                     'Nothing changed.'])
        self.confirm.assert_not_called()
        self.assertEqual(self.command(0, 1), 0)
        self.assertEqual(self.lines[0], 'team.agent0 is not signed in, so there is nothing to unseat.')
        self.assertFalse(any('Nothing changed' in line for line in self.lines))
        self.assertEqual(self.lines[3], 'Unseated team.agent1.')
        self.assertEqual(self.confirm.call_args.args[1]['seats'],
                         [dict(seat_id=self.seats[1]['seat_id'], generation='3')])

    def test_unseat_command_repeated_address(self):
        self.assertEqual(self.command(0, 0), 2)
        self.assertEqual(self.lines, ['team.agent0 is named twice. Nothing changed. Name each agent once.'])
        self.client.call.assert_not_called()
        self.confirm.assert_not_called()

    def test_unseat_args_match_listed_sessions(self):
        self.seats[1]['session']['generation'] = '102'
        for indexes, who in [((0,), 'team.agent0'), ((1, 0), '2 agents')]:
            self.client.reset_mock()
            self.assertEqual(self.command(*indexes), 0)
            self.assertEqual(self.client.call.call_count, 2)
            expected = [dict(seat_id=self.seats[i]['seat_id'],
                             generation=self.seats[i]['session']['generation']) for i in indexes]
            purpose, sent, line = self.confirm.call_args.args
            self.assertEqual((purpose, sent), ('seat_unseat', dict(project_id=P, seats=expected)))
            self.assertEqual(line, f'Unseat {who} in project test ({P}) in store {store_layout.production_root()}')

    def test_unseat_command_reads_wire_text(self):
        self.assertEqual(self.command(0), 0)
        self.assertEqual(self.confirm.call_args.args[1]['seats'][0]['generation'], '3')
        self.assertIn('signed in at ' + datetime.fromtimestamp(10).strftime('%H:%M'), self.lines[1])
        self.assertIn('from Codex', self.lines[1])

    def test_unseat_command_cancel(self):
        self.confirm.side_effect = operator_terminal.ActNotSent(None)
        self.assertEqual(self.command(0), 130)
        self.assertEqual(self.lines[-1], 'Not unseated: you cancelled. Nothing changed.')
        self.assertEqual([c.args[0] for c in self.client.call.call_args_list], ['engine.status', 'seat.list'])

    def assert_uncertain(self, *reasons):
        self.assertEqual(self.lines[2:], [
            'The engine did not confirm which agents were unseated.',
            *reasons,
            'Run this command again to see which agents are still signed in. It asks before it unseats anyone.'])
        for line in self.lines:
            self.assertNotIn('Nothing changed', line)
            self.assertNotIn('Not unseated', line)

    def test_unseat_command_lost_answer(self):
        def lost(op, args):
            if op == CHALLENGE:
                return dict(value='00' * 32, challenge_id='test', store_id=P)
            if op == ACT:
                raise api_client.EndpointUnavailable('endpoint_mismatch')
            return self.read(op, args)

        self.client.call.side_effect = lost
        self.confirm.side_effect = lambda purpose, args, line: ADT['confirm_with_service'](
            self.client, purpose, args, act_line=line, prove=lambda *_: b'signed', show=lambda _: None)
        self.assertEqual(self.command(0), 1)
        self.assertEqual(self.client.call.call_args.args[0], ACT)
        self.assert_uncertain('Reason: endpoint_mismatch.')
        self.confirm.side_effect = operator_terminal.ActAnswerLost('The answer was incomplete.')
        self.assertEqual(self.command(0), 1)
        self.assert_uncertain('Reason: The answer was incomplete.')

    def test_unseat_command_uncertain_result(self):
        self.confirm.side_effect = None
        for code, kind in [('E_API_UNAVAILABLE', 'runtime_not_ready'), ('E_API_INTERNAL', 'handler_fault')]:
            with self.subTest(kind=kind):
                self.confirm.return_value = api_client.ApiErrorValue(code, 'unavailable', {'kind': kind}, '')
                self.assertEqual(self.command(0), 1)
                self.assert_uncertain()

    def test_unseat_command_unusable_answer(self):
        self.confirm.side_effect = None
        for reply in (None, {}, {'results': []}, {'results': [None]},
                      {'results': [dict(seat_id='other', outcome='unseated')]},
                      {'results': [dict(seat_id=self.seats[0]['seat_id'], outcome='invalid')]}):
            with self.subTest(reply=reply):
                self.confirm.reset_mock()
                self.confirm.return_value = reply
                self.assertEqual(self.command(0), 1)
                self.assert_uncertain()
                self.confirm.assert_called_once()

    def test_unseat_command_read_failure(self):
        for op in ('engine.status', 'seat.list'):
            for failure in (api_client.LocalRefusal('ready_file_invalid'), api_client.EndpointUnavailable('unknown')):
                with self.subTest(op=op, failure=failure):
                    def read(name, args):
                        if name == op:
                            raise failure
                        return self.read(name, args)

                    self.client.call.side_effect = read
                    self.assertEqual(self.command(0), 1)
                    self.assertEqual(self.lines, ['I could not reach the engine. Nothing changed.',
                                                  'Run adt engine status, then run this command again.'])
                    self.confirm.assert_not_called()

    def test_unseat_command_challenge_failure(self):
        message = 'E_TERMINAL_LIMIT challenge_limit'
        for cause in (api_client.LocalRefusal('ready_file_invalid'), api_client.EndpointUnavailable('unknown'),
                      None, operator_terminal.OperatorCheckRefused('not_installed')):
            with self.subTest(cause=cause):
                def refuse(*args):
                    raise operator_terminal.ActNotSent(message) from cause

                self.confirm.side_effect = refuse
                self.assertEqual(self.command(0), 1)
                if isinstance(cause, operator_terminal.OperatorCheckRefused):
                    self.assertEqual(self.lines[2:], [
                        'Not unseated: E_TERMINAL_LIMIT challenge_limit. Nothing changed.',
                        'Check the operator settings and run this command again.'])
                elif cause is None:
                    self.assertEqual(self.lines[2:], [
                        'The engine did not start the confirmation (E_TERMINAL_LIMIT challenge_limit). Nothing changed.',
                        'Wait two minutes, then run this command again.',
                        'If it fails again, run adt engine status.'])
                else:
                    self.assertEqual(self.lines[2:], ['I could not reach the engine. Nothing changed.',
                                                      'Run adt engine status, then run this command again.'])

    @staticmethod
    def refusal():
        return api_client.ApiErrorValue('E_API_UNAVAILABLE', 'unavailable',
                                        {'kind': 'project_not_served', 'state': 'stopped'}, 'start_project')

    def test_unseat_command_act_refused(self):
        self.confirm.side_effect = None
        self.confirm.return_value = self.refusal()
        self.assertEqual(self.command(0), 1)
        text = ' '.join(self.lines[2:])
        self.assertEqual(self.lines[2:], [
            'Project test is stopped. Nothing changed.',
            'Run adt engine start --project test, then run this again.'])
        self.assertNotIn('Unseated', text)

    def test_unseat_terminal_mixed_generations(self):
        self.seats = [listed(i, '1' if i < 149 else MAX) for i in range(298)]
        self.assertEqual(self.command(*range(298)), 1)
        self.assertEqual(self.lines, ['These 298 agents do not fit in one confirmation.',
                                     'Nothing changed.', 'Unseat them in groups of at most 116.'])
        self.confirm.assert_not_called()
        for start in range(0, 298, 116):
            self.assertEqual(self.command(*range(start, min(start + 116, 298))), 0)
            self.assertLessEqual(len(jcs.jcs_encode(self.confirm.call_args.args[1])), 10240)
        self.assertEqual([len(c.args[1]['seats']) for c in self.confirm.call_args_list], [116, 116, 66])

    def test_unseat_command_results(self):
        for statuses in [('not_held',), ('session_changed', 'session_changed'),
                         ('unseated', 'not_held', 'session_changed')]:
            with self.subTest(statuses=statuses):
                f = test_api_seats.UnseatTests()
                self.addCleanup(f.doCleanups)
                f.setUp()
                session = f.fixture
                keys = [session.key] + [session.add_seat() for _ in statuses[1:]]
                for i, key in enumerate(keys):
                    session.success(f.sign(key, str(i)))
                self.seats = [dict(listed(i, '1'), seat_id=key['seat']) for i, key in enumerate(keys)]

                def change(purpose, args, line):
                    for i, (key, status) in enumerate(zip(keys, statuses)):
                        if status == 'not_held':
                            f.act(f.entry(key, 1))
                        if status == 'session_changed':
                            session.success(f.sign(key, 'new' + str(i)))
                    before = len(f.rows())
                    result = f.service.unseat(P, tuple(f.entry(k) for k in keys), f.terminal)
                    self.assertEqual(len(f.rows()) - before, statuses.count('unseated'))
                    return result

                self.confirm.side_effect = change
                self.assertEqual(self.command(*range(len(keys))), 0)
                after = self.lines[len(keys) + 1:]
                self.assertEqual(after[0], 'Unseated team.agent0.' if 'unseated' in statuses
                                 else 'No agent was unseated.')
                expected = []
                for i, status in enumerate(statuses):
                    if status == 'not_held':
                        expected.append(f'team.agent{i} is no longer signed in; nothing to unseat.')
                    if status == 'session_changed':
                        expected.append(f'The signed-in session for team.agent{i} changed. '
                                        'This command did not unseat it.')
                        expected.append('Run this command again to review the current session.')
                self.assertEqual(after[4 if 'unseated' in statuses else 1:], expected)
                self.assertEqual(len(session.rows('SELECT id FROM seat_sessions WHERE ended_at IS NULL')),
                                 statuses.count('session_changed'))

    def test_terminal_handler_forwards_verified_principal(self):
        f = test_api_seats.UnseatTests()
        self.addCleanup(f.doCleanups)
        f.setUp()

        def dispatch(operation, principal, args):
            self.assertEqual(operation, 'seat.unseat')
            return f.dispatch(args['seats'], principal, port=service)['result']

        service = api_seats.SeatService(None, lambda: 0, dispatch_terminal=dispatch)
        service.unseat = Mock(return_value={'results': []})
        acts = api_terminal.TerminalActs()
        acts.register_ports([service])
        handler, _ = acts.handler('seat_unseat')
        principal = OperatorPrincipal('terminal')
        handler(principal, dict(project_id=P, seats=[dict(seat_id=P, generation='3')]))
        self.assertIs(service.unseat.call_args.args[2], principal)

    def test_unseat_terminal_limit_is_terminal_only(self):
        f = test_api_seats.UnseatTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        request = [dict(seat_id=listed(i)['seat_id'], generation=MAX) for i in range(117)]
        with patch.object(f.service, 'unseat', return_value=answer({'seats': request})) as act:
            response = f.dispatch(request, f.page)
        self.assertEqual(len(response['result']['results']), 117)
        self.assertEqual(act.call_args.args[2], f.page)


class CarrierTests(unittest.TestCase):
    def setUp(self):
        f = self.fixture = test_api_service.ApiServiceTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.prove = Mock(return_value=b'signed')
        self.lines = []
        self.enterContext(patch.object(operator_terminal, '_verify_signature', return_value=None))

    def start(self):
        self.path, self.ready = self.fixture.start()
        self.client = api_client.ApiClient.open(api_client.read_ready_file(str(self.path)))
        self.addCleanup(self.client.close)
        self.service = self.fixture.service.operation_ports['seat.unseat']
        self.carrier = self.fixture.service.operation_ports[ACT]
        self.carrier._clock = lambda: 42

    def confirm(self, purpose, args, line):
        return ADT['confirm_with_service'](self.client, purpose, args, act_line=line,
                                            prove=self.prove, show=lambda _: None)

    def test_unseat_registered_result_bound(self):
        self.start()
        _, limit = self.carrier._acts.handler('seat_unseat')
        self.assertEqual(limit, 15807)
        args = dict(project_id=P, seats=[dict(seat_id=listed(i)['seat_id'], generation='1') for i in range(149)])
        for status in ('unseated', 'not_held', 'session_changed'):
            result = answer(args, [status] * 149)
            if status == 'unseated':
                for entry in result['results']:
                    entry['ended_at'] = MAX
                self.assertEqual(len(jcs.jcs_encode(result)), limit)
            self.assertLessEqual(len(jcs.jcs_encode(result)), limit)
            with patch.object(self.service, 'unseat', return_value=result):
                self.assertEqual(self.confirm('seat_unseat', args, 'Confirm'), result)

    def test_unseat_terminal_boundary(self):
        self.start()
        seats = [listed(i, MAX) for i in range(117)]
        request = dict(project_id=P, seats=[dict(seat_id=s['seat_id'], generation=MAX) for s in seats])

        def command(n):
            return provisioning_cli.run_unseat('service', [s['address'] for s in seats[:n]],
                                               client=self.client, confirm=self.confirm, out=self.lines.append)

        with (patch.object(self.service, 'list', return_value={'seats': [
                dict(s, team='team', team_instance_id=P, role=s['address'].split('.')[1], stood_down='false')
                for s in seats]}),
              patch.object(self.service, 'unseat', side_effect=lambda project, entries, principal:
                           answer({'seats': [dict(seat_id=e.seat_id) for e in entries]})) as act,
              patch.object(self.carrier, 'challenge', wraps=self.carrier.challenge) as challenge):
            self.assertEqual(command(117), 1)
            self.assertEqual(self.lines, ['These 117 agents do not fit in one confirmation.',
                                          'Nothing changed.', 'Unseat them in groups of at most 116.'])
            self.prove.assert_not_called()
            challenge.assert_not_called()
            self.assertEqual(command(116), 0)
            self.assertEqual(len(act.call_args.args[1]), 116)
            self.prove.assert_called_once()
            # Exercise the protocol limit independently of the command and client size checks.
            nonce = self.client.call(CHALLENGE, {})

            def send(args):
                return self.client.call(ACT, dict(challenge_id=nonce['challenge_id'], purpose='seat_unseat',
                    args_base64=base64.b64encode(jcs.jcs_encode(args)).decode('ascii'),
                    signature_base64=base64.b64encode(b'signed').decode('ascii')))

            self.assertEqual(send(request).cause['kind'], 'invalid_args')
            self.assertIn('result_base64', send(dict(request, seats=request['seats'][:1])))

    def test_unseat_ends_the_other_projects_session(self):
        f = self.fixture
        other, key = f._second_routed_project()
        self.start()
        for project, credential in ((P, f.keys['planner']), (other, key)):
            signed = f.connect(self.ready).call('session.sign-in', dict(
                credential, host='codex', host_session_id=project, operation_key=project))
            self.assertIn('result', signed)
        # Reproduce two pre-existing rows from before cross-project admission.
        with closing(store_layout.open_ledger(f.root, other)) as db, db:
            db.execute('UPDATE seat_sessions SET host_session_id=? WHERE ended_at IS NULL', (P,)).close()

        def lookup():
            reads = []
            for project in (P, other):
                with closing(store_layout.open_ledger(f.root, project)) as db:
                    reads.append(act_lookup.read_ledger(db, project, project, 'codex', P))
            return act_lookup.decide(reads, frozenset(), None)

        self.assertEqual(lookup().form, 'unanswerable')
        with (redirect_stdout(StringIO()), redirect_stderr(StringIO()),
              patch.object(lifecycle_paths, 'console_target',
                           return_value=lifecycle_paths.ConsoleTarget(str(self.path), self.client))):
            result = adt_cli.main(['seat', 'unseat', '--project', 'z-second', '--seat', 'second.planner'],
                                   groups=(seat_cli.seat_group(
                confirm=lambda client, purpose, args, **kw: ADT['confirm_with_service'](
                    client, purpose, args, prove=self.prove, show=lambda _: None, **kw)),))
        self.assertEqual(result, 0)
        found = lookup()
        self.assertEqual((found.form, found.project_id, found.seat_id), ('seat', P, 'planner'))

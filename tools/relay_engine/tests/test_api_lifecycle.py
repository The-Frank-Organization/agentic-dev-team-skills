"""Closed lifecycle statuses, principal boundaries and terminal registrations."""
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from relay_engine import api_platform, api_protocol, api_terminal, api_wire, operator_terminal, store_layout
from relay_engine.api_principals import OperatorPrincipal
from relay_engine import api_writer, lifecycle_state
from relay_engine.tests import test_api_writer

P = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
STOP = ('stopped', 'already_stopped', 'not_recorded', 'not_known')
START = ('started', 'not_stopped', 'started_not_served', 'still_stopped', 'not_known')


class FencedStartTests(test_api_writer.ProjectWriterFixture):
    join_writer = test_api_writer.JoinTests.join_writer
    wait_join = test_api_writer.JoinTests.wait_join

    def test_fenced_start_answers_started(self):
        from relay_engine.api_lifecycle import LifecycleService

        writer = self.join_writer(join=Mock())
        self.wait_join(writer.join_project(P), 'served')
        owner = writer.hold_for_job(P, 'J')
        self.assertEqual(writer.request_project_stop(P, self.principal), 'stopped')
        self.assertEqual(owner.relinquish(exit_proven=True), 'relinquished')
        lifecycle = LifecycleService(writer, None)
        acts = api_terminal.TerminalActs()
        acts.register_ports((lifecycle,))
        start, _ = acts.handler('project_start')
        with patch.object(writer, '_before_project_join') as publish:
            result = start(OperatorPrincipal('terminal'), {'project_id': P})
        publish.assert_called_once_with(writer)
        self.assertEqual(result, {'result': 'started'})
        self.assertFalse(self.stops(writer))
        self.wait_join(writer.join_project(P), 'held', kind='other', cause='new_folder')
        status = api_platform._engine_status({}, None, SimpleNamespace(lifecycle=lifecycle))
        project, = status['projects']
        self.assertEqual(project['state'], 'held')
        self.assertEqual(project['hold'], {'kind': 'other', 'cause': 'new_folder'})


class LifecycleOperationsTests(unittest.TestCase):
    def setUp(self):
        self.registry = api_platform.build_platform().registry

    def test_by_form(self):
        from relay_engine.api_lifecycle import make_by

        for purpose in ('engine_stop', 'engine_start', 'project_stop', 'project_start'):
            for surface in ('terminal', 'page'):
                self.assertEqual(make_by(purpose, surface), f'{purpose}|{surface}')
        for purpose, surface in (('engine_stop', 'instructed'), ('bad|purpose', 'page'),
                                 ('project_stop', 'frank_panel')):
            with self.assertRaises(ValueError):
                make_by(purpose, surface)

    def test_handlers_registered_for_three_purposes(self):
        from relay_engine.api_lifecycle import LifecycleService

        acts = api_terminal.TerminalActs()
        acts.register_ports((LifecycleService(Mock(), None),))
        self.assertEqual([name for name in operator_terminal.PURPOSES if acts.handler(name)],
                         ['engine_stop', 'project_stop', 'project_start'])
        self.assertIn('engine_start', operator_terminal.PURPOSES)
        self.assertIsNone(acts.handler('engine_start'))

    def test_project_act_answer_mapping(self):
        from relay_engine.api_lifecycle import LifecycleService

        store = Mock()
        lifecycle = LifecycleService(store, None)
        for mode, values in (('stop', STOP), ('start', START)):
            name = f'engine.project-{mode}'
            args = {'project_id': P}
            write = getattr(store, f'request_project_{mode}')
            acts = api_terminal.TerminalActs()
            acts.register_ports((lifecycle,))
            run, _ = acts.handler(f'project_{mode}')
            for value in values:
                with self.subTest(operation=name, value=value):
                    write.return_value = value
                    page = self.registry.handlers[name](args, OperatorPrincipal('page'),
                                                         SimpleNamespace(lifecycle=lifecycle))
                    terminal = run(OperatorPrincipal('terminal'), args)
                    frame = api_wire.encode_api_response({'request_id': '1', 'result': page},
                                                         self.registry, name, None)
                    self.assertEqual(json.loads(frame[4:])['result'], {'result': value})
                    self.assertEqual(terminal, page)
                    self.assertEqual(write.call_args.args, (P, f'project_{mode}|terminal'))
            with self.assertRaises(ValueError):
                api_wire.encode_api_response({'request_id': '1', 'result': {'result': 'outside'}},
                                             self.registry, name, None)
            write.return_value = 'outside'
            rejected = run(OperatorPrincipal('terminal'), args)
            self.assertEqual(rejected, api_protocol.ComponentRefusal('E_API_INTERNAL', 'handler_fault'))

    def test_service_projects_is_the_one_builder(self):
        from relay_engine.api_lifecycle import LifecycleService

        routes = [
            SimpleNamespace(project_id='z-id', name='Zulu', state='active'),
            SimpleNamespace(project_id='a-id', name='Alpha', state='active'),
            SimpleNamespace(project_id='m-id', name='Bravo', state='active'),
            SimpleNamespace(project_id='omit', name='Charlie', state='creating'),
        ]
        stops = [SimpleNamespace(project_id='a-id', scope='project',
                                 stopped_at='2001-02-03T04:05:06+00:00')]
        store = Mock()
        store.read_declared.side_effect = lambda _, read: read({'catalogue': 'snapshot'})
        view = frozenset({'z-id', 'a-id'}), {}
        store.project_view.return_value = view
        projection = api_platform.service_projects(routes, stops, *view)
        self.assertEqual(projection, [
            {'project_id': 'z-id', 'name': 'Zulu', 'state': 'served', 'stopped_since': None},
            {'project_id': 'a-id', 'name': 'Alpha', 'state': 'stopped', 'stopped_since': '2001-02-03T04:05:06Z'},
            {'project_id': 'm-id', 'name': 'Bravo', 'state': 'not_served_yet', 'stopped_since': None},
        ])
        with (patch.object(store_layout, 'project_routes', return_value=routes),
              patch.object(store_layout, 'open_stops', return_value=stops),
              patch.object(api_platform, 'service_projects', wraps=api_platform.service_projects) as builder):
            status = self.registry.handlers['engine.status'](
                {}, None, SimpleNamespace(lifecycle=LifecycleService(store, None)))
        store.project_view.assert_called_once_with()
        builder.assert_called_once_with(routes, stops, *view)
        self.assertEqual(status['projects'], projection)

    def test_status_hold_pairs(self):
        routes = [SimpleNamespace(project_id=p, name=p, state='active') for p in ('s', 'q', 'p', 'n')]
        stops = [SimpleNamespace(scope='project', project_id='s', stopped_at='2001-02-03T04:05:06Z')]
        hold = api_writer.Hold('seal', 'pointer_unset')
        holds = dict.fromkeys(('s', 'q', 'p'), hold)
        with self.assertRaises(TypeError):
            api_platform.service_projects(routes, stops, {'q'})
        rows = api_platform.service_projects(routes, stops, {'q'}, holds)
        self.assertEqual([row['state'] for row in rows], ['stopped', 'served', 'held', 'not_served_yet'])
        self.assertEqual([row['project_id'] for row in rows if 'hold' in row], ['p'])
        self.assertEqual(rows[2]['hold'], {'kind': 'seal', 'cause': 'pointer_unset'})
        del holds['p']
        for served, expected in ((set(), 'not_served_yet'), ({'p'}, 'served')):
            row = api_platform.service_projects(routes, stops, served, holds)[2]
            self.assertEqual(row['state'], expected)
            self.assertNotIn('hold', row)

    def test_status_project_hold_not_store_hold(self):
        store = Mock()
        store.project_view.return_value = (frozenset(), {P: api_writer.Hold('other', 'restore_held')})
        route = SimpleNamespace(project_id=P, name='alpha', state='active')
        with patch.object(api_platform, 'project_snapshot', return_value=([route], [])):
            result = api_platform._engine_status({}, None, SimpleNamespace(lifecycle=SimpleNamespace(store=store)))
        self.assertEqual(result['held_causes'], [])
        self.assertEqual(result['projects'][0]['state'], 'held')
        held = lifecycle_state._ordinary('running', 'Running', store='held', pid=1, causes=('store_job_open',))
        self.assertEqual(lifecycle_state.state_json(held)['held_causes'], ['store_job_open'])
        self.assertEqual(lifecycle_state.state_json(held)['projects'], [])

    def test_status_hold_wire(self):
        status = lifecycle_state.state_json(lifecycle_state._ordinary('running', 'Running', pid=1, store='serving'))
        row = {'project_id': P, 'name': 'alpha', 'state': 'held', 'stopped_since': None}
        status['projects'].append(row)

        def encode(kind, cause):
            row['hold'] = {'kind': kind, 'cause': cause}
            frame = api_wire.encode_api_response({'request_id': '1', 'result': status},
                                                 self.registry, 'engine.status', None)
            self.assertEqual(json.loads(frame[4:])['result'], status)

        limit = 'a' * 64 + ':' + 'A_' * 64
        encode('seal', 'folder_unusable')
        encode('other', 'report_unconfirmed:ID-123')
        encode('other', limit)
        for kind, cause in (('unknown', 'held'), ('other', 'A'), ('seal', 'aé'), ('other', limit + 'x'),
                            ('other', 'a:'), ('seal', 'a' * 65), ('other', 'a:b:c')):
            with self.subTest(kind=kind, cause=cause), self.assertRaises(ValueError):
                encode(kind, cause)

    def test_status_hold_round_trip(self):
        status = lifecycle_state.state_json(lifecycle_state._ordinary('running', 'Running', pid=1, store='serving'))
        hold = {'kind': 'other', 'cause': 'reservation_unresolved'}
        row = {'project_id': P, 'name': 'alpha', 'state': 'held', 'stopped_since': None, 'hold': hold}
        status['projects'].append(row)
        causes, projects = lifecycle_state._running_fields(status, 1)
        read = lifecycle_state._ordinary('running', 'Running', pid=1, store='serving', causes=causes, projects=projects)
        self.assertEqual(lifecycle_state.state_json(read), status)
        with self.assertRaises(ValueError):
            lifecycle_state.ProjectLine(P, 'alpha', 'held', None)
        for other in ('served', 'stopped', 'not_served_yet'):
            with self.subTest(state=other), self.assertRaises(ValueError):
                lifecycle_state.ProjectLine(P, 'alpha', other, None, hold)

    def test_engine_acts_wire_spelling(self):
        for name, literal in (
                ('engine.stop', b'{"request_id":"1","result":{"result":"stopping"}}'),
                ('engine.project-stop', b'{"request_id":"1","result":{"result":"stopped"}}'),
                ('engine.project-start', b'{"request_id":"1","result":{"result":"started"}}')):
            with self.subTest(operation=name):
                encoded = api_wire.encode_api_response(json.loads(literal), self.registry, name, None)
                self.assertEqual(encoded[4:], literal)
                with self.assertRaises(ValueError):
                    api_wire.encode_api_response({'request_id': '1', 'result': {'result': True}},
                                                 self.registry, name, None)

    def test_page_principal_only(self):
        port = Mock()
        for name, args in (('engine.stop', {}), ('engine.project-stop', {'project_id': P}),
                           ('engine.project-start', {'project_id': P})):
            for principal in (None, OperatorPrincipal('terminal'), OperatorPrincipal('frank_panel')):
                outcome = self.registry.handlers[name](args, principal, port)
                self.assertEqual(outcome, api_protocol.ComponentRefusal('E_API_AUTH', 'not_signed_in'))
        self.assertEqual(port.mock_calls, [])

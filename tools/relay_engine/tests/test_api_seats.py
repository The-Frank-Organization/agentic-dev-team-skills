"""Seat list and operator unseat contracts."""
import ast
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import FrozenInstanceError, replace
from importlib.util import find_spec
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from threading import Barrier, Event
import unittest
from unittest.mock import Mock, patch

from relay_engine import (
    api_compose, api_platform, api_protocol, api_schema, api_submit, api_wire,
    api_seats, api_writer, lifecycle_outbox, schema, store_layout,
)
from relay_engine.api_principals import OperatorPrincipal
from relay_engine.tests import test_api_sessions as session_cases


class SeatListTests(unittest.TestCase):
    def seats(self):
        self.assertIsNotNone(find_spec('relay_engine.api_seats'), 'seat.list component missing')
        from relay_engine import api_seats
        return api_seats

    def ledger(self):
        db = sqlite3.connect(':memory:', isolation_level=None)
        self.addCleanup(db.close)
        schema.init_v3(db)
        db.execute('PRAGMA foreign_keys=ON')
        db.executescript("""
            INSERT INTO projects (id,name,created_at) VALUES ('p','Project',1);
            INSERT INTO team_instances (id,project_id,name,level,opened_at,opened_by,closed_at)
                VALUES ('t','p','alpha','pair',1,'operator',NULL),
                       ('old','p','alpha','pair',1,'operator',2),
                       ('b','p','beta','pair',1,'operator',NULL);
            INSERT INTO seats VALUES ('a','b','planner','vacant'),
                                     ('y','t','planner','stood-down'),
                                     ('z','t','implementer','occupied'),
                                     ('x','old','planner','stood-down');
            INSERT INTO seat_occupants VALUES ('occ','z','key','verifier',1,NULL),
                                              ('prior','y','prior-key','verifier',1,5);
            INSERT INTO seat_sessions
                (id,seat_id,occupant_id,host,host_session_id,generation,signed_in_at,last_seen_at,ended_at)
                VALUES ('one','y','prior','other','ended',1,2,3,4),
                       ('two','z','occ','codex','private',3,1700000000000,1700000000100,NULL);
        """)
        return db

    def port(self):
        store = Mock(spec=['read_declared', 'served_projects', 'project_view', 'store_id', 'read', 'submit',
                           'ledger_file'])
        store.store_id.return_value = 'store'
        store.served_projects.return_value = frozenset({'p'})
        store.project_view.return_value = (frozenset({'p'}), {})
        store.read_declared.side_effect = lambda declared, fn: fn({'catalogue': object()})
        db = self.ledger()
        store.read.side_effect = lambda project_id, fn: fn(db)
        routes = [SimpleNamespace(project_id=k, name=k, state='inactive' if k == 'i' else 'active')
                  for k in ('p', 's', 'n', 'i')]
        stops = [SimpleNamespace(scope='project', project_id='s', stopped_at='2026-01-01T00:00:00+00:00')]
        self.enterContext(patch.object(store_layout, 'project_routes', return_value=routes))
        self.enterContext(patch.object(store_layout, 'open_stops', return_value=stops))
        return store

    def test_seat_list_shape(self):
        seats = self.seats()
        entries = seats.list_seats(self.ledger())
        self.assertEqual(entries, (
            seats.SeatEntry('z', 't', 'alpha', 'implementer', 'alpha.implementer', False,
                            seats.SeatSession(3, 'codex', 1700000000000)),
            seats.SeatEntry('y', 't', 'alpha', 'planner', 'alpha.planner', True, None),
            seats.SeatEntry('a', 'b', 'beta', 'planner', 'beta.planner', False, None),
        ))
        with self.assertRaises(FrozenInstanceError):
            entries[0].role = 'planner'
        with self.assertRaises(FrozenInstanceError):
            entries[0].session.host = 'other'
        answer = seats.seat_list_answer(entries)
        self.assertEqual(set(answer), {'seats'})
        self.assertEqual([e['address'] for e in answer['seats']],
                         ['alpha.implementer', 'alpha.planner', 'beta.planner'])
        for item in answer['seats']:
            self.assertEqual(set(item), {'seat_id', 'team_instance_id', 'team', 'role',
                                         'address', 'stood_down', 'session'})
            if item['session'] is not None:
                self.assertEqual(set(item['session']), {'host', 'generation', 'signed_in_at'})

    def test_seat_list_wire_spelling(self):
        seats = self.seats()
        result = seats.seat_list_answer(seats.list_seats(self.ledger())[:2])
        self.assertEqual(result, {'seats': [
            {'seat_id': 'z', 'team_instance_id': 't', 'team': 'alpha', 'role': 'implementer',
             'address': 'alpha.implementer', 'stood_down': 'false',
             'session': {'generation': '3', 'host': 'codex', 'signed_in_at': '1700000000000'}},
            {'seat_id': 'y', 'team_instance_id': 't', 'team': 'alpha', 'role': 'planner',
             'address': 'alpha.planner', 'stood_down': 'true', 'session': None},
        ]})
        registry = api_platform.build_platform().registry
        response = {'request_id': '1', 'result': result}
        api_wire.encode_api_response(response, registry, 'seat.list', None)
        held, down = result['seats']
        for target, update in ((down, {'stood_down': True}), (held['session'], {'generation': 3})):
            with self.subTest(update=update), patch.dict(target, update):
                with self.assertRaisesRegex(ValueError, 'invalid_response'):
                    api_wire.encode_api_response(response, registry, 'seat.list', None)

    def test_seat_list_refusals_through_the_port(self):
        port = self.port()
        service = self.seats().SeatService(port, lambda: 1)
        for project, state in (('absent', None), ('i', None), ('s', 'stopped'), ('n', 'not_served_yet')):
            with self.subTest(project=project):
                refusal = service.list(project)
                self.assertIsInstance(refusal, api_protocol.ComponentRefusal)
                self.assertEqual(refusal.code, 'E_API_UNAVAILABLE' if state else 'E_API_NOT_FOUND')
                self.assertEqual(refusal.cause_kind, 'project_not_served' if state else 'project_unknown')
                self.assertEqual(refusal.payload, {'state': state} if state else None)
                port.read.assert_not_called()
                port.submit.assert_not_called()
                port.ledger_file.assert_not_called()

    def test_unseat_classification_before_submit(self):
        port = self.port()
        service = self.seats().SeatService(port, lambda: 1)
        for project, state in (('absent', None), ('i', None), ('s', 'stopped'), ('n', 'not_served_yet')):
            with self.subTest(project=project):
                refusal = service.unseat(project, (api_seats.UnseatEntry('seat', 1),),
                                         OperatorPrincipal('terminal'))
                self.assertIsInstance(refusal, api_protocol.ComponentRefusal)
                self.assertEqual(refusal.code, 'E_API_UNAVAILABLE' if state else 'E_API_NOT_FOUND')
                self.assertEqual(refusal.cause_kind, 'project_not_served' if state else 'project_unknown')
                self.assertEqual(refusal.payload, {'state': state} if state else None)
                port.read.assert_not_called()
                port.submit.assert_not_called()
                port.ledger_file.assert_not_called()

    def test_seats_classify_held(self):
        port = self.port()
        port.project_view.return_value = (frozenset(), {'p': api_writer.Hold('other', 'reservation_unresolved')})
        decision = self.seats().SeatService(port, lambda: 1).classify('p')
        port.project_view.assert_called_once_with()
        self.assertEqual(decision.cause_kind, 'project_not_served')
        self.assertEqual(decision.payload, {'state': 'held'})

    def test_project_not_served_wire(self):
        registry = api_platform.build_platform().registry
        for state in ('stopped', 'not_served_yet', 'held'):
            error = api_protocol.api_error(registry, 'project_not_served', state=state)
            self.assertEqual(error['code'], 'E_API_UNAVAILABLE')
            self.assertEqual(error['cause'], {'kind': 'project_not_served', 'state': state})
            response = {'request_id': '1', 'error': error}
            api_wire.encode_api_response(response, registry, 'seat.list', None)
            for invalid in ({'state': 'served'}, {'extra': 'field'}):
                with self.subTest(state=state, invalid=invalid), patch.dict(error['cause'], invalid):
                    with self.assertRaisesRegex(ValueError, 'invalid_response'):
                        api_wire.encode_api_response(response, registry, 'seat.list', None)

    def test_status_and_seats_share_states(self):
        port = self.port()
        platform = SimpleNamespace(lifecycle=SimpleNamespace(store=port))
        projects = api_platform._engine_status({}, None, platform)['projects']
        self.assertEqual([row['state'] for row in projects], ['served', 'stopped', 'not_served_yet'])
        service = self.seats().SeatService(port, lambda: 1)
        for row in projects:
            decision = service.classify(row['project_id'])
            if row['state'] == 'served':
                self.assertEqual(decision, row)
            else:
                self.assertEqual(decision.cause_kind, 'project_not_served')
                self.assertEqual(decision.payload, {'state': row['state']})

    def test_seats_have_no_second_state_builder(self):
        seats = self.seats()
        tree = ast.parse(Path(seats.__file__).read_text(encoding='utf-8'))
        names = {node.name.split('.')[-1] for node in ast.walk(tree) if isinstance(node, ast.alias)}
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                names.add(getattr(node.func, 'attr', getattr(node.func, 'id', None)))
        self.assertFalse(names & {'open_stops', 'project_routes'})
        self.assertIn('service_projects', names)

    def test_page_allowlists_exact(self):
        from relay_engine import api_operator_bridge as bridge
        self.assertEqual(bridge._PAGE_READS, {
            'queue.list', 'queue.get', 'project.settings.get', 'engine.status', 'checkout.list'})
        self.assertEqual(bridge._PAGE_OPERATIONS, {
            'checkout.forget', 'checkout.register', 'checkout.unregister', 'queue.allows', 'queue.context', 'queue.revoke', 'queue.answer', 'queue.dismiss', 'queue.open',
            'queue.dismiss-all', 'project.settings.set', 'engine.stop',
            'engine.project-stop', 'engine.project-start'})

    def test_list_stood_down_open_session(self):
        db = self.ledger()
        db.execute("UPDATE seats SET state='stood-down' WHERE id='z'")
        entry = self.seats().list_seats(db)[0]
        self.assertTrue(entry.stood_down)
        self.assertEqual(entry.session, self.seats().SeatSession(3, 'codex', 1700000000000))

    def test_list_classify_unavailable(self):
        port = self.port()
        port.read_declared.side_effect = api_writer.WriterUnavailable('closed')
        self.assertEqual(self.seats().SeatService(port, lambda: 1).list('p'),
                         api_protocol.ComponentRefusal('E_API_UNAVAILABLE', 'runtime_not_ready'))
        port.read.assert_not_called()

    def test_list_read_unavailable(self):
        port = self.port()
        port.read.side_effect = api_writer.WriterUnavailable('project_not_served')
        self.assertEqual(self.seats().SeatService(port, lambda: 1).list('p'),
                         api_protocol.ComponentRefusal('E_API_UNAVAILABLE', 'runtime_not_ready'))
        port.read.assert_called_once_with('p', self.seats().list_seats)

    def test_operations_compile(self):
        components = api_platform.platform_components()
        others = tuple(c for c in components if c.owner != 'seats')
        base = api_compose.compose_components(others)
        build = api_platform.build_platform()
        self.assertEqual(dict(build.composition.owners), dict(base.owners) | {'seat.list': 'seats', 'seat.unseat': 'seats'})
        op = build.registry.operation('seat.list')
        self.assertEqual((op.principal, op.effect), ('unsigned', 'pure_observation'))
        act = build.registry.operation('seat.unseat')
        self.assertEqual((act.principal, act.effect, act.retry, act.browser_get),
                         ('operator', 'operator_confirmed_act', 'none', 'none'))
        component, = (c for c in components if c.owner == 'seats')
        with self.assertRaisesRegex(api_compose.CompositionError, 'duplicate_owner'):
            api_compose.compose_components(others + (replace(component, owner='platform'),))
        graph = component.definitions
        duplicate = next(t for t in base.definitions.types if t.name == 'OpaqueId')
        changed = replace(component, definitions=replace(graph, types=graph.types + (duplicate,)))
        with self.assertRaisesRegex(api_compose.CompositionError, 'duplicate_type'):
            api_compose.compose_components(others + (changed,))

    def test_seat_operations_dispatch_through_build_platform(self):
        build = api_platform.build_platform()
        self.assertIn('seats', build.composition.port_factories)
        context = api_submit.ServiceContext(self.port(), lambda: 1, 'store')
        service = build.composition.port_factories['seats'](context)
        self.assertIsInstance(service, self.seats().SeatService)
        registry = build.registry
        runtime = api_protocol.RuntimeContext('store', 'isolated', 'runtime', '3.0.0', 'a' * 64, True,
                                              {'3.0': api_schema.export_schema(registry, '3.0')})
        connect = api_wire.ApiRequest('1', 'protocol.connect', {'supported': {'min': '3.0', 'max': '3.0'}})
        state = api_protocol.dispatch_discovery(api_protocol.initial_connection_state(), connect,
                                                runtime, registry).state
        request = api_wire.ApiRequest('2', 'seat.list', {'project_id': 'p'})
        observed = Mock(wraps=service)
        response = api_protocol.dispatch_api(state, request, runtime, registry, {'seat.list': observed}).response
        observed.list.assert_called_once_with('p')
        context.port.read.assert_called_once_with('p', self.seats().list_seats)
        self.assertEqual(len(response['result']['seats']), 3)
        context.port.submit.assert_not_called()
        principal = OperatorPrincipal('terminal')
        args = {'project_id': 'p', 'seats': [{'seat_id': 'z', 'generation': '3'}]}
        request = api_wire.ApiRequest('3', 'seat.unseat', args)
        context.port.ledger_file.return_value = 'ledger'
        context.port.submit.return_value = api_writer.JobOutcome(True, ())
        response = api_protocol.dispatch_api(state, request, runtime, registry,
                                             {'seat.unseat': observed}, principal=principal).response
        self.assertIn('result', response)
        observed.unseat.assert_called_once_with('p', (api_seats.UnseatEntry('z', 3),), principal)
        context.port.submit.assert_called_once()



class UnseatTests(unittest.TestCase):
    def setUp(self):
        # Use the session suite's isolated catalogue, served writer and real sign-in path.
        self.fixture = f = session_cases.SessionTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.project = session_cases.P
        self.writer = f.writer
        self.service = api_seats.SeatService(self.writer, lambda: 4000)
        self.terminal = OperatorPrincipal('terminal')
        self.page = OperatorPrincipal('page')

    def sign(self, key=None, operation='initial'):
        return self.fixture.call(args=self.fixture.args(key, operation))

    def entry(self, key=None, generation=1):
        return api_seats.UnseatEntry((key or self.fixture.key)['seat'], generation)

    def job(self, *entries, **options):
        return api_seats.UnseatJob(frozenset({self.writer.ledger_file(self.project)}),
                                   self.project, entries, 'terminal', 4000, **options)

    def act(self, *entries, principal=None):
        return self.service.unseat(self.project, entries, principal or self.terminal)

    def rows(self):
        return self.writer.read(self.project, lambda db: lifecycle_outbox.read_after(
            db, self.project, 0, limit=100))

    def snapshot(self):
        return {table: self.fixture.rows('SELECT * FROM ' + table)
                for table in ('seat_sessions', 'seat_occupants', 'seats', 'team_instances',
                              'slips', 'lifecycle_outbox')}

    def changes(self):
        outcome = self.writer.submit(self.project, self.fixture.job(
            lambda db: api_writer.JobOutcome(False, db.total_changes)))
        return outcome.value

    def dispatch(self, seats, principal, *, port=None, state=None):
        f = self.fixture
        state = state or f.connection()
        args = {'project_id': self.project, 'seats': seats}
        request = api_wire.ApiRequest(str(state.last_request_id + 1), 'seat.unseat', args)
        response = api_protocol.dispatch_api(state, request, f.runtime, f.registry,
                                             {'seat.unseat': port or self.service},
                                             principal=principal).response
        api_wire.encode_api_response(response, f.registry, 'seat.unseat', None)
        return response

    def test_unseat_ends_named_session(self):
        f = self.fixture
        first = self.sign()
        signed = f.success(first)
        before = self.snapshot()
        self.assertEqual(self.act(self.entry()), {'results': [
            {'seat_id': signed['seat_id'], 'outcome': 'unseated', 'ended_at': '4000'}]})
        after = self.snapshot()
        for table in ('seat_occupants', 'seats', 'team_instances', 'slips'):
            self.assertEqual(before[table], after[table])
        self.assertEqual(f.rows('SELECT ended_at FROM seat_sessions'), [(4000,)])
        f.refusal(f.call('session.end', f.end_args(signed), first.state), 'session_not_current')
        self.assertEqual(f.success(self.sign(operation='next'))['generation'], '2')

    def test_unseat_same_end_state_as_session_end(self):
        f = self.fixture
        first = self.sign()
        signed = f.success(first)
        # Copy the exact row, including its generated id, before the two paths diverge.
        with closing(store_layout.open_ledger(f.root, self.project)) as db, closing(sqlite3.connect(':memory:')) as twin:
            from relay_engine.queries import set_doorbell_state_step

            with db:
                set_doorbell_state_step(db, signed['session_id'], 'armed', 'backlog', 3000)
            db.backup(twin)
            twin.execute('BEGIN IMMEDIATE')
            self.assertTrue(self.job(self.entry()).run(twin).commit)
            twin.commit()
            f.success(f.call('session.end', f.end_args(signed), first.state))
            cursor = twin.execute('SELECT * FROM seat_sessions')
            cols = [c[0] for c in cursor.description]
            expected = dict(zip(cols, f.rows('SELECT * FROM seat_sessions')[0]))
            actual = dict(zip(cols, cursor.fetchone()))
            self.assertIsNotNone(expected.pop('ended_at'))
            self.assertEqual(actual.pop('ended_at'), 4000)
            self.assertEqual(actual, expected)

    def test_unseat_generation_guard(self):
        self.fixture.success(self.sign())
        self.fixture.success(self.sign(operation='next'))
        before = self.snapshot()
        for g in (1, 2**64 - 1):
            self.assertEqual(self.act(self.entry(generation=g)), {'results': [
                {'seat_id': self.fixture.key['seat'], 'outcome': 'session_changed', 'ended_at': None}]})
        self.assertEqual(before, self.snapshot())

    def mixed(self):
        f = self.fixture
        vacant, newer = f.add_seat(), f.add_seat()
        f.success(self.sign())
        f.success(self.sign(newer, 'second'))
        f.success(self.sign(newer, 'third'))
        return self.entry(newer), self.entry(), self.entry(vacant)

    def test_unseat_outcomes_and_one_transaction(self):
        entries = self.mixed()
        before = self.snapshot()
        inserted = []

        def append(conn, **kwargs):
            if inserted:
                raise RuntimeError('second append')
            inserted.append(lifecycle_outbox.append_unseat_row(conn, **kwargs))

        job = self.job(self.entry(), replace(entries[0], generation=2), append=append)
        with self.assertRaisesRegex(RuntimeError, 'second append'):
            self.writer.submit(self.project, job)
        self.assertEqual(len(inserted), 1)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(self.rows(), ())
        phases = []
        # Measure the ledger job alone. The separate catalogue read also emits 'began'.
        self.fixture.phase = phases.append
        try:
            outcome = self.writer.submit(self.project, self.job(*entries))
        finally:
            self.fixture.phase = None
        self.assertTrue(outcome.commit)
        result = api_seats.unseat_answer(outcome.value)
        self.assertEqual(result['results'], [
            {'seat_id': entry.seat_id, 'outcome': outcome, 'ended_at': end}
            for entry, outcome, end in zip(entries, ('session_changed', 'unseated', 'not_held'),
                                           (None, '4000', None))])
        self.assertEqual(phases.count('began'), 1)
        self.assertEqual(len(self.rows()), 1)

    def test_unseat_record_per_unseated(self):
        entries = self.mixed()
        last = self.fixture.add_seat()
        self.fixture.success(self.sign(last, 'last'))
        self.act(*entries, self.entry(last), principal=self.page)
        rows = self.rows()
        self.assertEqual(len(rows), 2)
        for row, key in zip(rows, (self.fixture.key, last)):
            self.assertIsInstance(row, lifecycle_outbox.UnseatRow)
            self.assertEqual((row.subkind, row.seat_id, row.generation, row.committed_at_ms,
                              row.surface, row.carrying_seat_id, row.instruction_relay_id),
                             (lifecycle_outbox.UNSEAT_SUBKIND, key['seat'], 1, 4000, 'page', None, None))

    def test_unseat_repeat_writes_nothing(self):
        self.fixture.success(self.sign())
        entry = self.entry()
        self.act(entry)
        before, count = self.snapshot(), self.changes()
        self.assertEqual(self.act(entry), {'results': [
            {'seat_id': entry.seat_id, 'outcome': 'not_held', 'ended_at': None}]})
        self.assertEqual(self.changes(), count)
        self.assertEqual(self.snapshot(), before)

    def test_unseat_stood_down_seat(self):
        self.fixture.success(self.sign())
        with closing(store_layout.open_ledger(self.fixture.root, self.project)) as db, db:
            db.execute("UPDATE seats SET state='stood-down'")
        self.assertEqual(self.act(self.entry())['results'][0]['outcome'], 'unseated')
        self.assertEqual(self.fixture.rows('SELECT ended_at FROM seat_sessions'), [(4000,)])

    def test_unseat_known_then_unknown_writes_nothing(self):
        f = self.fixture
        other = f.add_seat()
        f.success(self.sign())
        f.success(self.sign(other, 'second'))
        before, count = self.snapshot(), self.changes()
        result = self.act(self.entry(), api_seats.UnseatEntry('missing', 1), self.entry(other))
        self.assertEqual(result, api_protocol.ComponentRefusal('E_API_NOT_FOUND', 'seat_unknown'))
        self.assertEqual(self.changes(), count)
        self.assertEqual(self.snapshot(), before)

    def test_unseat_refusals_write_nothing(self):
        f = self.fixture
        f.success(self.sign())
        other = f.add_project('bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb')
        entry = self.entry()
        item = {'seat_id': entry.seat_id, 'generation': '1'}
        before, count = self.snapshot(), self.changes()
        store = Mock(wraps=self.writer)
        service = api_seats.SeatService(store, lambda: 4000)
        for seats in ([], [item, item], [dict(item, generation='0')]):
            error = self.dispatch(seats, self.terminal, port=service)['error']
            self.assertEqual(error['cause'], {'kind': 'invalid_args'})
        self.assertEqual(store.mock_calls, [])
        self.assertEqual(self.act(self.entry(other)).cause_kind, 'seat_unknown')
        self.assertEqual(self.changes(), count)
        self.assertEqual(self.snapshot(), before)
        with closing(store_layout.open_ledger(f.root, self.project)) as db, db:
            db.execute("UPDATE team_instances SET closed_at=3500 WHERE id='team'")
            db.execute("INSERT INTO team_instances(id,project_id,name,level,opened_at,opened_by)"
                       " VALUES ('new',?,'test','pair',3600,'operator')", (self.project,))
        before = self.snapshot()
        self.assertEqual(self.act(entry).cause_kind, 'seat_unknown')
        self.assertEqual(self.changes(), count)
        self.assertEqual(self.snapshot(), before)

    def test_unseat_principals(self):
        f = self.fixture
        signed = self.sign()
        f.success(signed)
        item = {'seat_id': self.entry().seat_id, 'generation': '1'}
        store = Mock(wraps=self.writer)
        service = api_seats.SeatService(store, lambda: 4000)
        for principal in (OperatorPrincipal('frank_panel'), signed.state.binding, None):
            self.assertEqual(service.unseat(self.project, (self.entry(),), principal).cause_kind,
                             'not_signed_in')
        for principal in (OperatorPrincipal('frank_panel'), None):
            refusal = self.dispatch([item], principal, state=signed.state, port=service)
            self.assertEqual(refusal['error']['cause']['kind'], 'not_signed_in')
        self.assertEqual(store.mock_calls, [])
        for principal in (self.terminal, self.page):
            self.assertIsNone(api_seats.admit_principal(principal, False))
            self.assertIsNotNone(api_seats.admit_principal(principal, True))
            answer = self.dispatch([item], principal)
            expected = 'unseated' if principal == self.terminal else 'not_held'
            self.assertEqual(answer['result']['results'][0]['outcome'], expected)

    def test_unseat_wire_spelling(self):
        f = self.fixture
        for i in range(3):
            f.success(self.sign(operation='sign-' + str(i)))
        vacant = f.add_seat()
        held = f.key['seat']
        store = Mock(wraps=self.writer)
        service = api_seats.SeatService(store, lambda: 4000)
        bad = (b'{"request_id":"2","op":"seat.unseat","args":{"project_id":"p",'
               b'"seats":[{"seat_id":"x","generation":3}]}}')
        self.assertIsInstance(api_wire.decode_api_frame(bad, f.registry), api_wire.ProtocolRefusal)
        item = {'seat_id': held, 'generation': '3'}
        error = self.dispatch([dict(item, generation='0')], self.terminal, port=service)['error']
        self.assertEqual(error['cause']['kind'], 'invalid_args')
        self.assertEqual(store.mock_calls, [])
        answer = self.dispatch([item, {'seat_id': vacant['seat'], 'generation': '1'}],
                               self.terminal, port=service)
        job = store.submit.call_args.args[1]
        self.assertEqual(job.seats[0].generation, 3)
        self.assertIs(type(job.seats[0].generation), int)
        self.assertEqual(answer['result'], {'results': [
            {'seat_id': held, 'outcome': 'unseated', 'ended_at': '4000'},
            {'seat_id': vacant['seat'], 'outcome': 'not_held', 'ended_at': None}]})
        answer['result']['results'][0]['ended_at'] = 4000
        with self.assertRaisesRegex(ValueError, 'invalid_response'):
            api_wire.encode_api_response(answer, f.registry, 'seat.unseat', None)

    def test_unseat_submits_declared_ledger(self):
        other = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'
        key = self.fixture.add_project(other)
        store = Mock(wraps=self.writer)
        service = api_seats.SeatService(store, lambda: 4000)
        answer = service.unseat(other, (self.entry(key),), self.terminal)
        self.assertEqual(answer['results'][0]['outcome'], 'not_held')
        store.ledger_file.assert_called_once_with(other)
        project, job = store.submit.call_args.args
        self.assertEqual(project, other)
        self.assertEqual(job.files, frozenset({self.writer.ledger_file(other)}))
        before = self.snapshot()
        with self.assertRaises(api_writer.UndeclaredFile):
            self.writer.submit(self.project, job)
        self.assertEqual(self.snapshot(), before)

    def test_unseat_writer_faults_not_results(self):
        for stage in ('ledger_file', 'submit'):
            for stopped in (False, True):
                with self.subTest(stage=stage, stopped=stopped):
                    store = Mock(wraps=self.writer)
                    service = api_seats.SeatService(store, lambda: 4000)
                    failure = api_writer.WriterUnavailable('project_not_served')
                    getattr(store, stage).side_effect = failure
                    refusal = api_protocol.ComponentRefusal('E_API_UNAVAILABLE', 'project_not_served',
                                                             {'state': 'stopped'})
                    with patch.object(service, 'classify', side_effect=[{}, refusal if stopped else {}]) as classify:
                        result = service.unseat(self.project, (self.entry(),), self.terminal)
                    self.assertEqual(classify.call_count, 2)
                    self.assertEqual(result, refusal if stopped else api_protocol.ComponentRefusal(
                        'E_API_UNAVAILABLE', 'runtime_not_ready'))
        for reason in ('busy', 'closed', 'rollback_failed', 'indeterminate'):
            store = Mock(wraps=self.writer)
            if reason == 'indeterminate':
                store.submit.return_value = api_writer.JobOutcome(False, (), True, 'commit_unknown')
            else:
                store.submit.side_effect = api_writer.WriterUnavailable(reason)
            result = api_seats.SeatService(store, lambda: 1).unseat(self.project, (self.entry(),), self.page)
            self.assertEqual(result, api_protocol.ComponentRefusal('E_API_UNAVAILABLE', 'runtime_not_ready'))

    def test_unseat_concurrent_two_surfaces(self):
        self.fixture.success(self.sign())
        entry = self.entry()
        held, release = Event(), Event()
        ready = Barrier(3, timeout=60)

        def block(phase):
            if phase == 'dequeued' and not held.is_set():
                held.set()
                self.assertTrue(release.wait(60))

        def submit(surface):
            job = api_seats.UnseatJob(files, self.project, (entry,), surface, 4000)
            return self.writer.submit(self.project, job).value[0].outcome

        files = frozenset({self.writer.ledger_file(self.project)})
        self.fixture.phase = block
        with ThreadPoolExecutor(max_workers=3) as pool:
            blocker = self.fixture.job(lambda db: api_writer.JobOutcome(False, None))
            waiting = pool.submit(self.writer.submit, self.project, blocker)
            try:
                self.assertTrue(held.wait(60))
                # Both requests must enter the queue before the blocking job can finish.
                self.fixture.phase = lambda phase: ready.wait() if phase == 'queued' else None
                tasks = [pool.submit(submit, surface) for surface in ('terminal', 'page')]
                ready.wait()
            finally:
                self.fixture.phase = None
                release.set()
            waiting.result(60)
            self.assertCountEqual([task.result(60) for task in tasks], ['unseated', 'not_held'])
        self.assertEqual(len(self.rows()), 1)


if __name__ == '__main__':
    unittest.main()

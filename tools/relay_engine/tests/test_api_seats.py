"""The unsigned seat list, its catalogue gate and its public representation."""
import ast
from dataclasses import FrozenInstanceError, replace
from importlib.util import find_spec
from pathlib import Path
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from relay_engine import (
    api_compose, api_platform, api_protocol, api_schema, api_submit, api_wire,
    schema, store_layout,
)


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
        store = Mock(spec=['read_declared', 'served_projects', 'store_id', 'read', 'submit', 'ledger_file'])
        store.store_id.return_value = 'store'
        store.served_projects.return_value = frozenset({'p'})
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

    def test_project_not_served_wire(self):
        registry = api_platform.build_platform().registry
        for state in ('stopped', 'not_served_yet'):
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

    def test_operations_compile(self):
        components = api_platform.platform_components()
        others = tuple(c for c in components if c.owner != 'seats')
        base = api_compose.compose_components(others)
        build = api_platform.build_platform()
        self.assertEqual(dict(build.composition.owners), dict(base.owners) | {'seat.list': 'seats'})
        op = build.registry.operation('seat.list')
        self.assertEqual((op.principal, op.effect), ('unsigned', 'pure_observation'))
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


if __name__ == '__main__':
    unittest.main()

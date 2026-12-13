"""Checkout route observation against real catalogue and ledger ports."""
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from relay_engine import api_compose, api_definitions as d, api_platform
from relay_engine import api_wire, api_writer, checkout_lock, checkout_store
from relay_engine import store_layout, store_steps
from relay_engine.api_protocol import ComponentRefusal
from relay_engine.tests import test_api_writer as writer_fixture


P = writer_fixture.P
Q = writer_fixture.Q
CHECKOUT_ID = 'cccccccc-cccc-4ccc-8ccc-cccccccccccc'
MISSING_ID = 'dddddddd-dddd-4ddd-8ddd-dddddddddddd'
ROUTE_OP = 'checkout.route'
NO_ROUTE = {
    'registered': 'false', 'open_on_inode': 'false', 'pending': 'false',
    'project': None, 'repository': None, 'repository_name_unread': 'false',
    'repository_state': None, 'repository_id': None,
    'routes': [], 'path_holder_unread': 'false', 'path_holder': None,
}


class CheckoutRouteTests(writer_fixture.GuardedWriterFixture):
    def setUp(self):
        super().setUp()
        self.directory = self.root.parent / 'git-common'
        self.directory.mkdir()

    def call(self, *, port=None, **fields):
        from relay_engine import api_checkout
        component = api_checkout.checkout_component()
        port = self.writer if port is None else port
        bound = component.port_factory(SimpleNamespace(port=port))
        return component.handlers[ROUTE_OP](
            {'git_common_dir': str(self.directory), **fields}, None, bound)

    def seed_repo(self, project=P, name='known-repo'):
        def insert(conn):
            row = checkout_store.ensure_repository_step(conn, project, name, now_ms=100)
            return api_writer.JobOutcome(True, row.repository_id)

        path = str(store_layout.ledger_path(self.root, project).absolute())
        outcome = self.writer.submit(project, writer_fixture.Job(insert, frozenset({path})))
        self.assertTrue(outcome.commit)
        return outcome.value

    def seed_route(self, *, project=P, repository_id=None, marker=True, checkout_id=CHECKOUT_ID):
        info = self.directory.stat()
        related = self.seed_repo(project) if repository_id is None else repository_id
        data = checkout_store.NewRoute(checkout_id, project, related, str(self.directory),
                                       str(self.directory.parent), info.st_dev, info.st_ino)

        def insert(connections):
            value = checkout_store.register_route_step(
                connections['catalogue'], data, ledger_order=0, now_ms=101)
            self.assertIsInstance(value, checkout_store.Registered)
            return api_writer.JobOutcome(True, value)

        declaration = store_steps.Declared('written', {})
        self.assertTrue(self.writer.submit_declared(api_writer.DeclaredJob(declaration, insert)).commit)
        if marker:
            with checkout_lock.hold(str(self.directory)) as fd:
                checkout_lock.write_checkout_id(fd, checkout_id)
        return info

    def stop(self):
        self.assertEqual(self.writer.request_project_stop(P, 'test'), 'stopped')
        self.writer.submit_declared(api_writer.DeclaredJob(
            store_steps.Declared('written', {}), lambda _: api_writer.JobOutcome(False, None)))
        self.assertNotIn(P, self.writer.served_projects())

    def ledger(self, project, fn):
        return self.writer.read_declared(
            store_steps.Declared(None, {project: 'read'}), lambda handles: fn(handles[project]))

    def snapshot(self, port=None):
        files = tuple(sorted(str(p.relative_to(self.root.parent))
                             for p in self.root.parent.rglob('*')))
        def rows(conn):
            with closing(conn.execute('SELECT * FROM checkout_routes ORDER BY checkout_id')) as cursor:
                return cursor.fetchall()
        return files, (port or self.writer).read_catalogue(rows)

    def test_match_needs_both_keys(self):
        from relay_engine import checkout_route
        info = self.seed_route()
        def read(conn):
            target = dict(dev=info.st_dev, ino=info.st_ino, checkout_id=CHECKOUT_ID)
            self.assertEqual(checkout_route.registered(conn, **target).checkout_id, CHECKOUT_ID)
            for field, value in (('dev', info.st_dev + 1), ('ino', info.st_ino + 1),
                                 ('checkout_id', MISSING_ID), ('checkout_id', None)):
                with self.subTest(field=field, value=value):
                    self.assertIsNone(checkout_route.registered(conn, **(target | {field: value})))
        self.writer.read_catalogue(read)

    def test_remove_reads_open_on_inode(self):
        self.seed_route()
        with checkout_lock.hold(str(self.directory)) as fd:
            self.assertTrue(checkout_lock.delete_checkout_id(fd))
        with (self.directory / 'adt-checkout-id').open('w') as marker:
            marker.write(MISSING_ID + '\n')
        self.assertEqual(self.call()['registered'], 'false')
        (self.directory / 'adt-checkout-id').unlink()
        # The hook-removal read must work even while caller owns the real lock.
        with checkout_lock.hold(str(self.directory)):
            result = self.call()
        self.assertEqual((result['registered'], result['open_on_inode']), ('false', 'true'))

    def test_repository_id_is_the_registered_catalogue_id(self):
        repository_id = self.seed_repo()
        self.seed_route(repository_id=repository_id)
        result = self.call()
        self.assertEqual(result['registered'], 'true')
        self.assertEqual(result['repository_id'], repository_id)

    def test_repository_id_is_null_without_an_open_route(self):
        result = self.call()
        self.assertEqual(result['open_on_inode'], 'false')
        self.assertIsNone(result['repository_id'])

    def test_repository_id_is_null_for_another_checkout_on_the_inode(self):
        self.seed_route(marker=False)
        (self.directory / 'adt-checkout-id').write_text(MISSING_ID + '\n')
        result = self.call()
        self.assertEqual((result['registered'], result['open_on_inode']), ('false', 'true'))
        self.assertIsNone(result['repository_id'])

    def test_repository_state(self):
        from relay_engine import checkout_route
        self.seed_repo()
        state = lambda name, served: checkout_route.repository_state(
            P, name, read_ledger=self.ledger, served=served)
        self.assertEqual(state('known-repo', True), 'known')
        self.assertEqual(state('fresh-repo', True), 'new')
        self.stop()
        self.assertEqual(state('known-repo', False), 'known')
        self.assertEqual(state('fresh-repo', False), 'new_unservable')
        with self.assertRaises(store_layout.LayoutFault) as caught:
            with closing(store_layout.open_ledger_readonly(self.root, P)):
                pass
        self.assertEqual(caught.exception.cause, 'no-writer')

    def test_route_reads_ledger_outside_catalogue(self):
        self.seed_repo()
        self.assertEqual(self.call(project='example', repository='known-repo')['repository_state'], 'known')
        with self.assertRaises(api_writer.NestedWriterJob):
            self.writer.read_catalogue(lambda _: self.ledger(P, lambda conn: None))
        self.stop()
        self.assertEqual(self.call(project='example', repository='known-repo')['repository_state'], 'known')
        self.assertEqual(self.call(project='example', repository='fresh-repo')['repository_state'],
                         'new_unservable')

    def test_route_refused_ledger_read(self):
        refusal = ComponentRefusal('E_API_UNAVAILABLE', 'runtime_not_ready')
        before = self.snapshot()
        for error in (api_writer.WriterUnavailable('project_not_served'),
                      store_layout.LayoutFault('missing'), api_writer.UndeclaredFile()):
            with self.subTest(error=error), patch.object(self.writer, 'read_declared', side_effect=error) as read:
                self.assertEqual(self.call(project='example', repository='fresh-repo'), refusal)
                self.assertEqual(self.call(project='example'), NO_ROUTE)
                self.assertEqual(self.call(repository='fresh-repo'), NO_ROUTE)
                read.assert_called_once()
            self.assertEqual(self.snapshot(), before)
        with patch.object(self.writer, 'read_declared', side_effect=api_writer.NestedWriterJob()):
            with self.assertRaises(api_writer.NestedWriterJob):
                self.call(project='example', repository='fresh-repo')

    def test_route_catalogue_refusal_is_not_ready(self):
        before = self.snapshot()
        with patch.object(self.writer, 'read_catalogue',
                          side_effect=api_writer.WriterUnavailable('catalogue_unavailable')) as catalogue:
            with patch.object(self.writer, 'read_declared', side_effect=AssertionError('ledger read')) as ledger:
                try:
                    answer = self.call(project='example', repository='fresh-repo')
                except api_writer.WriterUnavailable as error:
                    self.fail(f'catalogue refusal escaped the route handler: {error}')
                self.assertEqual(answer, ComponentRefusal('E_API_UNAVAILABLE', 'runtime_not_ready'))
                ledger.assert_not_called()
            catalogue.assert_called_once()
        with patch.object(self.writer, 'read_catalogue', side_effect=api_writer.NestedWriterJob()):
            with self.assertRaises(api_writer.NestedWriterJob):
                self.call()
        self.assertEqual(self.snapshot(), before)

    def test_route_served_projects_refusal_is_not_ready(self):
        before = self.snapshot()
        with patch.object(self.writer, 'served_projects',
                          side_effect=api_writer.WriterUnavailable('store_held')) as served:
            with patch.object(self.writer, 'read_declared', side_effect=AssertionError('ledger read')) as ledger:
                self.assertEqual(self.call(project='example'), NO_ROUTE)
                try:
                    answer = self.call(project='example', repository='fresh-repo')
                except api_writer.WriterUnavailable as error:
                    self.fail(f'served-projects refusal escaped the route handler: {error}')
                self.assertEqual(answer, ComponentRefusal('E_API_UNAVAILABLE', 'runtime_not_ready'))
                ledger.assert_not_called()
            served.assert_called_once_with()
        with patch.object(self.writer, 'served_projects', side_effect=api_writer.NestedWriterJob()):
            with self.assertRaises(api_writer.NestedWriterJob):
                self.call(project='example', repository='fresh-repo')
        self.assertEqual(self.snapshot(), before)

    def test_route_unknown_requested_project(self):
        with patch.object(self.writer, 'served_projects', side_effect=AssertionError('served read')), \
                patch.object(self.writer, 'read_declared', side_effect=AssertionError('ledger read')):
            self.assertEqual(self.call(project='unknown-project'), NO_ROUTE)
            self.assertEqual(self.call(project='unknown-project', repository='fresh-repo'),
                             ComponentRefusal('E_API_NOT_FOUND', 'project_unknown'))

    def test_route_no_open_route_keeps_state(self):
        self.seed_repo()
        for name, state in [('known-repo', 'known'), ('fresh-repo', 'new')]:
            with self.subTest(name=name):
                self.assertEqual(self.call(project='example', repository=name),
                                 NO_ROUTE | {'repository_state': state})

    def test_route_names_from_both_stores(self):
        repository_id = self.seed_repo()
        self.seed_route(repository_id=repository_id)
        self.admit_second()
        self.writer.open_project(Q)
        expected = NO_ROUTE | {'registered': 'true', 'open_on_inode': 'true', 'pending': 'true',
                               'project': 'example', 'repository': 'known-repo',
                               'repository_id': repository_id, 'routes': [self.listed(repository_id)]}
        self.assertEqual(self.call(), expected)
        self.stop()
        self.assertEqual(self.call(), expected)
        self.assertEqual(self.call(project='second', repository='desired-repo'), expected)

    def test_route_name_unread(self):
        self.seed_route()
        green = self.call()
        for error in (api_writer.WriterUnavailable('project_not_served'),
                      store_layout.LayoutFault('journal-unresolved'), api_writer.UndeclaredFile()):
            with self.subTest(error=error), patch.object(self.writer, 'read_declared', side_effect=error):
                self.assertEqual(self.call(), green | {'repository': None, 'repository_name_unread': 'true',
                                                  'path_holder_unread': 'true'})

    def test_route_name_missing_row(self):
        self.seed_route(repository_id=MISSING_ID)
        self.assertEqual(self.call(), NO_ROUTE | {'registered': 'true', 'open_on_inode': 'true',
                                                  'pending': 'true', 'project': 'example',
                                                  'repository_id': MISSING_ID, 'routes': [self.listed(MISSING_ID)]})

    def test_cross_project_route_beats_unread_state(self):
        self.seed_route()
        self.admit_second()
        read_declared = self.writer.read_declared
        requests = []

        def record(declared, fn):
            requests.append(declared)
            if Q in declared.ledgers:
                raise api_writer.WriterUnavailable('project_not_served')
            return read_declared(declared, fn)

        with patch.object(self.writer, 'read_declared', side_effect=record):
            result = self.call(project='second', repository='desired-repo')
        self.assertEqual(result['project'], 'example')
        self.assertEqual(result['repository'], 'known-repo')
        self.assertIsNone(result['repository_state'])
        self.assertEqual(requests, [store_steps.Declared(None, {P: 'read'})] * 2)

    def test_route_answer_pending(self):
        self.assertEqual(self.call()['pending'], 'false')
        self.seed_route()
        self.assertEqual(self.call()['pending'], 'true')

        def run(connections):
            changed = checkout_store.acknowledge_step(
                connections['catalogue'], CHECKOUT_ID, 'write', now_ms=102)
            return api_writer.JobOutcome(True, changed)
        outcome = self.writer.submit_declared(api_writer.DeclaredJob(
            store_steps.Declared('written', {}), run))
        self.assertTrue(outcome.value)
        self.assertEqual(self.call()['pending'], 'false')

    def test_route_ended_unsynced_stays_pending(self):
        repo = self.seed_repo()
        info = self.seed_route(repository_id=repo)

        def end(connections):
            changed = checkout_store.unregister_route_step(
                connections['catalogue'], dev=info.st_dev, ino=info.st_ino,
                checkout_id=CHECKOUT_ID, now_ms=102)
            return api_writer.JobOutcome(True, changed)

        declaration = store_steps.Declared('written', {})
        outcome = self.writer.submit_declared(api_writer.DeclaredJob(declaration, end))
        self.assertEqual(outcome.value, checkout_store.Ended(CHECKOUT_ID, 'matched'))
        self.assertEqual(self.call(), NO_ROUTE | {'pending': 'true', 'routes': [self.listed(repo, owed='end')]})

        def acknowledge(connections):
            changed = checkout_store.acknowledge_step(
                connections['catalogue'], CHECKOUT_ID, 'end', now_ms=103)
            return api_writer.JobOutcome(True, changed)

        outcome = self.writer.submit_declared(api_writer.DeclaredJob(declaration, acknowledge))
        self.assertTrue(outcome.value)
        self.assertEqual(self.call(), NO_ROUTE)

    def test_route_writes_nothing(self):
        self.seed_route()
        before = self.snapshot()
        with patch.object(self.writer, 'submit', side_effect=AssertionError('ledger write')), \
                patch.object(self.writer, 'submit_declared', side_effect=AssertionError('catalogue write')):
            self.assertEqual(self.call(project='example', repository='known-repo')['repository_state'],
                             'known')
        self.assertEqual(self.snapshot(), before)

    def catalogue_step(self, fn):
        job = api_writer.DeclaredJob(store_steps.Declared('written', {}),
                                     lambda handles: api_writer.JobOutcome(True, fn(handles['catalogue'])))
        result = self.writer.submit_declared(job)
        self.assertTrue(result.commit)
        return result.value

    def ledger_step(self, fn, route):
        path = str(store_layout.ledger_path(self.root, P).absolute())
        job = writer_fixture.Job(lambda conn: api_writer.JobOutcome(True, fn(conn, route, now_ms=200)),
                                 frozenset({path}))
        self.assertTrue(self.writer.submit(P, job).commit)

    def end_route(self, checkout_id=CHECKOUT_ID):
        info = self.directory.stat()
        self.catalogue_step(lambda conn: checkout_store.unregister_route_step(
            conn, dev=info.st_dev, ino=info.st_ino, checkout_id=checkout_id, now_ms=120))

    def listed(self, repository_id, checkout_id=CHECKOUT_ID, owed='write'):
        return dict(checkout_id=checkout_id, project='example', repository_id=repository_id,
                    worktree_path=str(self.directory.parent), open='false' if owed == 'end' else 'true',
                    owed=owed)

    def test_status_routes_carry_ids(self):
        first = self.seed_repo()
        self.seed_route(repository_id=first)
        self.end_route()
        ended = self.listed(first, owed='end')
        with patch.object(self.writer, 'read_declared', side_effect=AssertionError('ledger read')):
            self.assertEqual(self.call()['routes'], [ended])
        second = self.seed_repo(name='another')
        self.assertNotEqual(first, second)
        self.seed_route(repository_id=second, checkout_id=MISSING_ID)
        for expected in (second, None):
            if expected is None:
                (self.directory / 'adt-checkout-id').unlink()
            answer = self.call()
            self.assertEqual(answer['repository_id'], expected)
            self.assertEqual(answer['repository'], 'another')
            self.assertEqual(answer['routes'], [ended, self.listed(second, MISSING_ID)])

    def test_status_lists_owed_routes(self):
        repo = self.seed_repo()
        self.seed_route(repository_id=repo)
        self.end_route()
        self.seed_route(repository_id=repo, checkout_id=MISSING_ID)
        self.assertEqual(self.call()['routes'], [self.listed(repo, owed='end'), self.listed(repo, MISSING_ID)])
        for id_, owed, step in [(CHECKOUT_ID, 'end', checkout_store.end_ledger_row_step),
                                (MISSING_ID, 'write', checkout_store.write_ledger_row_step)]:
            row = self.writer.read_catalogue(lambda conn: store_layout.checkout_route(conn, id_))
            self.ledger_step(step, row)
            self.assertTrue(self.catalogue_step(lambda conn: checkout_store.acknowledge_step(
                conn, id_, owed, now_ms=201)))
        self.assertEqual(self.call()['routes'], [self.listed(repo, MISSING_ID, 'none')])

    def test_status_path_holder(self):
        self.seed_route()
        own = self.writer.read_catalogue(lambda conn: store_layout.checkout_route(conn, CHECKOUT_ID))
        write, end = checkout_store.write_ledger_row_step, checkout_store.end_ledger_row_step

        def check(id_, same, ended, state):
            answer = self.call()
            self.assertEqual(answer['path_holder_unread'], 'false')
            self.assertEqual(answer['path_holder'], dict(checkout_id=id_, this_route=same,
                                                         ledger_ended=ended, holder_state=state))

        self.assertIsNone(self.call()['path_holder'])  # 2
        self.ledger_step(write, own)
        check(CHECKOUT_ID, 'true', 'false', 'open')  # 6
        self.ledger_step(end, own)
        check(CHECKOUT_ID, 'true', 'true', 'open')  # 3
        other = self.directory.parent / 'other'
        other.mkdir()
        info = other.stat()
        data = checkout_store.NewRoute(MISSING_ID, P, self.seed_repo(name='other'), str(other),
                                       own.worktree_path, info.st_dev, info.st_ino)
        self.catalogue_step(lambda conn: checkout_store.register_route_step(conn, data, ledger_order=0, now_ms=110))
        newer = self.writer.read_catalogue(lambda conn: store_layout.checkout_route(conn, MISSING_ID))
        self.ledger_step(write, newer)
        check(MISSING_ID, 'false', 'false', 'open')  # 7
        self.catalogue_step(lambda conn: checkout_store.unregister_route_step(
            conn, dev=info.st_dev, ino=info.st_ino, checkout_id=MISSING_ID, now_ms=120))
        check(MISSING_ID, 'false', 'false', 'ended')  # 8
        self.ledger_step(end, newer)
        check(MISSING_ID, 'false', 'true', 'ended')  # 4
        unknown = replace(newer, checkout_id='aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', created_at=130)
        self.ledger_step(write, unknown)
        check(unknown.checkout_id, 'false', 'false', 'unknown')  # 9
        self.ledger_step(end, unknown)
        check(unknown.checkout_id, 'false', 'true', 'unknown')  # 5
        self.stop()
        check(unknown.checkout_id, 'false', 'true', 'unknown')

    def test_status_unreadable_ledger(self):
        self.seed_route()
        for error in (store_layout.LayoutFault('journal-unresolved'), api_writer.WriterUnavailable('busy')):
            with patch.object(self.writer, 'read_declared', side_effect=error):
                answer = self.call()
                self.assertEqual(answer['path_holder_unread'], 'true')
                self.assertIsNone(answer['path_holder'])

    def test_status_no_open_route(self):
        self.seed_route()
        self.end_route()
        with patch.object(self.writer, 'read_declared', side_effect=AssertionError('ledger read')):
            answer = self.call()
        self.assertEqual(answer['path_holder_unread'], 'false')
        self.assertIsNone(answer['path_holder'])
        self.assertEqual([r['owed'] for r in answer['routes']], ['end'])

    def test_status_writes_nothing(self):
        self.seed_route()

        def contents():
            # The SQLite shared-memory index holds transient reader marks.
            return {p: p.read_bytes() if p.is_file() and not p.name.endswith('-shm') else None
                    for p in self.root.parent.rglob('*')}

        before = contents()
        with checkout_lock.hold(str(self.directory)), patch.object(
                checkout_lock, 'hold', side_effect=AssertionError('status took the lock')):
            self.assertIsNone(self.call()['path_holder'])
        self.assertEqual(contents(), before)

    def test_checkout_route_wire_spelling(self):
        registry = api_platform.build_platform().registry
        self.assertEqual(self.call(), NO_ROUTE)
        repository_id = self.seed_repo()
        self.seed_route(repository_id=repository_id)
        expected = {'registered': 'true', 'open_on_inode': 'true',
                    'pending': 'true', 'project': 'example', 'repository': None,
                    'repository_name_unread': 'true', 'repository_state': None,
                    'repository_id': repository_id, 'routes': [self.listed(repository_id)],
                    'path_holder_unread': 'true', 'path_holder': None}
        with patch.object(self.writer, 'read_declared',
                          side_effect=api_writer.WriterUnavailable('project_not_served')):
            self.assertEqual(self.call(), expected)
        from relay_engine import checkout_cli
        own = expected | dict(path_holder_unread='false', path_holder=dict(
            checkout_id=CHECKOUT_ID, this_route='true', ledger_ended='true', holder_state='open'))
        other = own | dict(path_holder=dict(checkout_id=MISSING_ID, this_route='false',
                                            ledger_ended='false', holder_state='open'))
        ended = NO_ROUTE | dict(routes=[self.listed(repository_id, owed='end')], pending='true')
        for answer, case in ((own, 3), (other, 7), (ended, None), (expected, 1)):
            self.assertEqual(checkout_cli.record_case(answer), case)
        bad = expected | dict(routes=[self.listed(repository_id) | {'open': True}])
        with self.assertRaisesRegex(ValueError, 'invalid_response'):
            api_wire.encode_api_response({'request_id': '1', 'result': bad}, registry, ROUTE_OP, None)
        for answer in (NO_ROUTE, expected, own, other, ended):
            encoded = api_wire.encode_api_response({'request_id': '1', 'result': answer},
                                                   registry, ROUTE_OP, None)
            self.assertGreater(len(encoded), 4)
        for flag in ('registered', 'open_on_inode', 'pending', 'repository_name_unread'):
            with self.subTest(flag=flag), self.assertRaisesRegex(ValueError, 'invalid_response'):
                api_wire.encode_api_response(
                    {'request_id': '1', 'result': expected | {flag: True}}, registry, ROUTE_OP, None)


class CheckoutDefinitionsTests(unittest.TestCase):
    def test_operations_compile(self):
        compiled = api_platform.build_platform()
        op = compiled.registry.operation(ROUTE_OP)
        self.assertIsNotNone(op)
        self.assertEqual((op.principal, op.effect, op.retry, op.browser_get),
                         ('unsigned', 'pure_observation', 'read_repeat', 'none'))
        self.assertEqual(compiled.composition.owners[ROUTE_OP], 'checkout')
        graph = d.DefinitionGraph((d.TypeDef('OpaqueId', d.String('[a-z]+')),), (), d.TypeRef('ApiError'))
        duplicate = api_compose.ApiComponent('checkout-test-control', graph, {}, None)
        with self.assertRaisesRegex(api_compose.CompositionError, 'duplicate_type'):
            api_compose.compose_components((*api_platform.platform_components(), duplicate))

    def test_bool_from_wire(self):
        from relay_engine import checkout_route
        self.assertIs(checkout_route.bool_from_wire('true'), True)
        self.assertIs(checkout_route.bool_from_wire('false'), False)
        for invalid in (True, '', 'True', '1', 'yes'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                checkout_route.bool_from_wire(invalid)

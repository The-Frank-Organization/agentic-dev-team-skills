"""Checkout route observation against real catalogue and ledger ports."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import shlex
import sqlite3
import tempfile
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from relay_engine import api_compose, api_definitions as d, api_platform
from relay_engine import api_wire, api_writer, checkout_lock, checkout_store
from relay_engine import errors, jcs, store_layout, store_steps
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


def list_line(count, root):
    return (
        'Only the first {n} registered checkouts are shown; the rest are not listed here or by any command.'
        " Each command below uses this page's store. For a checkout that is not shown, run `adt checkout "
        'status --store-root {root_q}` in its folder. The next command ends whatever registration that '
        'folder has when it runs: make sure you want to end it, and if you are unsure, stop. In that '
        'folder, run `adt checkout unregister --store-root {root_q}`.'
    ).format(n=count, root_q=shlex.quote(root))


class CheckoutRouteTests(writer_fixture.GuardedWriterFixture):
    def setUp(self):
        if self._testMethodName == 'test_checkout_list_truncated_line_field':
            parent = tempfile.TemporaryDirectory(prefix='checkout list ')
            self.addCleanup(parent.cleanup)
            with patch.object(tempfile, 'tempdir', parent.name):
                super().setUp()
        else:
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

    def list_answer(self, root=None, port=None):
        from relay_engine import api_checkout
        component = api_checkout.checkout_component()
        context = SimpleNamespace(port=port or self.writer, store_root=str(root or self.root))
        return component.handlers['checkout.list']({}, None, component.port_factory(context))

    def add_routes(self, paths, *, project=P, repository=MISSING_ID, start=1):
        def insert(conn):
            for i, (worktree, common) in enumerate(paths, start):
                route = checkout_store.NewRoute(f'cccccccc-cccc-4ccc-8ccc-{i:012d}', project,
                                                repository, common, worktree, 1, i)
                self.assertIsInstance(checkout_store.register_route_step(
                    conn, route, ledger_order=0, now_ms=i), checkout_store.Registered)
        self.catalogue_step(insert)

    def encode_list(self, answer):
        frame = api_wire.encode_api_response({'request_id': '1', 'result': answer},
                                              api_platform.build_platform().registry, 'checkout.list', None)
        self.assertEqual(int.from_bytes(frame[:4], 'big'), len(frame) - 4)
        self.assertLessEqual(len(frame) - 4, api_wire.MAX_API_FRAME)

    def test_checkout_list_wire_spelling(self):
        self.add_routes([('/work', '/git')], repository=self.seed_repo())
        entry = {'checkout_id': 'cccccccc-cccc-4ccc-8ccc-000000000001', 'project_id': P,
                 'project': 'example', 'project_state': 'served', 'repository': 'known-repo',
                 'worktree_path': '/work', 'git_common_dir': '/git', 'created_at': '1'}
        expected = {'checkouts': [entry], 'truncated': 'false', 'truncated_line': None}
        self.assertEqual(self.list_answer(), expected)
        self.encode_list(expected)
        for bad in ({'truncated': False}, {'checkouts': [dict(entry, created_at=1)]}):
            with self.assertRaisesRegex(ValueError, 'invalid_response'):
                self.encode_list(expected | bad)

    def test_checkout_list_shape(self):
        self.admit_second()
        self.writer.open_project(Q)
        self.catalogue_conn.execute("UPDATE project_routes SET name='alpha' WHERE project_id=?", (Q,)).close()
        self.catalogue_conn.commit()
        self.add_routes([('/same', '/a'), ('/same', '/b')], repository=self.seed_repo())
        self.add_routes([('/first', '/c')], start=3)
        self.add_routes([('/last', '/d')], project=Q, repository=self.seed_repo(Q), start=4)
        self.seed_route()
        self.end_route()
        self.assertEqual(self.writer.request_project_stop(Q, 'test'), 'stopped')
        answer = self.list_answer()
        rows = answer['checkouts']
        self.assertEqual([row['checkout_id'][-1] for row in rows], ['4', '3', '1', '2'])
        self.assertEqual([row['project'] for row in rows], ['alpha'] + ['example'] * 3)
        self.assertEqual([row['project_state'] for row in rows], ['stopped'] + ['served'] * 3)
        self.assertEqual([row['repository'] for row in rows], [None, None, 'known-repo', 'known-repo'])
        for row in rows:
            self.assertEqual(set(row), {'checkout_id', 'project_id', 'project', 'project_state',
                                        'repository', 'worktree_path', 'git_common_dir', 'created_at'})
        self.assertEqual(answer['truncated'], 'false')
        self.encode_list(answer)

    def assert_no_read(self, state):
        with patch.object(self.writer, 'read_declared', side_effect=AssertionError('ledger read')):
            row, = self.list_answer()['checkouts']
        self.assertEqual((row['project'], row['project_state'], row['repository']), ('example', state, None))

    def test_checkout_list_reads_no_stopped_ledger(self):
        self.seed_route()
        self.stop()
        self.assert_no_read('stopped')

    def test_checkout_list_stopped_in_served_set(self):
        self.seed_route()
        store_layout.record_stop(self.catalogue_conn, 'project', P, 'test')
        self.catalogue_conn.commit()
        self.assertIn(P, self.writer.project_view()[0])
        self.assert_no_read('stopped')

    def test_checkout_list_inactive_project(self):
        self.seed_route()
        self.catalogue_conn.execute("UPDATE project_routes SET state='creating' WHERE project_id=?", (P,)).close()
        self.catalogue_conn.commit()
        self.assert_no_read('not_active')

    def test_checkout_list_repository_parameters(self):
        for i, name in enumerate(('a', 'b', 'c'), 1):
            self.add_routes([('/' + name, '/git')], repository=self.seed_repo(name=name), start=i)
        read = self.writer.read_declared

        def limited(declaration, fn):
            def run(handles):
                conn = handles[P]
                before = conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 2)
                try:
                    return fn(handles)
                finally:
                    conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, before)
            return read(declaration, run)

        with patch.object(self.writer, 'read_declared', side_effect=limited) as calls:
            rows = self.list_answer()['checkouts']
        calls.assert_called_once()
        self.assertEqual([row['repository'] for row in rows], ['a', 'b', 'c'])

    def test_checkout_list_read_refused(self):
        self.seed_route()
        for error in (store_layout.LayoutFault('fixture'), errors.error_for('E-SCHEMA-MISMATCH', found='other'),
                      api_writer.WriterUnavailable('stopping'), api_writer.UndeclaredFile()):
            with patch.object(self.writer, 'read_declared', side_effect=error):
                self.assertEqual(self.list_answer(), ComponentRefusal('E_API_UNAVAILABLE', 'runtime_not_ready'))
        for error in (errors.error_for('E-SUBMISSION-KEY-REUSED'), api_writer.NestedWriterJob()):
            with patch.object(self.writer, 'read_declared', side_effect=error):
                with self.assertRaises(type(error)) as raised:
                    self.list_answer()
                self.assertIs(raised.exception, error)

    def test_checkout_list_one_snapshot(self):
        self.seed_route()
        original = store_layout.open_checkout_routes
        ready, resume = threading.Event(), threading.Event()

        def pause(conn):
            rows = original(conn)
            ready.set()
            self.assertTrue(resume.wait(10))
            return rows

        with patch.object(store_layout, 'open_checkout_routes', pause), ThreadPoolExecutor(1) as pool:
            answer = pool.submit(self.list_answer)
            try:
                self.assertTrue(ready.wait(10))
                self.catalogue_conn.execute("UPDATE project_routes SET name='later' WHERE project_id=?", (P,)).close()
                self.catalogue_conn.commit()
            finally:
                resume.set()
            self.assertEqual(answer.result(10)['checkouts'][0]['project'], 'example')
        self.assertEqual(self.list_answer()['checkouts'][0]['project'], 'later')

    def test_checkout_list_served_then_unserved(self):
        self.seed_route()
        ready, resume = threading.Event(), threading.Event()
        fenced, release = threading.Event(), threading.Event()
        read, record = self.writer.read_declared, self.writer._record_project
        refusals, callbacks = [], []

        def attempt(declaration, fn):
            self.assertEqual(declaration, store_steps.Declared(None, {P: 'read'}))
            ready.set()
            self.assertTrue(resume.wait(10))
            try:
                return read(declaration, lambda handles: callbacks.append(P) or fn(handles))
            except api_writer.WriterUnavailable as error:
                refusals.append(error.reason)
                raise

        def pause(*args):
            fenced.set()
            self.assertTrue(release.wait(10))
            return record(*args)

        with patch.object(self.writer, 'read_declared', attempt), patch.object(
                self.writer, '_record_project', pause), ThreadPoolExecutor(2) as pool:
            answer = pool.submit(self.list_answer)
            try:
                self.assertTrue(ready.wait(10))
                stop = pool.submit(self.writer.request_project_stop, P, 'test')
                self.assertTrue(fenced.wait(10))
                resume.set()
                row, = answer.result(10)['checkouts']
                self.assertEqual((row['project_state'], row['repository']), ('served', None))
                self.assertEqual((refusals, callbacks), (['project_not_served'], []))
            finally:
                release.set()
                resume.set()
            self.assertEqual(stop.result(10), 'stopped')

    def entries(self, paths):
        return [dict(checkout_id=f'cccccccc-cccc-4ccc-8ccc-{i:012d}', project_id=P,
                     project='example', project_state='served', repository=None,
                     worktree_path=work, git_common_dir=git, created_at=str(i))
                for i, (work, git) in enumerate(paths, 1)]

    def install(self, entries):
        self.catalogue_conn.execute('DELETE FROM checkout_routes').close()
        self.catalogue_conn.commit()
        self.add_routes([(row['worktree_path'], row['git_common_dir']) for row in entries])

    @staticmethod
    def expected(rows, root, cut):
        return dict(checkouts=rows, truncated='true' if cut else 'false',
                    truncated_line=list_line(len(rows), root) if cut else None)

    def assert_prefix(self, entries, root, count):
        answer = self.list_answer(root)
        self.encode_list(answer)
        cut = count < len(entries)
        self.assertEqual(len(answer['checkouts']), count)
        self.assertEqual(answer, self.expected(entries[:count], root, cut))
        measured = len(jcs.jcs_encode(answer))
        self.assertLessEqual(measured, 8_388_608)
        empty = dict(answer, checkouts=[])
        self.assertEqual(measured, len(jcs.jcs_encode(empty)) + max(0, count - 1)
                         + sum(len(jcs.jcs_encode(row)) for row in entries[:count]))
        if cut and count < 500:
            following = self.expected(entries[:count+1], root, count + 1 < len(entries))
            self.assertGreater(len(jcs.jcs_encode(following)), 8_388_608)

    def test_checkout_list_count_cap(self):
        rows = self.entries([('/work', '/git')] * 501)
        self.install(rows[:500])
        self.assert_prefix(rows[:500], '/short', 500)
        self.add_routes([('/work', '/git')], start=501)
        self.assert_prefix(rows, '/short', 500)

    def test_checkout_list_truncated_line_field(self):
        root = str(self.root)
        self.assertIn(' ', root)
        rows = self.entries([('/work', '/git')] * 501)
        self.assert_prefix([], root, 0)
        self.install(rows)
        self.assert_prefix(rows, root, 500)
        quoted = "'" * 4096
        answer = self.list_answer(quoted)
        self.assertEqual(len(answer['truncated_line']), 41388)
        self.encode_list(answer)
        with self.assertRaisesRegex(ValueError, 'invalid_response'):
            self.encode_list(dict(answer, truncated_line=answer['truncated_line'] + 'x'))

    def test_checkout_list_byte_budget(self):
        path = '/' + '\x01' * 4095
        rows = self.entries([(path, path)] * 350)
        root = '/short'
        with self.assertRaisesRegex(api_wire.ApiFrameError, 'invalid_length'):
            self.encode_list(self.expected(rows, root, False))
        self.install(rows)
        # Count each row once, then check both sides of the cut with the whole encoding.
        size = 0
        for i, row in enumerate(rows):
            size += len(jcs.jcs_encode(row)) + int(i > 0)
            overhead = len(jcs.jcs_encode(dict(self.expected([], root, True),
                                                truncated_line=list_line(i + 1, root))))
            if size + overhead > 8_388_608:
                self.assert_prefix(rows, root, i)
                break
        else:
            self.fail('expected a byte cut')

    def boundary(self, root, cut, extra):
        # Keep the final entry short. Fill the first 260 entries to a known JCS length.
        rows = self.entries([('/a', '/')] * 260 + [('/z', '/g')])
        measured = rows[:-1] if cut else rows
        gap = 8_388_608 + extra - len(jcs.jcs_encode(self.expected(measured, root, cut)))
        # Keep worktree paths equal so checkout ids decide their order.
        width, remainder = divmod(gap, 520)
        bonus, tail = divmod(remainder, 260)
        for i, row in enumerate(rows[:-1]):
            for key, size in (('worktree_path', width), ('git_common_dir', width + bonus + int(i < tail))):
                chars, pad = divmod(size, 4)
                row[key] += '🌲' * chars + 'x' * pad
                self.assertLessEqual(len(row[key]), 4096)
        self.assertEqual(len(jcs.jcs_encode(self.expected(measured, root, cut))), 8_388_608 + extra)
        return rows

    def test_checkout_list_cut_rule(self):
        root = '/long root/' + 'x' * 2000
        rows = self.boundary(root, False, 0)
        self.assertGreater(len(jcs.jcs_encode(self.expected(rows[:-1], root, True))), 8_388_608)
        self.install(rows)
        self.assert_prefix(rows, root, 261)
        rows[-1]['worktree_path'] += 'x'
        self.install(rows)
        count = len(rows) - 1
        while len(jcs.jcs_encode(self.expected(rows[:count], root, True))) > 8_388_608:
            count -= 1
        self.assert_prefix(rows, root, count)

        short = '/s'
        rows = self.boundary(short, True, 0)
        rows[-1]['git_common_dir'] += 'z' * 3000
        self.install(rows)
        self.assert_prefix(rows, short, 260)
        self.assert_prefix(rows, root, 259)
        for name in ("/a b'c", '/樹'):
            for extra in (0, 1):
                rows = self.boundary(name, True, extra)
                rows[-1]['git_common_dir'] += 'z' * 3000
                self.install(rows)
                self.assert_prefix(rows, name, 260 - extra)


class HeldCheckoutListTests(writer_fixture.ProjectWriterFixture):
    def test_checkout_list_held_project(self):
        def hold(port, project):
            raise api_writer.ProjectHeld(project, 'other', 'reservation_unresolved')

        with closing(store_layout.open_catalogue(self.root)) as db:
            route = checkout_store.NewRoute(CHECKOUT_ID, P, MISSING_ID, '/git', '/work', 1, 1)
            checkout_store.register_route_step(db, route, ledger_order=0, now_ms=1)
            db.commit()
        port = api_writer.StoreWriter(self.root, runtime_instance_id='join')
        self.addCleanup(port.close)
        port.start(mode='service', project_join=hold)
        self.assertEqual(port.wait_started().state, 'serving')
        self.assertEqual(port.join_project(P).wait(time.monotonic() + 30).state, 'held')
        with patch.object(port, 'read_declared', side_effect=AssertionError('held read')):
            answer = CheckoutRouteTests.list_answer(self, port=port)
        row, = answer['checkouts']
        self.assertEqual((row['project_state'], row['repository']), ('held', None))
        CheckoutRouteTests.encode_list(self, answer)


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

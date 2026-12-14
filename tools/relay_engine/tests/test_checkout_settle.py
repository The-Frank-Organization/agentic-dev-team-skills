"""Owed checkout ends settled when a project is served (checkout registration Task 12).

The settle's call site, thread, waits and stop are lifecycle erratum 17 r2 L1 to L6;
what it does is checkout registration design erratum 4 r4 F11.
"""
from contextlib import closing
import itertools
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
import uuid

from relay_engine import api_checkout, api_writer, checkout_store, store_layout, store_steps, strings, submit
from relay_engine import errors, serve_diagnostics
from relay_engine.tests import test_api_writer as writer_fixture
from relay_engine.tests.test_api_service import (P, QuietStderrTestCase, admitted_store_fixture,
                                                 seed_service_store)

A = 'a1a1a1a1-a1a1-4a1a-8a1a-a1a1a1a1a1a1'
B = 'b2b2b2b2-b2b2-4b2b-8b2b-b2b2b2b2b2b2'
REPOSITORY = 'settle-repo'
WAIT_S = 60
# The start's answer, and how many serve entries wait unread, for each refused start.
# Engine-start joins come after both checks, so neither start has queued a serve yet.
EXPECTED_REFUSED_START = {'member-unproved': ('LayoutFault', 0), 'open-store-stop': (None, 0)}


class _RecordingHooks:
    """A stand-in for the seal worker's hooks: it records each call in order."""

    def __init__(self, calls, *, raise_serving=False):
        self.calls = calls
        self.raise_serving = raise_serving

    def catalogue_opened(self):
        self.calls.append(('catalogue_opened',))

    def ledger_opened(self, project_id):
        self.calls.append(('ledger_opened', project_id))

    def ledger_serving(self, project_id):
        self.calls.append(('ledger_serving', project_id))
        if self.raise_serving:
            raise RuntimeError('fixture seal hook refusal')

    def ledger_closing(self, project_id, *, deadline=None):
        self.calls.append(('ledger_closing', project_id))
        return True

    def catalogue_closing(self, *, deadline=None):
        self.calls.append(('catalogue_closing',))
        return True


class CheckoutRuntimeTests(unittest.TestCase):
    def test_private_runtime(self):
        from relay_engine.tests import test_checkout_acts

        fixture = SettleServiceFixture()

        def start():
            service = fixture.service()
            fixture.start(service)
            return service

        test_checkout_acts.check_private_runtime(self, fixture, start)


class SettleServiceFixture(QuietStderrTestCase):
    """A real service over a born Store, with routes seeded by Store's own steps."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='cs-', dir='/tmp')
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        for name in ('home', 'tmp', 'x'):
            (self.base / name).mkdir(mode=0o700)
        self.enterContext(patch.dict(os.environ, {'HOME': str(self.base / 'home'),
                                                  'XDG_RUNTIME_DIR': str(self.base / 'x'),
                                                  'TMPDIR': str(self.base / 'tmp')}))
        self.enterContext(patch.object(tempfile, 'tempdir', str(self.base / 'tmp')))
        self.root = self.base / 'store'
        self.tick = itertools.count(10000)
        self.admitted = admitted_store_fixture(
            self.root, P, project_name='settle',
            seed=lambda root: seed_service_store(root, {}, self.tick))
        self.lines = []
        self.records = []

        def record(error):
            name = json.loads(serve_diagnostics.record_line(error))['exception']
            self.records.append((str(error), name))
            self.lines.append(str(error))

        strings.set_diagnostic_sink(record)
        self.addCleanup(strings.set_diagnostic_sink, None)

    def now(self):
        return next(self.tick)

    def folder(self, name):
        path = self.base / 'clones' / name
        path.mkdir(parents=True)
        info = path.stat()
        return path, info.st_dev, info.st_ino

    # Seeding before the service starts, through Store's steps on direct handles.

    def seed_owed_end(self, checkout_id, name, *, end=True, write=True):
        path, dev, ino = self.folder(name)
        with closing(store_layout.open_ledger(self.root, P)) as ledger, ledger:
            repository = checkout_store.ensure_repository_step(ledger, P, REPOSITORY, now_ms=self.now())
        with closing(store_layout.open_catalogue(self.root)) as catalogue, catalogue:
            checkout_store.register_route_step(
                catalogue, checkout_store.NewRoute(checkout_id, P, repository.repository_id,
                                                   str(path / '.git'), str(path), dev, ino),
                ledger_order=repository.ledger_order, now_ms=self.now())
            route = store_layout.checkout_route(catalogue, checkout_id)
        if write:
            with closing(store_layout.open_ledger(self.root, P)) as ledger, ledger:
                self.assertEqual(checkout_store.write_ledger_row_step(ledger, route, now_ms=self.now()),
                                 'written')
            with closing(store_layout.open_catalogue(self.root)) as catalogue, catalogue:
                self.assertTrue(checkout_store.acknowledge_step(catalogue, checkout_id, 'write',
                                                                now_ms=self.now()))
        if end:
            with closing(store_layout.open_catalogue(self.root)) as catalogue, catalogue:
                self.assertIsInstance(checkout_store.unregister_route_step(
                    catalogue, dev=dev, ino=ino, checkout_id=checkout_id, now_ms=self.now()),
                    checkout_store.Ended)
        return path

    # The running service.

    def service(self, **kwargs):
        from relay_engine import api_service

        kwargs.setdefault('checkout_settle_bound_s', 2.0)
        service = api_service.ApiService(str(self.root), clock=self.now,
                                         admission=self.admitted.receipt, **kwargs)
        self.addCleanup(service.stop)
        return service

    def start(self, service):
        self.assertIsNotNone(service.start())
        self.wait(lambda: P in service.writer.served_projects(), 'the project was not served at start')
        return service.writer

    def wait(self, predicate, message, timeout=WAIT_S):
        deadline = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() >= deadline:
                self.fail(message)
            time.sleep(0.02)

    def route(self, checkout_id):
        try:
            catalogue = store_layout.open_catalogue_readonly(self.root)
        except store_layout.LayoutFault:
            # Before the service starts there is no writer for the read-only form.
            catalogue = store_layout.open_catalogue(self.root)
        with closing(catalogue):
            return store_layout.checkout_route(catalogue, checkout_id)

    def marker(self, checkout_id):
        return self.route(checkout_id).ledger_synced_at

    def ledger_row(self, writer, path):
        def read(connections):
            with closing(connections[P].execute(
                    'SELECT repository_id, path, last_seen_at, checkout_id, route_created_at, ended_at '
                    'FROM repository_checkouts WHERE path = ?', (str(path),))) as cursor:
                return cursor.fetchone()
        return writer.read_declared(store_steps.Declared(None, {P: 'read'}), read)

    def answered_path(self, writer):
        return writer.read_declared(store_steps.Declared(None, {P: 'read'}),
                                    lambda connections: submit.TableDirectory(connections[P], P).checkout(REPOSITORY))

    def stop_project(self, writer):
        self.assertEqual(writer.request_project_stop(P, 'test'), 'stopped')
        self.wait(lambda: P not in writer.served_projects(), 'the project did not stop')

    def start_project(self, writer):
        answer = writer.request_project_start(P, 'test')
        self.wait(lambda: P in writer.served_projects(), 'the project was not served at its start')
        return answer

    def end_while_stopped(self, writer, checkout_id):
        route = self.route(checkout_id)

        def end(connections):
            return api_writer.JobOutcome(True, checkout_store.unregister_route_step(
                connections['catalogue'], dev=route.dev, ino=route.ino, checkout_id=checkout_id,
                now_ms=self.now()))

        outcome = writer.submit_declared(api_writer.DeclaredJob(store_steps.Declared('written', {}), end))
        self.assertIsInstance(outcome.value, checkout_store.Ended)

    def settled_lines(self, checkout_id):
        return [line for line in self.lines if line.startswith(f'checkout settle: {P} {checkout_id} ')]


class _LedgerJobs:
    """Wrap the writer's submit to change only the settle's ledger jobs, by their job form."""

    def __init__(self, writer, replace):
        self.real = writer.submit
        self.replace = replace
        self.seen = []

    def __call__(self, project_id, job):
        if isinstance(job, api_checkout._LedgerJob):
            self.seen.append(job)
            return self.replace(lambda job: self.real(project_id, job), job)
        return self.real(project_id, job)


class OwedEndSettleTests(SettleServiceFixture):
    # Design erratum 4 r4 F11's five.

    def test_owed_end_settled_on_serve(self):
        path = self.seed_owed_end(A, 'clone-a', end=False)
        writer = self.start(self.service())
        self.assertIsNotNone(self.marker(A))
        self.stop_project(writer)
        self.end_while_stopped(writer, A)
        self.assertIsNone(self.marker(A))
        path.rmdir()
        self.start_project(writer)
        self.wait(lambda: self.marker(A) is not None, 'the owed end was not settled at the start')
        row = self.ledger_row(writer, path)
        self.assertEqual(row[3], A)
        self.assertIsNotNone(row[5])
        self.assertIsNone(self.answered_path(writer))
        self.wait(lambda: self.settled_lines(A), 'no settled outcome')
        self.assertEqual(self.settled_lines(A), [f'checkout settle: {P} {A} settled'])

    def test_settle_spares_newer_route(self):
        old = self.seed_owed_end(A, 'clone-a')
        old.rmdir()
        old.mkdir()
        info = old.stat()
        with closing(store_layout.open_catalogue(self.root)) as catalogue, catalogue:
            checkout_store.register_route_step(
                catalogue, checkout_store.NewRoute(B, P, self.route(A).repository_id, str(old / '.git'),
                                                   str(old), info.st_dev, info.st_ino),
                ledger_order=0, now_ms=self.now())
            newer = store_layout.checkout_route(catalogue, B)
        with closing(store_layout.open_ledger(self.root, P)) as ledger, ledger:
            self.assertEqual(checkout_store.write_ledger_row_step(ledger, newer, now_ms=self.now()), 'written')
        with closing(store_layout.open_catalogue(self.root)) as catalogue, catalogue:
            self.assertTrue(checkout_store.acknowledge_step(catalogue, B, 'write', now_ms=self.now()))
        before = self.route(B)
        with closing(store_layout.open_ledger(self.root, P)) as ledger:
            with closing(ledger.execute('SELECT * FROM repository_checkouts WHERE path = ?',
                                        (str(old),))) as cursor:
                row_before = cursor.fetchall()
        writer = self.start(self.service())
        self.wait(lambda: self.marker(A) is not None, 'the old route was not settled')
        self.assertEqual(self.route(B), before)
        with closing(store_layout.open_ledger_readonly(self.root, P)) as ledger:
            with closing(ledger.execute('SELECT * FROM repository_checkouts WHERE path = ?',
                                        (str(old),))) as cursor:
                self.assertEqual(cursor.fetchall(), row_before)
        self.assertEqual(self.answered_path(writer), old)

    def test_serve_unaffected_by_settle(self):
        wait_failures = []
        self.addCleanup(self.assertEqual, wait_failures, [])
        held = threading.Event()
        release = threading.Event()

        def refused(_real, _job):
            raise api_writer.WriterUnavailable('busy')

        def raising(_real, _job):
            raise RuntimeError('fixture ledger job fault')

        def unknown(_real, _job):
            return api_writer.JobOutcome(False, None, indeterminate=True)

        def barrier(real, job):
            held.set()
            if not release.wait(180):
                wait_failures.append('barrier: release wait returned False')
            return real(job)

        writer = self.start(self.service())
        self.stop_project(writer)
        baseline = writer.request_project_start(P, 'test')
        self.wait(lambda: P in writer.served_projects(), 'not served with no owed route')
        for label, replace in (('refused', refused), ('raising', raising),
                               ('indeterminate', unknown), ('held', barrier)):
            with self.subTest(label):
                checkout = str(uuid.uuid4())
                self.seed_owed_end_running(writer, checkout, f'clone-{label}')
                self.stop_project(writer)
                self.end_while_stopped(writer, checkout)
                jobs = _LedgerJobs(writer, replace)
                with patch.object(writer, 'submit', jobs):
                    answer = writer.request_project_start(P, 'test')
                    self.wait(lambda: P in writer.served_projects(), f'{label}: not served at the start')
                    self.assertEqual(answer, baseline)
                    self.wait(lambda jobs=jobs: jobs.seen, f'{label}: the settle did not reach its ledger job')
                    self.assertIn(P, writer.served_projects())
                    if label == 'held':
                        self.assertTrue(held.is_set())
                        self.assertIsNone(self.marker(checkout))
                        release.set()
                        self.wait(lambda checkout=checkout: self.marker(checkout) is not None,
                                  'held: not settled after release')
                    else:
                        self.wait(lambda checkout=checkout: self.settled_lines(checkout), f'{label}: no outcome line')
                        expected = {'refused': 'CheckoutLedgerRefused', 'raising': 'CheckoutLedgerFault',
                                    'indeterminate': 'CheckoutLedgerUnknown'}
                        prefix = f'checkout settle: {P} {checkout} '
                        self.assertEqual([name for text, name in self.records if text.startswith(prefix)],
                                         ['relay_engine.api_service.' + expected[label]])
                        self.assertIsNone(self.marker(checkout))

    def test_settle_outcomes(self):
        path = self.seed_owed_end(A, 'clone-a', end=False)
        writer = self.start(self.service())
        state = {'ledger': 'unknown', 'acknowledge': None}

        def ledger(real, job):
            if state['ledger'] == 'unknown':
                return api_writer.JobOutcome(False, None, indeterminate=True)
            return real(job)

        jobs = _LedgerJobs(writer, ledger)

        def submit(job):
            # Only the settle's own acknowledgement; the start's catalogue work goes through.
            if (state['acknowledge'] == 'refuse'
                    and job.run.__qualname__ == 'settle_owed_ends.<locals>.acknowledge'):
                raise api_writer.WriterUnavailable('busy')
            return real_declared(job)

        real_declared = writer.submit_declared
        self.stop_project(writer)
        self.end_while_stopped(writer, A)
        self.enterContext(patch.object(writer, 'submit_declared', submit))
        self.enterContext(patch.object(writer, 'submit', jobs))
        self.start_project(writer)
        self.wait(lambda: self.settled_lines(A), 'no outcome for the unknown ledger job')
        self.assertEqual(self.settled_lines(A), [f'checkout settle: {P} {A} ledger_unknown'])
        self.assertIsNone(self.marker(A))
        self.assertIsNone(self.ledger_row(writer, path)[5])
        # The next serve settles it.
        state['ledger'] = 'real'
        self.stop_project(writer)
        self.start_project(writer)
        self.wait(lambda: self.marker(A) is not None, 'the next serve did not settle the route')
        # An acknowledgement refused after a committed ledger job leaves the marker for the next serve.
        path_b = self.seed_owed_end_running(writer, B, 'clone-b')
        self.stop_project(writer)
        self.end_while_stopped(writer, B)
        state['acknowledge'] = 'refuse'
        self.start_project(writer)
        self.wait(lambda: self.settled_lines(B), 'no outcome for the refused acknowledgement')
        self.assertEqual(self.settled_lines(B), [f'checkout settle: {P} {B} acknowledgement_refused'])
        self.assertIsNone(self.marker(B))
        self.assertIsNotNone(self.ledger_row(writer, path_b)[5])
        state['acknowledge'] = None
        self.stop_project(writer)
        self.start_project(writer)
        self.wait(lambda: self.marker(B) is not None, 'the next serve did not set the marker')

    def seed_owed_end_running(self, writer, checkout_id, name):
        """Register a route and write its row through the running writer."""
        path, dev, ino = self.folder(name)

        files = frozenset({writer.ledger_file(P)})

        def repository(conn):
            return api_writer.JobOutcome(True, checkout_store.ensure_repository_step(
                conn, P, REPOSITORY, now_ms=self.now()))

        ensured = writer.submit(P, writer_fixture.Job(repository, files)).value

        def register(connections):
            checkout_store.register_route_step(
                connections['catalogue'], checkout_store.NewRoute(
                    checkout_id, P, ensured.repository_id, str(path / '.git'), str(path), dev, ino),
                ledger_order=ensured.ledger_order, now_ms=self.now())
            return api_writer.JobOutcome(True, store_layout.checkout_route(connections['catalogue'], checkout_id))

        route = writer.submit_declared(api_writer.DeclaredJob(store_steps.Declared('written', {}), register)).value
        written = writer.submit(P, writer_fixture.Job(
            lambda conn: api_writer.JobOutcome(True, checkout_store.write_ledger_row_step(
                conn, route, now_ms=self.now())), files))
        self.assertEqual(written.value, 'written')
        return path


class SettleDiagnosticTests(unittest.TestCase):
    def settle(self, ledger, acknowledgement, *, read_error=None, stop_after_ledger=False):
        from relay_engine import api_service

        port = Mock()
        port.read_declared.return_value = (SimpleNamespace(checkout_id=A),)
        port.read_declared.side_effect = read_error
        port.ledger_file.return_value = 'ledger'
        port.submit.side_effect = [ledger]
        port.submit_declared.side_effect = [acknowledgement]
        log = Mock(wraps=api_service._settle_log)
        with patch.object(strings, 'report_diagnostic') as report:
            api_checkout.settle_owed_ends(port, P, now_ms=lambda: 1,
                stopping=lambda: stop_after_ledger and port.submit.called, log=log)
        log.assert_called_once()
        report.assert_called_once()
        if read_error is None:
            port.submit.assert_called_once()
            self.assertEqual(port.submit_declared.call_count, int(
                isinstance(ledger, api_writer.JobOutcome) and ledger.commit and not stop_after_ledger))
        error, = report.call_args.args
        return log.call_args.args[2].partition(' ')[0], json.loads(serve_diagnostics.record_line(error))['exception']

    def test_submission_exceptions_reach_the_diagnostic_sink(self):
        committed = api_writer.JobOutcome(True, True)
        for error, expected in (
                (api_writer.TurnIndeterminate(), 'Unknown'),
                (api_writer.WriterUnavailable('rollback_failed'), 'Unknown'),
                (store_layout.LayoutFault('missing'), 'Refused'),
                (api_writer.UndeclaredFile(), 'Refused'),
                (errors.error_for('E-SCHEMA-MISMATCH', found='wrong'), 'Refused')):
            for step in ('Ledger', 'Acknowledgement'):
                with self.subTest(error=type(error).__name__, step=step):
                    jobs = (error, committed) if step == 'Ledger' else (committed, error)
                    _, name = self.settle(*jobs)
                    self.assertEqual(name, 'relay_engine.api_service.Checkout' + step + expected)

    def test_produced_labels_are_mapped(self):
        from relay_engine import api_service

        committed = api_writer.JobOutcome(True, True)
        labels = set()

        def collect(*args, **kwargs):
            label, _ = self.settle(*args, **kwargs)
            self.assertIn(label, api_service._SETTLE_DIAGNOSTICS)
            labels.add(label)

        collect(committed, committed, read_error=api_writer.WriterUnavailable('busy'))
        collect(committed, committed, stop_after_ledger=True)
        collect(committed, committed)
        collect(committed, api_writer.JobOutcome(True, False))
        for failure in (api_writer.WriterUnavailable('busy'), RuntimeError('job fault'),
                        api_writer.JobOutcome(False, None, indeterminate=True),
                        api_writer.JobOutcome(False, None)):
            collect(failure, committed)
            collect(committed, failure)
        # These three labels come from the service worker outside settle_owed_ends.
        self.assertEqual(labels, set(api_service._SETTLE_DIAGNOSTICS) - {'not_served', 'dropped', 'fault'})

    def test_unmapped_label_reports_once_without_text(self):
        from relay_engine import api_service

        marker = 'unexpected-private-label'
        with patch.object(strings, 'report_diagnostic') as report:
            api_service._settle_log(P, A, marker)
        report.assert_called_once()
        error, = report.call_args.args
        line = serve_diagnostics.record_line(error)
        self.assertEqual(json.loads(line)['exception'], 'relay_engine.api_service.CheckoutSettleUnmapped')
        self.assertNotIn(type(error), api_service._SETTLE_DIAGNOSTICS.values())
        self.assertNotIn(marker.encode(), line)

    def record(self, outcome):
        from relay_engine import api_service

        with patch.object(strings, 'report_diagnostic') as report:
            api_service._settle_log(P, A, outcome)
        report.assert_called_once()
        error, = report.call_args.args
        return json.loads(serve_diagnostics.record_line(error))['exception']

    def test_each_outcome_has_its_own_record(self):
        outcomes = ('settled', 'already_settled', 'ledger_committed_not_acknowledged',
                    'not_served', 'read_refused WriterUnavailable', 'dropped Full', 'fault RuntimeError',
                    'ledger_refused', 'ledger_fault', 'ledger_unknown', 'ledger_rolled_back',
                    'acknowledgement_refused', 'acknowledgement_fault', 'acknowledgement_unknown',
                    'acknowledgement_rolled_back')
        records = {outcome: self.record(outcome) for outcome in outcomes}
        self.assertEqual(len(set(records.values())), 15)
        from relay_engine import api_service

        for outcome in outcomes:
            label = outcome.partition(' ')[0]
            name = 'Checkout' + label.title().replace('_', '')
            self.assertEqual(records[outcome], 'relay_engine.api_service.' + name)
            self.assertIs(getattr(api_service, name).__base__, api_service.CheckoutSettleDiagnostic)

    def test_job_states_have_distinct_records_at_both_steps(self):
        def refused():
            raise api_writer.WriterUnavailable('busy')

        def fault():
            raise RuntimeError('fixture job fault')

        for expected, submit_job in (
                ('refused', refused), ('fault', fault),
                ('unknown', lambda: api_writer.JobOutcome(False, None, indeterminate=True)),
                ('rolled_back', lambda: api_writer.JobOutcome(False, None)),
                ('committed', lambda: api_writer.JobOutcome(True, True))):
            state, _ = api_checkout._job_state(submit_job)
            self.assertEqual(state, expected)
            if state == 'committed':
                self.assertEqual(self.record('settled'), 'relay_engine.api_service.CheckoutSettled')
                continue
            for step in ('ledger', 'acknowledgement'):
                label = step + '_' + state
                self.assertEqual(self.record(label),
                                 'relay_engine.api_service.Checkout' + label.title().replace('_', ''))


class SettleNeverWritesTests(SettleServiceFixture):
    def test_settle_never_writes(self):
        path = self.seed_owed_end(A, 'open-route', end=False, write=False)
        real = api_checkout.settle_owed_ends
        finished = threading.Event()
        calls = []

        def observe(port, project_id, **kwargs):
            # The supervisor can submit through the same writer during this call.
            local = Mock(wraps=port)
            result = real(local, project_id, **kwargs)
            calls.append((project_id, result, local.submit.call_count, local.submit_declared.call_count))
            finished.set()
            return result

        with patch.object(api_checkout, 'settle_owed_ends', observe):
            writer = self.start(self.service())
            self.assertTrue(finished.wait(WAIT_S), 'the service did not finish the settle')
        self.assertEqual(calls, [(P, (), 0, 0)])
        self.assertEqual([line for line in self.lines if line.startswith('checkout settle:')], [])
        self.assertIsNone(self.ledger_row(writer, path))
        route = self.route(A)
        self.assertEqual((route.ended_at, route.ledger_synced_at), (None, None))


class SettleCallSiteTests(SettleServiceFixture):
    # Lifecycle erratum 17 r2's seven.

    def test_settle_hook_never_blocks_join(self):
        wait_failures = []
        self.addCleanup(self.assertEqual, wait_failures, [])
        self.seed_owed_end(A, 'clone-a')
        entered = threading.Event()
        release = threading.Event()
        real = api_checkout.settle_owed_ends

        def held(*args, **kwargs):
            entered.set()
            if not release.wait(180):
                wait_failures.append('held: release wait returned False')
            return real(*args, **kwargs)

        with patch.object(api_checkout, 'settle_owed_ends', held):
            writer = self.start(self.service())
            self.assertTrue(entered.wait(WAIT_S))
            self.assertIn(P, writer.served_projects())
            self.assertIsNone(self.marker(A))
            # More serves while the settle is held: each join queues and returns, so none waits on it.
            for _ in range(3):
                self.stop_project(writer)
                self.start_project(writer)
            self.assertIsNone(self.marker(A))
            release.set()
            self.wait(lambda: self.marker(A) is not None, 'the settle did not run after the release')

    def test_settle_hook_failure_never_refuses_serve(self):
        from relay_engine import api_service

        self.seed_owed_end(A, 'clone-a')
        calls = []

        def put(_settle, project_id):
            calls.append(('put', project_id))
            raise RuntimeError('fixture queue fault')

        with patch.object(api_service._CheckoutSettle, '_put', put):
            writer = self.start(self.service(writer_hooks=_RecordingHooks(calls)))
        self.assertIn(P, writer.served_projects())
        serving = [call for call in calls if call[0] in ('ledger_serving', 'put')]
        self.assertEqual(serving[:2], [('ledger_serving', P), ('put', P)])
        self.assertEqual([line for line in self.lines if line.startswith('checkout settle:')],
                         [f'checkout settle: {P} - dropped RuntimeError'])
        self.assertIsNone(self.marker(A))

    def test_settle_runs_at_engine_start_and_project_start(self):
        self.seed_owed_end(A, 'clone-a')
        writer = self.start(self.service())
        self.wait(lambda: self.marker(A) is not None, 'the engine start did not settle the owed end')
        self.seed_owed_end_running(writer, B, 'clone-b')
        self.stop_project(writer)
        self.end_while_stopped(writer, B)
        self.assertIsNone(self.marker(B))
        self.start_project(writer)
        self.wait(lambda: self.marker(B) is not None, 'the project start did not settle the owed end')

    seed_owed_end_running = OwedEndSettleTests.seed_owed_end_running

    def test_settle_waits_for_proved_start(self):
        from dataclasses import replace

        real_wait = api_writer.StoreWriter.wait_started

        class Unproved:
            """The writer's port, except that the catalogue identity read finds no row."""

            def __init__(self, port):
                self._port = port

            def read_catalogue(self, fn):
                return None if fn.__name__ == 'identity' else self._port.read_catalogue(fn)

            def __getattr__(self, name):
                return getattr(self._port, name)

        def unproved(writer, *args, **kwargs):
            result = real_wait(writer, *args, **kwargs)
            return replace(result, port=Unproved(result.port))

        def store_stop(root):
            with closing(store_layout.open_catalogue(root)) as catalogue, catalogue:
                store_layout.record_stop(catalogue, 'store', None, 'engine_stop|terminal')

        for label in ('member-unproved', 'open-store-stop'):
            with self.subTest(label):
                if label == 'open-store-stop':
                    # A second born Store, since the refused start above keeps its admission.
                    self.root = self.base / 'store-2'
                    self.admitted = admitted_store_fixture(
                        self.root, P, project_name='settle',
                        seed=lambda root: seed_service_store(root, {}, self.tick))
                self.seed_owed_end(A, f'clone-{label}')
                if label == 'open-store-stop':
                    store_stop(self.root)
                submitted = []
                real_submit = api_writer.StoreWriter.submit

                def submit(writer, project_id, job, submitted=submitted, real_submit=real_submit):
                    if isinstance(job, api_checkout._LedgerJob):
                        submitted.append(job)
                    return real_submit(writer, project_id, job)

                service = self.service()
                with patch.object(api_writer.StoreWriter, 'submit', submit):
                    with patch.object(api_writer.StoreWriter, 'wait_started',
                                      unproved if label == 'member-unproved' else real_wait):
                        try:
                            answer = service.start()
                        except Exception as error:
                            answer = type(error).__name__
                    self.assertIsNone(service._checkout_settle._thread, label)
                    time.sleep(0.5)
                    self.assertEqual(submitted, [], label)
                queued = service._checkout_settle._entries.qsize()
                self.assertEqual((answer, queued), EXPECTED_REFUSED_START[label], label)
                self.assertEqual([line for line in self.lines if line.startswith('checkout settle:')], [])
                self.assertIsNone(self.marker(A))
                service.stop()

    def check_settle_bound(self, service):
        observed = service._checkout_settle.bound_s
        print(f'checkout settle bound: {observed} s')
        self.assertEqual(observed, 1.0, 'expected the injected one-second settle bound')

    def test_settle_bound_rejects_helper_default(self):
        with self.assertRaisesRegex(AssertionError, 'injected one-second settle bound'):
            self.check_settle_bound(self.service())

    def test_settle_bound_rejects_constructor_default(self):
        from relay_engine import api_service

        service = api_service.ApiService(str(self.root), clock=self.now, admission=self.admitted.receipt)
        self.addCleanup(service.stop)
        with self.assertRaisesRegex(AssertionError, 'injected one-second settle bound'):
            self.check_settle_bound(service)

    def test_settle_waits_for_served(self):
        self.seed_owed_end(A, 'clone-a')
        service = self.service(checkout_settle_bound_s=1.0)
        self.check_settle_bound(service)
        writer = self.start(service)
        self.wait(lambda: self.marker(A) is not None, 'the engine start did not settle')
        self.seed_owed_end_running(writer, B, 'clone-b')
        self.stop_project(writer)
        self.end_while_stopped(writer, B)
        jobs = _LedgerJobs(writer, lambda real, job: real(job))
        self.enterContext(patch.object(writer, 'submit', jobs))
        served_hook = threading.Event()
        real_enqueue = writer._hooks._enqueue
        real_authorized = writer._join_authorized

        def enqueue(project_id):
            served_hook.set()
            real_enqueue(project_id)

        def authorized(token, **kwargs):
            # The second check, after ledger_serving, refuses once: the join fails after the hook.
            if served_hook.is_set() and not getattr(authorized, 'used', False):
                authorized.used = True
                return False
            return real_authorized(token, **kwargs)

        with (patch.object(writer._hooks, '_enqueue', enqueue),
              patch.object(writer, '_join_authorized', authorized)):
            writer.request_project_start(P, 'test')
            self.wait(lambda: served_hook.is_set(), 'ledger_serving was not reached')
            self.wait(lambda: f'checkout settle: {P} - not_served' in self.lines,
                      'the bound did not end the wait', timeout=60)
        self.assertNotIn(P, writer.served_projects())
        self.assertEqual(jobs.seen, [])
        self.assertIsNone(self.marker(B))
        ticket = writer.join_project(P)
        self.assertEqual(ticket.wait(time.monotonic() + WAIT_S).state, 'served')
        self.wait(lambda: self.marker(B) is not None, 'the next serve did not settle it')

    def test_settle_without_seal_root(self):
        self.seed_owed_end(A, 'clone-a')
        service = self.service()
        writer = self.start(service)
        self.wait(lambda: self.marker(A) is not None, 'a service with no seal root did not settle')
        self.stop_project(writer)
        self.start_project(writer)
        self.assertIsNone(service._seal_renderer)
        service.stop()
        self.assertIsNone(service.writer)

    def test_seal_hook_raise_skips_settle(self):
        from relay_engine import api_service

        self.seed_owed_end(A, 'clone-a')
        calls = []
        put = []
        real_put = api_service._CheckoutSettle._put

        def recording_put(settle, project_id):
            put.append(project_id)
            return real_put(settle, project_id)

        hooks = _RecordingHooks(calls, raise_serving=True)
        with patch.object(api_service._CheckoutSettle, '_put', recording_put):
            service = self.service(writer_hooks=hooks)
            service.start()
            self.wait(lambda: ('ledger_serving', P) in calls, 'the seal hook was not called')
            ticket = service._join_tickets.get(P)
            if ticket is not None:
                self.assertNotEqual(ticket.wait(time.monotonic() + WAIT_S).state, 'served')
            # Leave time for a put that a faulty fan-out would make after the raise.
            time.sleep(0.5)
        self.assertNotIn(P, service.writer.served_projects())
        self.assertEqual(put, [])
        self.assertIsNone(self.marker(A))

    def test_settle_stops_with_service(self):
        from relay_engine import api_service

        # Part 1: a wait in progress at the drain, with the default bound, ends at once.
        self.seed_owed_end(A, 'clone-a')
        service = self.service(checkout_settle_bound_s=api_service.CHECKOUT_SETTLE_BOUND_S)
        writer = self.start(service)
        self.wait(lambda: self.marker(A) is not None, 'the engine start did not settle')
        settle = service._checkout_settle
        waiting = threading.Event()

        def never_served():
            waiting.set()
            return frozenset()

        with patch.object(writer, 'served_projects', never_served):
            settle.enqueue(P)
            self.assertTrue(waiting.wait(WAIT_S), 'the wait did not begin')
            started = time.monotonic()
            service.stop()
            stopped = time.monotonic() - started
            settle._thread.join(WAIT_S)
        self.assertFalse(settle._thread.is_alive())
        self.assertLess(stopped, WAIT_S)

    def test_settle_takes_no_entry_after_the_drain(self):
        # Part 2: entries taken after the drain begins submit no job, with real owed routes.
        wait_failures = []
        self.addCleanup(self.assertEqual, wait_failures, [])
        self.seed_owed_end(A, 'clone-a')
        self.seed_owed_end(B, 'clone-b')
        entered, release = threading.Event(), threading.Event()
        real = api_checkout.settle_owed_ends

        entries = []

        def held(*args, **kwargs):
            entries.append(args)
            entered.set()
            if not release.wait(180):
                wait_failures.append('held: release wait returned False')
            return real(*args, **kwargs)

        with patch.object(api_checkout, 'settle_owed_ends', held):
            service = self.service()
            writer = self.start(service)
            self.assertTrue(entered.wait(WAIT_S))
            submitted = []
            real_submit, real_declared = writer.submit, writer.submit_declared
            self.enterContext(patch.object(writer, 'submit', lambda *a: submitted.append(a) or real_submit(*a)))
            self.enterContext(patch.object(writer, 'submit_declared',
                                           lambda job: submitted.append(job) or real_declared(job)))
            reads = []
            real_read = writer.read_declared
            self.enterContext(patch.object(writer, 'read_declared',
                                           lambda *a: reads.append(a) or real_read(*a)))
            # The drain begins while the thread is held in its first entry, with one more queued.
            self.enterContext(patch.object(service, 'is_stopping', return_value=True))
            settle = service._checkout_settle
            settle.enqueue(P)
            release.set()
            settle._thread.join(WAIT_S)
        self.assertFalse(settle._thread.is_alive())
        self.assertEqual(submitted, [])
        # The held entry stops before its read. The queued entry never starts.
        self.assertEqual(len(entries), 1)
        self.assertEqual(reads, [])
        self.assertEqual((self.marker(A), self.marker(B)), (None, None))

if __name__ == '__main__':
    unittest.main()

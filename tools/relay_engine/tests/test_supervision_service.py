"""The alpha supervisor is owned by the actual service start and stop."""

from contextlib import ExitStack, closing, contextmanager, redirect_stderr
from dataclasses import asdict
import hashlib
import importlib.util
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from relay_engine import api_act, api_platform, api_schema, api_writer, api_xproject, lifecycle_state, store_layout, supervision
from relay_engine import lifecycle_paths
from relay_engine.tests import test_api_service as service_tests
from relay_engine.api_principals import ServicePrincipal
from relay_engine.operator_queue import kinds, records
from relay_engine.tests.test_operator_bridge_refusals import refuse_origin


class CheckpointSweepFixtureTests(unittest.TestCase):
    def test_checkpoint_fixture_waits_before_writer_submission(self):
        from queue import Queue
        from types import SimpleNamespace

        from relay_engine.tests import test_api_writer, test_operator_daemon_join

        build = supervision.ROW_BUILDERS.get('xproject_sweep')
        self.assertIsNotNone(build, 'the start-sweep row is missing on the base')
        store = test_api_writer.ProjectWriterFixture()
        store.setUp()
        self.addCleanup(store.doCleanups)
        writer = store.writer()
        supervisor = supervision.Supervisor(
            clock_ms=supervision.default_clock_ms, wall_ms=supervision.default_wall_ms,
            tick=threading.Event.wait, deliver=None, notifier='off',
        )
        view_id = writer.store_id()
        supervision.install_view(view_id, supervisor)
        self.addCleanup(supervision.remove_view, view_id)
        self.addCleanup(lambda: supervisor.stop(SimpleNamespace(work=time.monotonic() + 3)))

        entered, release, turn_returned = (threading.Event() for _ in range(3))
        observations = Queue()
        real_status = supervisor.status

        def hold_turn(_connections):
            entered.set()
            if not release.wait(240):
                raise AssertionError('test did not release the held sweep turn')
            return api_writer.JobOutcome(True, None)

        def sweep(port, *_args, **_kwargs):
            port.submit_declared(store.declared(hold_turn))
            turn_returned.set()

        def status():
            status_row = real_status()
            if not turn_returned.is_set():
                observations.put('heartbeat')
            return status_row

        def submit_fixture_operation():
            observations.put('pre-submit')
            return (turn_returned.is_set(), real_status().workers[0].returned_ms)

        fixture_submit = getattr(test_operator_daemon_join, '_submit_checkpoint_fixture_operation',
                                 lambda _owner, _deadline, submit: submit())
        with (patch.object(api_xproject, 'xproject_sweep_pass', side_effect=sweep),
              patch.object(supervisor, 'status', side_effect=status),
              store.pool(1, release) as pool):
            supervisor.start([build(supervision.RowContext({}, None, 'off', writer, None))],
                             {'platform'})
            self.assertTrue(entered.wait(60))
            owner = SimpleNamespace(_delivery_store_id=view_id)
            operation = pool.submit(fixture_submit, owner, time.monotonic() + 180, submit_fixture_operation)
            self.assertEqual(observations.get(timeout=60), 'heartbeat',
                             'fixture crossed pre-submit before the sweep returned')
            self.assertFalse(turn_returned.is_set())
            release.set()
            returned, heartbeat_ms = operation.result(60)
        self.assertTrue(returned)
        self.assertIsNotNone(heartbeat_ms)


class NoticeServiceTests(unittest.TestCase):
    setUp = service_tests.ApiServiceTests.setUp
    start = service_tests.ApiServiceTests.start
    _second_routed_project = service_tests.ApiServiceTests._second_routed_project

    def seed_session(self, project=service_tests.P, seat='planner'):
        with closing(store_layout.open_ledger(self.root, project)) as conn, conn:
            conn.execute("INSERT INTO seat_sessions (id,seat_id,occupant_id,host,host_session_id,"
                         " generation,signed_in_at,last_seen_at)"
                         " SELECT 'session',seat_id,id,'codex','host-session',1,1,1"
                         " FROM seat_occupants WHERE seat_id=? AND ended_at IS NULL", (seat,)).close()

    def serve(self, *, hold=False, controlled=False):
        self.service.bridge_port = 0
        entered = threading.Event()
        self.release = threading.Event()
        self.ready = threading.Event()
        reconcile = self.service._queue_pass

        def first(projects):
            if not entered.is_set():
                entered.set()
                if not self.release.wait(60):
                    return
            reconcile(projects)
            self.ready.set()

        self.enterContext(patch.object(self.service, '_queue_pass', first))
        if controlled:
            self.enterContext(patch.object(supervision.Supervisor, '_run_watchdog',
                                           lambda view: view._watchdog_stop.wait()))
        try:
            self.start()
            self.addCleanup(self.release.set)
            service_tests.wait_for_served(self.service, service_tests.P)
            self.assertTrue(entered.wait(60))
            self.queue = self.service._queue
            self.view = self.service._supervisor
            if not hold:
                self.finish_pass()
        except BaseException:
            self.release.set()
            raise

    def finish_pass(self):
        self.release.set()
        self.assertTrue(self.ready.wait(60))
        self.assertTrue(self.queue.runtime.ready)

    def drain(self):
        with self.view._queue_ready:
            self.assertTrue(self.view._queue_ready.wait_for(lambda: not self.view._outstanding, 60))

    def lookup(self, form='seat'):
        found = self.service.operation_ports['seat.find'].find(
            'codex', 'host-session', None, deadline_at_ms=api_act.monotonic_ms() + 5000)
        self.assertEqual(found.form, form)
        self.drain()

    def items(self, subkind):
        with closing(store_layout.open_catalogue_readonly(self.root)) as conn:
            return [tuple(row) for row in conn.execute(
                "SELECT i.item_id,i.state,(SELECT COUNT(*) FROM queue_notifications n"
                " WHERE n.item_id=i.item_id) FROM queue_items i JOIN queue_conditions c"
                " ON i.item_id=c.item_id WHERE i.subkind=? AND c.closed_at_ms IS NULL", (subkind,))]

    def one_ring(self, subkind):
        items = self.items(subkind)
        self.assertEqual(len(items), 1, items)
        self.assertEqual(items[0][1:], ('pending', 1))
        return items

    def test_record_missing_notice_rings(self):
        self.seed_session()
        self.serve()
        self.lookup()
        first = self.one_ring('seat_record_missing')
        self.lookup()
        self.assertEqual(self.items('seat_record_missing'), first)

    def test_seat_ambiguous_notice_rings(self):
        self.seed_session()
        other, _ = self._second_routed_project()
        self.seed_session(other, 'second-seat')
        self.serve()
        service_tests.wait_for_served(self.service, other)
        self.lookup('unanswerable')
        self.one_ring('seat_ambiguous')

    def test_notice_before_queue_ready_is_not_retried(self):
        self.seed_session()
        self.serve(hold=True)
        refused = threading.Event()
        results = []
        run = self.queue.run

        def observe(operation, args, principal):
            answer = run(operation, args, principal)
            if args.get('subkind') == 'seat_record_missing':
                results.append(answer)
                refused.set()
            return answer

        self.enterContext(patch.object(self.queue, 'run', observe))
        try:
            self.lookup()
            self.assertTrue(refused.wait(60), 'queue never received the lookup notice')
            self.assertEqual(results[0].cause_kind, 'runtime_not_ready')
        finally:
            self.release.set()
        self.finish_pass()
        self.drain()
        self.assertEqual(len(results), 1)
        self.assertEqual(self.items('seat_record_missing'), [])
        self.lookup()
        self.assertEqual(len(results), 2)
        self.one_ring('seat_record_missing')

    def test_recovery_reads_once_when_ready(self):
        self.serve(hold=True, controlled=True)
        principal = ServicePrincipal('supervision')
        calls, answers = [], []
        read = self.queue.open_condition_items

        def observe(who, project):
            result = read(who, project)
            answers.append((who, project, result))
            return result

        def track(method):
            def call(*args, **kwargs):
                if threading.current_thread() is self.view._queue_thread:
                    calls.append(method.__name__)
                return method(*args, **kwargs)
            return call

        self.enterContext(patch.object(self.queue, 'open_condition_items', observe))
        for name in ('read_catalogue', 'catalogue'):
            self.enterContext(patch.object(self.queue.port, name, track(getattr(self.queue.port, name))))
        try:
            self.view._check_workers(principal)
            self.assertEqual(calls, [])
            self.assertFalse(self.view._recovered)
        finally:
            self.release.set()
        self.finish_pass()
        self.view._check_workers(principal)
        self.view._check_workers(principal)
        self.assertEqual(calls, ['read_catalogue'])
        self.assertEqual([(p, project) for p, project, _ in answers], [(principal, None)] * 2)
        self.assertEqual(answers[0][2].cause_kind, 'runtime_not_ready')
        self.assertTrue(self.view._recovered)

    def capture_post(self):
        factory = self.m.TerminalRegistrationContext
        self.entry = supervision.QueueEntry(ServicePrincipal('supervision'), 'open_items',
                                            {'project_id': None}, 'probe', None)

        def capture(*args, **kwargs):
            context = factory(*args, **kwargs)
            self.post = context.post
            self.before = self.post(self.entry)
            return context

        self.enterContext(patch.object(self.m, 'TerminalRegistrationContext', capture))

    def test_post_refused_before_start_and_after_stop(self):
        self.capture_post()
        self.serve()
        self.assertIs(self.before, False)
        self.service.stop()
        with patch.object(self.view, 'post', wraps=self.view.post) as post:
            self.assertIs(self.post(self.entry), False)
            post.assert_not_called()
        with closing(store_layout.open_catalogue(self.root)) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM queue_items').fetchone()[0], 0)

    def test_no_bridge_supervisor_has_no_queue(self):
        self.capture_post()
        self.start()
        view = self.service._supervisor
        self.assertTrue(view._watchdog_thread.is_alive())
        self.assertIsNone(view._queue)
        self.assertIsNone(view._queue_thread)
        self.assertIs(self.post(self.entry), False)

    def test_alarm_row_refused_at_start(self):
        def alarm(_):
            return supervision.RowOutput((), alarm_argv=lambda *_: [])

        with patch.object(supervision, 'ROW_BUILDERS', {'engine_liveness': alarm}):
            with self.assertRaises(self.m.ServiceStartRefused) as error:
                self.service.start()
        self.assertIsInstance(error.exception.__cause__, ValueError)

    def test_recovery_keeps_console_notifier_notice(self):
        request = records.RaiseRequest('notice', 'notifier_unhealthy', None,
                                       {'sentence': 'notifier'}, {}, 'notifier', 'op')
        with closing(store_layout.open_catalogue(self.root)) as conn, conn:
            item = records.raise_item(conn, records.InternalWriter(), request, 100,
                                      enabled=kinds.ENABLED_TAGS)
        self.serve(controlled=True)
        foreign = records.OpenCondition('notice', 'notifier_unhealthy', 'notifier',
                                        item.item_id, {}, 'pending')
        with (patch.object(self.queue, 'open_condition_items', return_value=(foreign,)),
              patch.object(self.queue, 'clear_condition', wraps=self.queue.clear_condition) as clear):
            self.view._check_workers(ServicePrincipal('supervision'))
            self.drain()
            clear.assert_not_called()
        self.assertEqual([r[:2] for r in self.items('notifier_unhealthy')], [(item.item_id, 'pending')])

    def test_bridge_refused_rings_through_the_service(self):
        self.serve()
        self.assertEqual(refuse_origin(self.service._bridge), 403)
        self.drain()
        first = self.one_ring('bridge_refused')
        self.assertEqual(refuse_origin(self.service._bridge), 403)
        self.drain()
        self.assertEqual(self.items('bridge_refused'), first)


class SupervisionServiceTests(unittest.TestCase):
    setUp = service_tests.ApiServiceTests.setUp
    start = service_tests.ApiServiceTests.start
    connect = service_tests.ApiServiceTests.connect

    def view(self):
        return supervision.view_for(store_layout.read_store_id(self.root))

    @staticmethod
    def row(name, run_pass, *, at_start=True):
        return supervision.WorkerSpec(name, 'platform', 60, at_start, run_pass)

    def test_service_starts_supervisor(self):
        with patch.object(supervision, 'ROW_BUILDERS', {}):
            ready, _ = self.start()
        self.assertTrue(ready.is_file())
        view = self.view()
        self.assertIsInstance(view, supervision.Supervisor)
        self.assertEqual(view.status().workers, ())
        self.assertTrue(view._watchdog_thread.is_alive())
        self.service.stop()
        self.assertIsNone(self.view())
        self.assertFalse(view._watchdog_thread.is_alive())

    def test_sweep_first_run_is_wired_and_stops_before_writer(self):
        observed = []
        entered = threading.Event()

        def sweep(writer, scope, now_ms, *, principal, stop):
            observed.append((writer, scope, now_ms, principal.service, stop))
            entered.set()

        with patch.object(api_xproject, 'xproject_sweep_pass', side_effect=sweep):
            self.start()
            view = self.view()
            self.assertIn('xproject_sweep', view._workers)
            worker = view._workers['xproject_sweep']
            self.assertTrue(entered.wait(60), 'first sweep must not wait for the tick')
            self.assertEqual(len(observed), 1)
            writer, scope, _now, principal, stop = observed[0]
            self.assertIs(writer, self.service.writer)
            self.assertIsNone(scope)
            self.assertEqual(principal, 'xproject_transfer')
            self.assertIs(stop, worker.stop)
            self.assertIn('engine_liveness', view._workers)
            real_settle = writer.settle_private_io

            def settle(*args, **kwargs):
                self.assertTrue(stop.is_set())
                self.assertFalse(worker.thread.is_alive())
                return real_settle(*args, **kwargs)

            with patch.object(writer, 'settle_private_io', side_effect=settle) as settled:
                self.service.stop()
                self.assertEqual(settled.call_count, 1)

    def test_alpha_row_set_only(self):
        ran = threading.Event()

        def build(context):
            self.assertIsNone(context.deliver)
            self.assertIn('engine.status', context.operation_ports)
            return supervision.RowOutput((self.row('engine_liveness', lambda _: ran.set()),))

        def ignored(_):
            self.fail('a non-alpha builder was invoked')

        with patch.object(supervision, 'ROW_BUILDERS', {
            'queue_reconcile': ignored, 'engine_liveness': build,
        }):
            self.start()
        self.assertTrue(ran.wait(60))
        self.assertEqual(tuple(worker.name for worker in self.view().status().workers), ('engine_liveness',))

    def test_supervisor_start_fault_after_a_worker_started(self):
        ran = threading.Event()
        started = []
        real_start = threading.Thread.start

        def start(thread):
            if thread.name == 'queue_question_ingest':
                self.assertTrue(ran.wait(60))
                raise RuntimeError('second supervision worker refused')
            real_start(thread)
            if thread.name in ('engine_liveness', 'supervision-watchdog'):
                started.append(thread)

        def build(_):
            return supervision.RowOutput((
                self.row('engine_liveness', lambda _: ran.set()),
                self.row('queue_question_ingest', lambda _: None),
            ))

        with (patch.object(supervision, 'ROW_BUILDERS', {'engine_liveness': build}),
              patch.object(threading.Thread, 'start', start)):
            with self.assertRaisesRegex(self.m.ServiceStartRefused, '^start_fault$'):
                self.service.start()
        self.assertEqual([thread.name for thread in started], ['engine_liveness'])
        self.addCleanup(started[0].join, 4)
        self.assertFalse(started[0].is_alive())
        self.assertIsNone(self.view())
        self.assertIsNone(self.service.ready_path)

    def test_service_start_fault_after_supervisor_started(self):
        acquired = []
        ran = threading.Event()

        def build(_):
            return supervision.RowOutput((self.row('engine_liveness', lambda _: ran.set()),))

        def export(*_args, **_kwargs):
            view = self.view()
            self.assertIsInstance(view, supervision.Supervisor)
            self.assertTrue(view._watchdog_thread.is_alive())
            self.assertTrue(ran.wait(60))
            worker = view._workers['engine_liveness'].thread
            self.assertTrue(worker.is_alive())
            acquired.append((view, worker))
            raise self.m.ServiceStartRefused('start_fault')

        with (patch.object(supervision, 'ROW_BUILDERS', {'engine_liveness': build}),
              patch.object(api_schema, 'export_schema', side_effect=export)):
            with self.assertRaisesRegex(self.m.ServiceStartRefused, '^start_fault$'):
                self.service.start()
        self.assertEqual(len(acquired), 1)
        view, worker = acquired[0]
        self.assertFalse(view._watchdog_thread.is_alive())
        self.assertFalse(worker.is_alive())
        self.assertIsNone(self.view())

    def test_engine_status_keys_unchanged_with_supervision(self):
        ran = threading.Event()

        def build(_):
            return supervision.RowOutput((self.row('engine_liveness', lambda _: ran.set()),))

        with patch.object(supervision, 'ROW_BUILDERS', {'engine_liveness': build}):
            self.start()
        self.assertTrue(ran.wait(60))
        observed = []
        state_json = lifecycle_state.state_json

        def capture(state):
            observed.append(state.workers)
            return state_json(state)

        with patch.object(lifecycle_state, 'state_json', capture):
            response = self.connect().call('engine.status', {})
        self.assertEqual(set(response['result']), {
            'state', 'pid', 'held_causes', 'stopped_at', 'stopped_by', 'holder', 'projects',
        })
        self.assertEqual(observed, [(asdict(self.view().status().workers[0]),)])

    def test_queue_loops_unchanged_in_7a(self):
        queue_pass = threading.Event()
        notify_pass = threading.Event()
        self.service.bridge_port = 0
        self.service._notifier_mode = 'configured'
        self.service.queue_notifier = ('notify-send', lambda _: None)
        real_queue_pass = self.service._queue_pass

        def reconcile(projects):
            real_queue_pass(projects)
            queue_pass.set()

        def unexpected_row(_):
            self.fail('the legacy queue must not become a supervisor row')

        with (patch.object(supervision, 'ROW_BUILDERS', {'queue_reconcile': unexpected_row}),
              patch.object(self.service, '_queue_pass', side_effect=reconcile),
              patch.object(self.m.notifier, 'notify_pass', side_effect=lambda *a, **k: notify_pass.set())):
            self.start()
            self.assertTrue(queue_pass.wait(60))
            self.assertTrue(notify_pass.wait(60))
            view = self.view()
            self.assertIsInstance(view, supervision.Supervisor)
            self.assertEqual(view.status().workers, ())
            self.assertIs(view._queue, self.service._queue)
            self.assertTrue(view._queue_thread.is_alive())
            self.service.stop()

    def test_supervisor_stop_inside_landed_attempt(self):
        module = os.path.realpath(__file__)
        parent = ['parent-module', module, hashlib.sha256(Path(module).read_bytes()).hexdigest(),
                  sys.dont_write_bytecode, sys.pycache_prefix,
                  os.path.exists(importlib.util.cache_from_source(module))]
        # Keep the records separate from unittest progress in a combined log.
        print('\n' + json.dumps(parent), flush=True)
        for mode in ('blocked', 'idle'):
            with _stop_scratch(self) as (root, identity), self.subTest(mode=mode):
                child = subprocess.run(
                    [sys.executable, '-B', '-c',
                     'from relay_engine.tests.test_supervision_service import run_stop_witness; '
                     'run_stop_witness()'],
                    env=dict(os.environ, RELAY_7A_STOP_MODE=mode, RELAY_7A_STOP_ROOT=str(root)),
                    capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(_directory_identity(root), identity, root)
                events = [json.loads(line) for line in child.stdout.splitlines() if line.startswith('[')]
                observed = dict((event[0], event[1:]) for event in events)
                failure = (child.returncode, child.stdout, child.stderr)
                self.assertIn('scratch-base', observed, failure)
                event = observed['scratch-base']
                name, device, inode, size = event[:4]
                self.assertLessEqual(size, 104 if sys.platform == 'darwin' else 108, failure)
                _check_module_origin(self, event, parent)
                print('\n' + json.dumps(['child-module', mode, *event[4:]]), flush=True)
                if mode == 'blocked':
                    _check_blocked_base(self, root, name, device, inode)
                else:
                    self.assertEqual(os.listdir(root), [], failure)
                self.assertIn('supervisor', observed, failure)
                self.assertIn('writer', observed, failure)
                names = [event[0] for event in events]
                self.assertEqual(len(names), len(set(names)), failure)
                _, origin, active, work, hard = observed['supervisor']
                self.assertEqual(observed['writer'][1], origin, failure)
                self.assertLess(observed['writer'][0], hard, failure)
                self.assertLess(observed['supervisor'][0], active, failure)
                self.assertLess(names.index('listener-closed'), names.index('supervisor'), failure)
                self.assertIn('flag', observed, failure)
                self.assertLess(observed['flag'][0], active, failure)
                self.assertLess(names.index('supervisor-return'), names.index('writer'), failure)
                if mode == 'blocked':
                    self.assertLess(names.index('flag'), names.index('worker-joined'), failure)
                    self.assertEqual(observed['join-budget'][1], work, failure)
                    self.assertGreater(observed['join-budget'][0], 0, failure)
                    self.assertLess(names.index('worker-joined'), names.index('straggler-flushed'), failure)
                    self.assertLess(names.index('straggler-flushed'), names.index('writer'), failure)
                    self.assertEqual(observed['straggler-flushed'][0], 'engine_liveness', failure)
                    self.assertEqual(observed['supervisor-return'][0], ['engine_liveness'], failure)
                    self.assertIn('hard-observer', observed, failure)
                    self.assertGreaterEqual(observed['hard-observer'][0], hard, failure)
                    self.assertEqual(observed['hard-observer'][1], origin, failure)
                    self.assertNotIn('stop-return', observed, failure)
                    self.assertNotIn('Ran ', child.stderr, failure)
                else:
                    self.assertEqual(child.returncode, 0, failure)
                    self.assertEqual(observed['supervisor-return'][0], [], failure)
                    self.assertNotIn('straggler-flushed', observed, failure)
                    self.assertNotIn('hard-observer', observed, failure)
                    self.assertFalse(observed['stop-return'][2], failure)
                    self.assertEqual(observed['stop-return'][1], 0, failure)
                    self.assertLess(observed['stop-return'][0], work, failure)

    def stop_witness(self, mode):
        wait_failures = []
        self.addCleanup(self.assertEqual, wait_failures, [])
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def run_pass(_):
            entered.set()
            if mode == 'blocked':
                if not release.wait(180):
                    wait_failures.append('run_pass: release wait returned False')

        def build(_):
            return supervision.RowOutput((self.row('engine_liveness', run_pass),))

        def emit(event, *payload):
            print(json.dumps([event, *payload]), flush=True)

        class Stderr(StringIO):
            flushed = False

            def flush(self):
                if not self.flushed and 'engine_liveness' in self.getvalue().splitlines():
                    self.flushed = True
                    emit('straggler-flushed', 'engine_liveness')

        self.service.arm_foreground()
        epoch = self.service._foreground
        with patch.object(supervision, 'ROW_BUILDERS', {'engine_liveness': build}):
            self.start()
        self.assertTrue(entered.wait(60))
        view = self.view()
        worker = view._workers['engine_liveness']
        if mode == 'idle':
            until = time.monotonic() + 60
            while worker.heartbeat.returned_ms is None and time.monotonic() < until:
                time.sleep(0.005)
            self.assertIsNotNone(worker.heartbeat.returned_ms)
        self.addCleanup(worker.thread.join, 6)
        self.addCleanup(release.set)
        actual_join = worker.thread.join
        actual_begin = view.begin_stop
        actual_stop = view.stop
        actual_retire = self.service._stop_supervisor
        actual_settle = self.service.writer.settle_service_stop
        actual_hard = epoch.seal_at_hard_cutoff
        actual_clock = view._clock_ms
        control = os.environ.get('RELAY_7A_STOP_CONTROL')
        last_clock = None

        def clock():
            nonlocal last_clock
            value = actual_clock()
            if threading.current_thread() is threading.main_thread():
                last_clock = value
            return value

        def begin():
            already_flagged = worker.stop.is_set()
            actual_begin()
            if not already_flagged:
                self.assertTrue(worker.stop.is_set())
                emit('flag', time.monotonic())

        def join(timeout=None):
            attempt = epoch.attempt
            if mode == 'blocked':
                self.assertEqual(timeout, max(0, int(attempt.work * 1000) - last_clock) / 1000)
                emit('join-budget', timeout, attempt.work)
            actual_join(75 if control == 'fixed-75' else timeout)
            if mode == 'blocked' and worker.thread.is_alive():
                # The production millisecond clock may return from join just
                # below work. Exercise the legal schedule where the next step
                # runs at the cutoff, after observing the actual join budget.
                while (remaining := attempt.work - time.monotonic()) > 0:
                    time.sleep(remaining)
            emit('worker-joined')

        def stop(attempt):
            self.assertIsNone(self.service._listener)
            emit('listener-closed')
            emit('supervisor', time.monotonic(), attempt.origin, attempt.active, attempt.work, attempt.hard)
            if control == 'idle-wait-until-work':
                time.sleep(max(0, attempt.work - time.monotonic()))
            result = actual_stop(attempt)
            emit('supervisor-return', result.stragglers)
            return result

        def settle(attempt):
            emit('writer', time.monotonic(), attempt.origin)
            result = actual_settle(attempt)
            if control == 'writer-first':
                actual_retire(attempt)
            return result

        def hard(attempt):
            emit('hard-observer', time.monotonic(), attempt.origin)
            actual_hard(attempt)

        with ExitStack() as stack:
            stack.enter_context(redirect_stderr(Stderr()))
            for target, method, replacement in (
                (view, '_clock_ms', clock), (view, 'begin_stop', begin), (view, 'stop', stop),
                (worker.thread, 'join', join), (self.service.writer, 'settle_service_stop', settle),
                (epoch, 'seal_at_hard_cutoff', hard),
            ):
                stack.enter_context(patch.object(target, method, replacement))
            if control == 'writer-first':
                stack.enter_context(patch.object(self.service, '_stop_supervisor', lambda _: None))
            result = self.service.stop()
            emit('stop-return', time.monotonic(), result, worker.thread.is_alive())


def _directory_identity(path):
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode):
        raise AssertionError(('expected a directory', path, info))
    return info.st_dev, info.st_ino, info.st_uid


@contextmanager
def _stop_scratch(case):
    # The blocked child exits without running its cleanup. Its parent owns this tree.
    root = Path(tempfile.mkdtemp(prefix='e-', dir=os.path.realpath('/tmp')))
    identity = _directory_identity(root)
    case.assertEqual(identity[2], os.getuid(), root)
    try:
        case.assertEqual(stat.S_IMODE(os.lstat(root).st_mode), 0o700, root)
        yield root, identity
    finally:
        case.assertEqual(_directory_identity(root), identity, root)
        shutil.rmtree(root)
        with case.assertRaises(FileNotFoundError):
            os.lstat(root)


def _check_blocked_base(case, root, name, device, inode):
    case.assertEqual(os.listdir(root), [name])
    case.assertEqual(_directory_identity(root / name), (device, inode, os.getuid()))


def _setup_stop_witness(case, root):
    factory = tempfile.TemporaryDirectory
    redirected = False

    def allocate(*args, **kwargs):
        nonlocal redirected
        directory = kwargs['dir'] if 'dir' in kwargs else None
        if len(args) > 2:
            directory = args[2]
        if not args and directory == '/tmp' and 'prefix' in kwargs and kwargs['prefix'] == 'as-':
            case.assertFalse(redirected, 'duplicate stop fixture')
            redirected = True
            kwargs['dir'] = root
        else:
            if directory is None:
                directory = tempfile.gettempdir()
            case.assertEqual(os.path.commonpath((root, os.path.realpath(directory))), str(root))
        return factory(*args, **kwargs)

    with patch.object(tempfile, 'TemporaryDirectory', side_effect=allocate):
        case.setUp()
    case.assertTrue(redirected, 'missing stop fixture')
    case.assertEqual(case.base.parent, root)
    case.assertTrue(case.base.name.startswith('as-'))


def _check_module_origin(case, event, parent_record):
    module, digest, no_write, _, _ = event[4:]
    case.assertEqual(module, parent_record[1])
    case.assertEqual(digest, parent_record[2])
    case.assertIs(no_write, True)


def run_stop_witness():
    # Blocked mode deliberately exits through the product hard observer in its own process.
    case = SupervisionServiceTests('test_supervisor_stop_inside_landed_attempt')
    root = Path(os.environ['RELAY_7A_STOP_ROOT'])
    try:
        _setup_stop_witness(case, root)
        device, inode, _ = _directory_identity(case.base)
        path = lifecycle_paths.socket_path(store_layout.read_store_id(case.root), platform=sys.platform,
                                           environ=os.environ, home=str(case.home))
        size = len(os.fsencode(path)) + 1
        module = os.path.realpath(__file__)
        event = ['scratch-base', case.base.name, device, inode, size, module,
                 hashlib.sha256(Path(module).read_bytes()).hexdigest(), sys.dont_write_bytecode,
                 sys.pycache_prefix, os.path.exists(importlib.util.cache_from_source(module))]
        print(json.dumps(event), flush=True)
        case.stop_witness(os.environ['RELAY_7A_STOP_MODE'])
    finally:
        case.doCleanups()

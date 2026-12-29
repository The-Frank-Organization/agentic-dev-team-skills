"""Witnesses for root-aware lifecycle status."""
import contextlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
import io
import itertools
import json
import os
import select
from shlex import quote
import shutil
import socket
import subprocess
import sys
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from relay_engine import adt_cli, api_client, api_compose, api_definitions as d, api_platform, api_protocol
from relay_engine import api_registry, api_schema, api_wire, errors, jcs
from relay_engine import lifecycle_paths, lifecycle_state as state, store_backup, store_cli, store_layout, version


class EngineStateTests(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(tempfile.TemporaryDirectory())
        self.ready_path = str(Path(self.root) / 'ready.json')
        self.ready = api_client.ReadyFile(self.ready_path, str(Path(self.root) / 'api.sock'),
                                          'a' * 32, 'b' * 64, 'c' * 64, 4242)

    def test_not_answering_pid_pairs_with_ready_path(self):
        for pid, path in ((4242, None), (None, self.ready_path)):
            with self.subTest(pid=pid, path=path), self.assertRaises(ValueError):
                state.EngineState('not answering', None, pid, None, (), None, None, (), (),
                                  (), None, 'normal', path, None, state.RestoreNotChecked())

    def test_held_probe_unavailable_is_not_answering_without_pid(self):
        for kind in ('invalid_unavailable', 'timed_out'):
            with self.subTest(kind=kind), contextlib.ExitStack() as stack:
                stack.enter_context(patch.object(state, '_probe_held_diagnostic',
                                                return_value=state.HeldProbeOutcome(kind)))
                identity = stack.enter_context(patch.object(store_layout, 'read_store_id'))
                normal_probe = stack.enter_context(patch.object(api_client, 'read_ready_file'))
                result = state.engine_state(self.root, probe=self.fail, lock=self.fail,
                                            clock=time.monotonic)
                self.assertEqual(result.state, 'not answering')
                self.assertIsNone(result.pid)
                self.assertIsNone(result.normal_ready_path)
                self.assertIsNone(result.build_id)
                self.assertIsNone(result.down_reason)
                self.assertEqual(result.restore_observation, state.RestoreNotChecked())
                self.assertEqual(state.state_json(result), {
                    'state': 'not_answering', 'pid': None, 'held_causes': [],
                    'stopped_at': None, 'stopped_by': None, 'holder': None, 'projects': [],
                })
                identity.assert_not_called()
                normal_probe.assert_not_called()

    def ready_observation(self, probe_result):
        def probe(ready, *, deadline):
            self.assertIs(ready, self.ready)
            self.assertGreater(deadline, time.monotonic())
            return probe_result

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(state, '_probe_held_diagnostic',
                                            return_value=state.HeldProbeOutcome('absent')))
            identity = stack.enter_context(patch.object(store_layout, 'read_store_id',
                                                       return_value=self.ready.store_id))
            stack.enter_context(patch.object(lifecycle_paths, 'ready_file_path',
                                            return_value=self.ready_path))
            stack.enter_context(patch.object(api_client, 'read_ready_file', return_value=self.ready))
            result = state.engine_state(self.root, probe=probe, lock=self.fail, clock=time.monotonic)
            identity.assert_called_once_with(os.path.realpath(self.root))
            return result

    def test_ready_timeout_preserves_decimal_pid_and_path(self):
        result = self.ready_observation(state.ProbeResult('timeout', None, None))
        self.assertEqual(result.state, 'not answering')
        self.assertEqual(result.pid, 4242)
        self.assertEqual(result.normal_ready_path, self.ready_path)
        self.assertEqual(result.restore_observation, state.RestoreNotChecked())
        self.assertEqual(state.state_json(result)['pid'], '4242')

    def test_ready_refusal_is_down_without_a_restore_check(self):
        result = self.ready_observation(state.ProbeResult('refused', None, None))
        self.assertEqual(result.state, 'down')
        self.assertEqual(result.normal_ready_path, self.ready_path)
        self.assertEqual(result.restore_observation, state.RestoreNotChecked())
        self.assertNotEqual(result.down_reason, 'ordinary')

    def running(self):
        return self.ready_observation(state.ProbeResult('answered', {
            'state': 'running', 'pid': '4242', 'held_causes': [], 'stopped_at': None,
            'stopped_by': None, 'holder': None, 'projects': [],
        }, 'd' * 64))

    def test_running_build_id_is_the_answering_process(self):
        result = self.running()
        self.assertEqual(result.state, 'running')
        self.assertEqual(result.build_id, 'd' * 64)
        self.assertNotEqual(result.build_id, self.ready.build_id)

    def test_ordinary_workers_empty_before_supervision(self):
        self.assertEqual(self.running().workers, ())
        diagnostic = state.DiagnosticEngineState(
            state.HeldDiagnosticObservation('a' * 32, 'b' * 64, 'c' * 64,
                                            ('catalogue_unopenable',)),
            4242, (), state.RestoreNotChecked())
        self.assertIsNone(diagnostic.workers)

    def open_store(self):
        root = str(Path(self.root).resolve() / 'store')
        conn = store_layout.open_catalogue(root, kind='isolated')
        (Path(root) / 'api-service.lock').touch(mode=0o600)
        return root, conn

    def without_ready(self, root, **kwargs):
        with patch.object(state, '_probe_held_diagnostic', return_value=state.HeldProbeOutcome('absent')):
            with patch.object(lifecycle_paths, 'ready_file_path', return_value=self.ready_path):
                return state.engine_state(root, probe=self.fail, lock=store_cli.held_store,
                                          clock=time.monotonic, **kwargs)

    def test_stopped_read_through_non_service_writer(self):
        root, conn = self.open_store()
        with contextlib.closing(conn):
            store_layout.record_stop(conn, 'store', None, 'test operator')
            conn.commit()
            stopped_at = store_layout.open_stops(conn)[0].stopped_at
        wal = Path(str(store_layout.catalogue_path(root)) + '-wal')
        self.assertFalse(wal.exists())
        read = store_layout.open_stops

        def read_while_locked(db):
            with self.assertRaises(store_cli.StoreBusy):
                with store_cli.held_store(root, 'adt store inspect'):
                    self.fail('the status lock was not held through the callback')
            return read(db)

        with patch.object(store_layout, 'open_stops', side_effect=read_while_locked) as opened:
            result = self.without_ready(root)
        self.assertEqual(opened.call_count, 1)
        self.assertEqual(result.state, 'stopped')
        self.assertEqual(result.stopped_by, 'test operator')
        self.assertEqual(result.stopped_since, stopped_at.replace('+00:00', 'Z'))
        self.assertEqual(result.restore_observation, state.RestoreClear())
        self.assertFalse(wal.exists())
        with store_cli.held_store(root, 'adt store inspect'):
            pass

    def test_replaced_catalogue_after_writer_start_reads_down(self):
        from relay_engine import api_writer

        root, conn = self.open_store()
        conn.close()
        catalogue = Path(store_layout.catalogue_path(root))
        original = catalogue.stat()
        replacement = catalogue.with_name('replacement.sqlite')
        replacement.write_bytes(catalogue.read_bytes())
        read_declared = api_writer.StoreWriter.read_declared
        refused = []

        def replace_before_read(writer, declared, callback):
            os.replace(replacement, catalogue)
            self.assertNotEqual(catalogue.stat().st_ino, original.st_ino)
            try:
                return read_declared(writer, declared, callback)
            except api_writer.UndeclaredFile as error:
                refused.append(error)
                raise

        with patch.object(api_writer.StoreWriter, 'read_declared', replace_before_read):
            result = self.without_ready(root)
        self.assertEqual(len(refused), 1)
        self.assertEqual((result.state, result.down_reason, result.restore_observation),
                         ('down', 'identity_unavailable', state.RestoreClear()))

    def test_restore_observation_checked_vs_unchecked(self):
        root, conn = self.open_store()
        conn.close()
        for guard_result, expected in (
            (store_backup.UnfinishedRestore('job', 'backup'), state.RestoreUnfinished('job', 'backup')),
            (store_backup.RestoreAmbiguous(('b', 'a')), state.RestoreAmbiguousObservation(('b', 'a'))),
            (OSError('broken recovery'), state.RestoreCheckFailed('OSError')),
        ):
            with self.subTest(expected=expected):
                def guard(selected):
                    self.assertEqual(Path(selected), Path(root))
                    with self.assertRaises(store_cli.StoreBusy):
                        with store_cli.held_store(root, 'adt store inspect'):
                            self.fail('guard ran outside the status lock')
                    if isinstance(guard_result, Exception):
                        raise guard_result
                    return guard_result

                with patch.object(store_backup, 'unfinished_restore', side_effect=guard) as checked:
                    with patch.object(store_layout, 'open_stops') as opened:
                        result = self.without_ready(root)
                self.assertEqual(checked.call_count, 1)
                opened.assert_not_called()
                self.assertEqual(result.restore_observation, expected)
                self.assertEqual((result.state, result.down_reason), ('down', 'restore_blocked'))
        self.assertEqual(self.without_ready(root).restore_observation, state.RestoreClear())
        with store_cli.held_store(root, 'engine'):
            result = self.without_ready(root)
        self.assertEqual((result.state, result.holder.pid), ('busy', os.getpid()))
        self.assertEqual(result.restore_observation, state.RestoreNotChecked())

    def test_restore_guard_lines_and_observations(self):
        root, conn = self.open_store()
        conn.close()
        backup = '/saved/shared backup'
        single = (f'A restore of store {root} from {backup} (job one) began to replace the store '
                  'and did not finish. The engine cannot start. No adt command can finish it. '
                  f'Leave {root}, {root}/recovery/one and {backup} unchanged.')
        failed = (f'The engine store at {root} could not be checked for an unfinished restore '
                  '(OSError: broken recovery). Run this command again; if this line repeats, '
                  'the store needs the operator.')
        cases = [
            (store_backup.UnfinishedRestore('one', backup), state.RestoreUnfinished('one', backup), single),
            (OSError('broken recovery'), state.RestoreCheckFailed('OSError'), failed),
        ]
        for jobs in (('b', 'a'), ('a', 'b', 'c')):
            multiple = (f'Restores of store {root} (jobs {", ".join(jobs)}) began to replace the store '
                        'and did not finish. The engine cannot start. Do not choose a backup. '
                        f'Leave {root} and every folder in {root}/recovery unchanged.')
            cases.append((store_backup.RestoreAmbiguous(jobs), state.RestoreAmbiguousObservation(jobs), multiple))
        for result, observation, line in cases:
            with (self.subTest(observation=observation),
                  patch.object(store_backup, 'unfinished_restore', side_effect=[result])):
                status = self.without_ready(root)
                self.assertEqual((status.state, status.down_reason), ('down', 'restore_blocked'))
                self.assertEqual(status.restore_observation, observation)
                self.assertEqual(status.lines, (line,))

    def test_engine_state_five_states(self):
        root, conn = self.open_store()
        with contextlib.closing(conn):
            down = self.without_ready(root)
            self.assertEqual((down.state, down.down_reason), ('down', 'ordinary'))
            store_layout.record_stop(conn, 'store', None, 'test operator')
            conn.commit()
        self.assertEqual(self.ready_observation(state.ProbeResult('refused', None, None)).state, 'down')
        states = [down, self.without_ready(root), self.running(),
                  self.ready_observation(state.ProbeResult('timeout', None, None))]
        with store_cli.held_store(root, 'engine'):
            states.append(self.without_ready(root))
        self.assertEqual([result.state for result in states],
                         ['down', 'stopped', 'running', 'not answering', 'busy'])
        for result in states:
            self.assertTrue(result.lines)

    def test_stale_ready_socket_refusal_reads_down(self):
        with (tempfile.TemporaryDirectory(dir='/tmp') as tmp,
              patch.object(lifecycle_paths, 'read_held_locator', return_value=None),
              patch.object(store_layout, 'read_store_id', return_value=self.ready.store_id),
              patch.object(lifecycle_paths, 'ready_file_path', return_value=self.ready_path)):
            for reason in ('missing', 'no-listener'):
                with self.subTest(reason=reason):
                    socket_path = str(Path(tmp) / (reason + '.sock'))
                    if reason == 'no-listener':
                        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as abandoned:
                            abandoned.bind(socket_path)
                    ready = replace(self.ready, socket=socket_path)
                    with patch.object(api_client, 'read_ready_file', return_value=ready):
                        result = state.engine_state(self.root, probe=state.probe_ready_status,
                                                    lock=self.fail, clock=time.monotonic)
                    self.assertEqual((result.state, result.pid, result.normal_ready_path),
                                     ('down', None, self.ready_path))
            ready = replace(self.ready, socket=str(Path(tmp) / 'silent.sock'))
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
                listener.bind(ready.socket)
                listener.listen()
                listener.settimeout(60.0)
                self.assertEqual(state.probe_ready_status(ready, deadline=time.monotonic() + 1.0),
                                 state.ProbeResult('timeout', None, None))
                peer, _ = listener.accept()
                with peer:
                    peer.settimeout(60.0)
                    self.assertTrue(peer.recv(4096), 'the silent listener must receive the probe')

    def test_probe_connects_then_reads_engine_status(self):
        payload = {'state': 'running', 'pid': '4242', 'held_causes': [], 'stopped_at': None,
                   'stopped_by': None, 'holder': None, 'projects': []}
        # This handler and graph are test-only until the lifecycle service step.
        op = d.OperationDef('engine.status', d.TypeRef('SchemaArgs'), d.TypeRef('FixtureStatus'),
                            d.TypeRef('ApiError'), 'unsigned', 'pure_observation', 'read_repeat', 'none')
        types = (
            d.TypeDef('FixtureEmpty', d.LiteralSet(('unused',))),
            d.TypeDef('FixtureNull', d.Nullable(d.TypeRef('FixtureEmpty'))),
            d.TypeDef('FixtureList', d.Array(d.TypeRef('FixtureEmpty'), 16)),
            d.TypeDef('FixtureStatus', d.Record(tuple(d.FieldDef(key, d.TypeRef(node)) for key, node in (
                ('state', 'OpaqueId'), ('pid', 'UInt64'), ('held_causes', 'FixtureList'),
                ('stopped_at', 'FixtureNull'), ('stopped_by', 'FixtureNull'),
                ('holder', 'FixtureNull'), ('projects', 'FixtureList'))))),
        )
        component = api_compose.ApiComponent('status_fixture', d.DefinitionGraph(types, (op,), d.TypeRef('ApiError')),
                                             {op.name: lambda *_: payload}, lambda _: object())
        composed = api_compose.compose_components((api_platform.platform_component(), component))
        registry = api_registry.compile_registry(composed.definitions, composed.handlers, (errors.api_error_catalog(),))
        schema = api_schema.export_schema(registry, '3.0')
        answering_build = 'd' * 64
        runtime = api_protocol.RuntimeContext(self.ready.store_id, 'isolated', 'runtime', '3.0.0',
                                              answering_build, True, {'3.0': schema})
        ports = {'engine.status': object()}

        def dispatch(connection, request):
            return api_protocol.dispatch_api(connection, request, runtime, registry, ports)

        fresh = api_protocol.initial_connection_state()
        rejected = dispatch(fresh, api_wire.ApiRequest('1', 'engine.status', {}))
        self.assertEqual(rejected.response['error']['cause']['kind'], 'handshake_required')
        connected = dispatch(fresh, api_wire.ApiRequest('1', 'protocol.connect',
                                                       {'supported': {'min': '3.0', 'max': '3.0'}}))
        rejected = dispatch(connected.state, api_wire.ApiRequest('2', 'service.status', {}))
        self.assertEqual(rejected.response['error']['cause']['kind'], 'unknown_operation')

        # Keep the Unix socket below the Darwin pathname limit.
        tmp = self.enterContext(tempfile.TemporaryDirectory(dir='/tmp'))
        ready = api_client.ReadyFile(self.ready_path, str(Path(tmp) / 'a.sock'),
                                     self.ready.store_id, self.ready.build_id, schema.digest, 4242)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(ready.socket)
            listener.listen()
            listener.settimeout(60)

            def serve():
                seen = []
                peer, _ = listener.accept()
                with peer:
                    peer.settimeout(60)
                    connection = fresh
                    decoder = api_wire.ApiFrameDecoder()
                    while chunk := peer.recv(4096):
                        for frame in decoder.feed(chunk):
                            request = api_wire.decode_api_frame(frame, registry)
                            seen.append(request.op)
                            result = dispatch(connection, request)
                            connection = result.state
                            response = jcs.jcs_encode(result.response)
                            peer.sendall(len(response).to_bytes(4, 'big') + response)
                return seen

            probe = state.probe_ready_status
            with ThreadPoolExecutor(max_workers=1) as pool:
                served = pool.submit(serve)
                result = probe(ready, deadline=time.monotonic() + 1.0)
                self.assertEqual(served.result(), ['protocol.connect', 'engine.status'])
        self.assertEqual(result, state.ProbeResult('answered', payload, answering_build))

    def test_stale_busy_pointer_invalidation_spends_only_remaining_budget(self):
        mark = [10.0]

        def held(root, *, socket_budget, verified_pid):
            self.assertEqual(root, str(Path(self.root).resolve()))
            self.assertEqual(socket_budget(), 10.5)
            mark[0] = 10.4
            return state.HeldProbeOutcome('stale_safe')

        def normal(ready, *, deadline):
            self.assertIs(ready, self.ready)
            self.assertEqual(deadline, 10.5)
            return state.ProbeResult('timeout', None, None)

        def busy(*_):
            raise store_cli.StoreBusy(None)

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(state, '_probe_held_diagnostic', side_effect=held))
            pointer = stack.enter_context(patch.object(lifecycle_paths, 'read_held_locator', return_value=None))
            identity = stack.enter_context(patch.object(store_layout, 'read_store_id',
                                                       return_value=self.ready.store_id))
            stack.enter_context(patch.object(lifecycle_paths, 'ready_file_path', return_value=self.ready_path))
            stack.enter_context(patch.object(api_client, 'read_ready_file', return_value=self.ready))
            stack.enter_context(patch.object(state.time, 'monotonic', side_effect=lambda: mark[0]))
            result = state.engine_state(self.root, probe=normal, lock=busy, clock=lambda: 1000.0,
                                        deadline=10.5)
        self.assertEqual((result.state, result.pid), ('not answering', 4242))
        pointer.assert_called_once()
        identity.assert_called_once()

    def test_offset_clock_does_not_extend_socket_deadline(self):
        wait_failures = []
        self.addCleanup(self.assertEqual, wait_failures, [])
        build = 'b' * 64
        schema = api_schema.export_schema(api_platform.build_platform().registry, '3.0')
        for held in (True, False):
            with self.subTest(held=held), contextlib.ExitStack() as stack:
                tmp = stack.enter_context(tempfile.TemporaryDirectory(dir='/tmp'))
                socket_path = str(Path(tmp) / 'api.sock')
                ready = replace(self.ready, socket=socket_path)
                locator = lifecycle_paths.HeldLocatorRead(
                    lifecycle_paths.HeldLocatorPaths('a' * 64, '1' * 32, socket_path, 'held', 'current'),
                    build, schema.digest, 8181, ('catalogue_unopenable',))
                stack.enter_context(patch.object(lifecycle_paths, 'read_held_locator',
                                                 return_value=locator if held else None))
                stack.enter_context(patch.object(version, 'fingerprint', return_value=build))
                stack.enter_context(patch.object(store_layout, 'read_store_id', return_value=ready.store_id))
                stack.enter_context(patch.object(lifecycle_paths, 'ready_file_path', return_value=self.ready_path))
                stack.enter_context(patch.object(api_client, 'read_ready_file', return_value=ready))
                listener = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
                listener.bind(socket_path)
                listener.listen()
                listener.settimeout(60)
                done = threading.Event()

                def serve():
                    peer, _ = listener.accept()
                    with peer:
                        # Bound the negative control without relying on the client timeout.
                        if not done.wait(180):
                            wait_failures.append('serve: done wait returned False')

                with ThreadPoolExecutor(max_workers=1) as pool:
                    server = pool.submit(serve)
                    try:
                        start = time.monotonic()
                        result = state.engine_state(self.root, probe=state.probe_ready_status, lock=self.fail,
                                                    clock=lambda: time.monotonic() + 10_000)
                        elapsed = time.monotonic() - start
                    finally:
                        done.set()
                    server.result()
                self.assertLess(elapsed, 1.5)
                self.assertEqual((result.state, result.pid), ('not answering', None if held else ready.pid))

    def assert_identity_fault_is_unavailable(self, root, reason):
        with (patch.object(store_backup, 'unfinished_restore', return_value=None) as guard,
              patch.object(store_layout, 'open_stops') as read):
            result = self.without_ready(root)
        guard.assert_called_once_with(root)
        read.assert_not_called()
        self.assertEqual((result.state, result.down_reason), ('down', 'identity_unavailable'))
        self.assertEqual(result.restore_observation, state.RestoreClear())
        self.assertIn(reason, result.lines[0])

    def test_wal_catalogue_without_identity_is_unavailable(self):
        root, conn = self.open_store()
        with contextlib.closing(conn):
            self.assertTrue(Path(f'{store_layout.catalogue_path(root)}-wal').is_file())
            conn.execute('DELETE FROM catalogue_identity WHERE id=1').close()
            conn.commit()
            with self.assertRaises(store_layout.LayoutFault) as fault:
                store_layout.read_store_id(root)
            self.assertEqual(fault.exception.cause, 'no-identity')
            self.assert_identity_fault_is_unavailable(root, 'has no identity record')

    def test_damaged_catalogue_store_id_status_is_identity_unavailable_or_busy(self):
        root, conn = self.open_store()
        with contextlib.closing(conn):
            conn.execute("UPDATE catalogue_identity SET store_id='invalid-store-id' WHERE id=1").close()
            conn.commit()
        self.assertEqual(store_layout.read_store_id(root), 'invalid-store-id')
        damaged = (f'The engine store at {quote(root)} has an identity record that is not a store id, '
                   'so the store is damaged.')
        busy = (f'The engine is starting (process {os.getpid()}) and has not answered yet. '
                'Run adt engine status again in a minute.')

        for held, expected, code, line in (
            (False, ('down', 'identity_unavailable'), 1, damaged),
            (True, ('busy', None), 75, busy),
        ):
            lock = store_cli.held_store(root, 'engine') if held else contextlib.nullcontext()
            with self.subTest(held=held), lock:
                result = state.engine_state(root, probe=self.fail, lock=store_cli.held_store,
                                            clock=time.monotonic)
                self.assertEqual((result.state, result.down_reason), expected)
                if held:
                    self.assertEqual(result.holder.pid, os.getpid())
                with (contextlib.redirect_stdout(io.StringIO()) as out,
                      contextlib.redirect_stderr(io.StringIO()) as err):
                    status = adt_cli.main(['engine', 'status', '--store-root', root])
                self.assertEqual((status, out.getvalue(), err.getvalue()), (code, line + '\n', ''))

    def test_other_engine_error_from_identity_read_is_unavailable(self):
        root, conn = self.open_store()
        conn.close()
        error = errors.error_for('E-NO-ROOT', directory=root)
        with patch.object(store_layout, 'read_store_id', side_effect=error) as read:
            self.assert_identity_fault_is_unavailable(root, f'({error.code})')
        read.assert_called_once_with(root)

    def test_stale_safe_acquired_lock_checks_restore_without_identity_or_stops(self):
        root, conn = self.open_store()
        conn.close()
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(state, '_probe_held_diagnostic',
                                            return_value=state.HeldProbeOutcome('stale_safe')))
            identity = stack.enter_context(patch.object(store_layout, 'read_store_id'))
            stops = stack.enter_context(patch.object(state, '_read_offline_status'))
            guard = stack.enter_context(patch.object(store_backup, 'unfinished_restore', wraps=store_backup.unfinished_restore))
            result = state.engine_state(root, probe=self.fail, lock=store_cli.held_store, clock=time.monotonic)
        self.assertEqual((result.state, result.down_reason), ('down', 'identity_unavailable'))
        self.assertEqual(result.restore_observation, state.RestoreClear())
        self.assertIsNone(result.normal_ready_path)
        guard.assert_called_once_with(root)
        identity.assert_not_called()
        stops.assert_not_called()

    def test_held_socket_invalidity_never_borrows_descriptor_pid(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(dir='/tmp'))
        socket_path = str(Path(tmp) / 'h.sock')
        build = 'b' * 64
        scenarios = ('unsafe', 'wrong_build', 'connected_other', 'expired', 'verified')
        for scenario in scenarios:
            with self.subTest(scenario=scenario), contextlib.ExitStack() as stack:
                platform = api_platform.build_platform()
                schema = api_schema.export_schema(platform.registry, '3.0')
                locator = lifecycle_paths.HeldLocatorRead(
                    lifecycle_paths.HeldLocatorPaths('a' * 64, '1' * 32, socket_path, 'held', 'current'),
                    build, schema.digest, 8181, ('catalogue_unopenable',))
                identity = stack.enter_context(patch.object(store_layout, 'read_store_id'))
                stack.enter_context(patch.object(version, 'fingerprint',
                                                return_value='f' * 64 if scenario == 'wrong_build' else build))
                if scenario == 'unsafe':
                    stack.enter_context(patch.object(lifecycle_paths, 'read_held_locator',
                                                     side_effect=lifecycle_paths.HeldMetadataUnavailable('unsafe')))
                else:
                    stack.enter_context(patch.object(lifecycle_paths, 'read_held_locator', return_value=locator))
                deadline = time.monotonic() - 1.0 if scenario == 'expired' else None
                if scenario in ('connected_other', 'verified'):
                    listener = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
                    listener.bind(socket_path)
                    listener.listen()
                    listener.settimeout(60)
                    stack.callback(Path(socket_path).unlink)

                    def serve():
                        peer, _ = listener.accept()
                        with peer:
                            peer.settimeout(60)
                            decoder = api_wire.ApiFrameDecoder()
                            frames = []
                            while not frames:
                                chunk = peer.recv(4096)
                                self.assertTrue(chunk, 'held probe closed before sending discovery')
                                frames = decoder.feed(chunk)
                            request = api_wire.strict_json_loads(frames[0])
                            self.assertEqual(request['op'], 'protocol.connect')
                            error = {
                                'code': 'E_API_UNAVAILABLE', 'class': 'unavailable',
                                'cause': {'kind': 'held_identity_unavailable',
                                          'runtime_instance_id': locator.paths.runtime_instance_id,
                                          'build_id': build, 'schema_digest': schema.digest},
                                'remedy': 'inspect_held_store',
                            }
                            response = ({'request_id': request['request_id'], 'error': error}
                                        if scenario == 'verified' else
                                        {'request_id': request['request_id'], 'result': {}})
                            data = jcs.jcs_encode(response)
                            peer.sendall(len(data).to_bytes(4, 'big') + data)

                    pool = stack.enter_context(ThreadPoolExecutor(max_workers=1))
                    server = pool.submit(serve)
                result = state.engine_state(self.root, probe=self.fail, lock=self.fail,
                                            clock=time.monotonic, deadline=deadline)
                if scenario in ('connected_other', 'verified'):
                    server.result()
                if scenario == 'verified':
                    self.assertIsInstance(result, state.DiagnosticEngineState)
                    self.assertEqual((result.pid, result.diagnostic.verified_build_id), (8181, build))
                    self.assertIsNone(result.workers)
                else:
                    self.assertEqual((result.state, result.pid, result.normal_ready_path),
                                     ('not answering', None, None))
                    self.assertEqual(result.restore_observation, state.RestoreNotChecked())
                    self.assertIsNone(state.state_json(result)['pid'])
                identity.assert_not_called()

    def test_stuck_private_writer_exits_before_unlock(self):
        root, conn = self.open_store()
        conn.close()
        program = """
import sys
import time
from unittest.mock import patch
from relay_engine import api_writer, lifecycle_paths, lifecycle_state as state, store_cli
root, ready = sys.argv[1:]

class Stuck:
    def __init__(self, root, *, runtime_instance_id): pass
    def start(self): pass
    def read_declared(self, declared, callback): return []
    def settle_private_io(self, deadline):
        assert 0 < deadline - time.monotonic() <= 2
        return False

with patch.object(api_writer, 'StoreWriter', Stuck):
    with patch.object(state, '_probe_held_diagnostic', return_value=state.HeldProbeOutcome('absent')):
        with patch.object(lifecycle_paths, 'ready_file_path', return_value=ready):
            state.engine_state(root, probe=None, lock=store_cli.held_store, clock=time.monotonic)
sys.exit(99)
"""
        result = subprocess.run((sys.executable, '-c', program, root, self.ready_path),
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 75, result.stderr)
        # Process death releases the OS lock, but the status context did not clear the record.
        self.assertIn('"holder":"adt engine status"', (Path(root) / 'api-service.lock').read_text())
        with store_cli.held_store(root, 'adt store inspect'):
            pass


class InstallIdentityTests(unittest.TestCase):
    tools = Path(__file__).resolve().parents[2]
    monitor = 'tools/adapters/relay-monitor.py'

    def setUp(self):
        from adapters import launcher_install
        from relay_engine import account_layout

        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.launcher = account_layout.launcher(self.home)
        self.launcher.parent.mkdir(parents=True)
        self.expected = launcher_install._script(
            (self.tools / 'adt').resolve(), sys.executable).encode('utf-8', 'surrogateescape')
        self.launcher.write_bytes(self.expected)
        self.launcher.chmod(0o700)
        self.root = self.home / 'tree'
        self.root.mkdir()

    def test_launcher_ok(self):
        self.assertEqual(state.launcher_state(self.home, self.expected), 'ok')

    def test_launcher_mode_0600(self):
        self.launcher.chmod(0o600)
        self.assertEqual(state.launcher_state(self.home, self.expected), 'not-executable')

    def test_launcher_missing(self):
        self.launcher.unlink()
        self.assertEqual(state.launcher_state(self.home, self.expected), 'missing')

    def test_launcher_symlink(self):
        target = self.launcher.rename(self.home / 'other')
        self.launcher.symlink_to(target)
        self.assertEqual(state.launcher_state(self.home, self.expected), 'not-regular')

    def test_launcher_other_target(self):
        from adapters import launcher_install

        script = launcher_install._script(self.root / 'tools/adt', sys.executable)
        self.launcher.write_bytes(script.encode('utf-8', 'surrogateescape'))
        self.assertEqual(state.launcher_state(self.home, self.expected), 'differs')

    def test_launcher_unreadable(self):
        with patch.object(os, 'open', side_effect=PermissionError):
            self.assertEqual(state.launcher_state(self.home, self.expected), 'unreadable')

    def _plugin(self, path, manifest='.codex-plugin'):
        (path / manifest).mkdir(parents=True)
        (path / manifest / 'plugin.json').write_bytes(b'{"name":"sample"}')
        (path / 'hooks').mkdir()
        (path / 'hooks/hook').write_bytes(b'hook')
        (path / self.monitor).parent.mkdir(parents=True)
        (path / self.monitor).write_bytes(b'monitor')

    def _identity(self):
        build = version.fingerprint(self.tools)
        with patch.object(version, 'fingerprint', return_value=build):
            return state.install_identity(self.root / 'tools', sys.executable)

    def _copies(self, layout, copies):
        identity = self._identity()
        self.assertEqual(identity.layout, layout)
        self.assertIsNone(identity.reason)
        self.assertEqual(identity.monitor_sha256, hashlib.sha256(b'monitor').hexdigest())
        self.assertEqual(dict(identity.monitor_paths),
                         {str(path): identity.monitor_sha256 for path in copies})
        self.assertEqual(identity.build_id, version.fingerprint(self.tools))
        schema = api_schema.export_schema(api_platform.build_platform().registry, '3.0').digest
        self.assertEqual(identity.schema_digest, schema)
        copies[-1].unlink()
        missing = self._identity()
        self.assertIsNone(missing.monitor_sha256)
        self.assertIsNone(dict(missing.monitor_paths)[str(copies[-1])])
        self.assertEqual(missing.reason, 'install-unreadable')

    def test_layout_kit_copies(self):
        plugin = self.root / 'plugins/one'
        self._plugin(plugin, '.claude-plugin')
        (self.root / 'plugins/no-manifest').mkdir()
        source = self.root / self.monitor
        source.parent.mkdir(parents=True)
        source.write_bytes(b'monitor')
        self._copies('kit', [source, plugin / self.monitor])

    def test_layout_plugin_copies(self):
        self._plugin(self.root)
        self._copies('plugin', [self.root / self.monitor])

    def test_layout_unknown(self):
        (self.root / 'tools').mkdir()
        identity = self._identity()
        self.assertIsNone(identity.layout)
        self.assertIsNone(identity.monitor_sha256)
        self.assertEqual(identity.reason, 'layout-unknown')

    def test_monitor_copies_differ(self):
        plugin = self.root / 'plugins/one'
        self._plugin(plugin)
        source = self.root / self.monitor
        source.parent.mkdir(parents=True)
        source.write_bytes(b'other')
        identity = self._identity()
        self.assertEqual(identity.reason, 'monitor-copies-differ')
        self.assertIsNone(identity.monitor_sha256)
        self.assertEqual(dict(identity.monitor_paths), {
            str(source): hashlib.sha256(b'other').hexdigest(),
            str(plugin / self.monitor): hashlib.sha256(b'monitor').hexdigest(),
        })

    def test_plugin_digest_ignores_caches(self):
        self._plugin(self.root)
        before = state.plugin_tree_sha256(self.root)
        self.assertIsNotNone(before)
        cache = self.root / 'tools/adapters/__pycache__'
        cache.mkdir()
        (cache / 'other').write_bytes(b'cache')
        (self.root / 'hooks/stale.pyc').write_bytes(b'bytecode')
        self.assertEqual(state.plugin_tree_sha256(self.root), before)
        self.assertEqual(dict(self._identity().plugins), {'sample': before})

    def test_plugin_digest_changed_hook(self):
        self._plugin(self.root)
        before = state.plugin_tree_sha256(self.root)
        (self.root / 'hooks/hook').write_bytes(b'changed')
        after = state.plugin_tree_sha256(self.root)
        self.assertIsNotNone(after)
        self.assertNotEqual(after, before)

    def test_plugin_digest_encoding(self):
        self._plugin(self.root)
        lines = (hashlib.sha256(b'hook').hexdigest() + ' hooks/hook\n' +
                 hashlib.sha256(b'monitor').hexdigest() + ' tools/adapters/relay-monitor.py\n')
        self.assertEqual(state.plugin_tree_sha256(self.root),
                         hashlib.sha256(lines.encode('utf-8')).hexdigest())

    def test_plugin_digest_unprovable(self):
        self._plugin(self.root)
        for name in ('link', 'fifo', 'line\nfeed', os.fsdecode(b'bad\xff')):
            with self.subTest(name=name):
                path = self.root / 'hooks' / name
                with contextlib.ExitStack() as stack:
                    if name == 'link':
                        path.symlink_to('hook')
                    elif name == 'fifo':
                        os.mkfifo(path)
                    elif name == os.fsdecode(b'bad\xff') and sys.platform == 'darwin':
                        original = Path.iterdir
                        stack.enter_context(patch.object(
                            Path, 'iterdir', lambda parent: iter([path]) if parent == path.parent
                            else original(parent)))
                    else:
                        path.touch()
                    if not (sys.platform == 'darwin' and name == os.fsdecode(b'bad\xff')):
                        stack.callback(path.unlink)
                    self.assertIsNone(state.plugin_tree_sha256(self.root))
                    identity = self._identity()
                    self.assertEqual(dict(identity.plugins), {'sample': None})
                    self.assertEqual(identity.reason, 'install-unreadable')

    def test_fingerprint_failure(self):
        with patch.object(version, 'fingerprint', side_effect=version.FingerprintError('bad')):
            identity = state.install_identity(self.tools, sys.executable)
        self.assertIsNone(identity.build_id)
        self.assertEqual(identity.reason, 'install-unreadable')

    def test_schema_export_failure(self):
        api_client._registry_and_digest.cache_clear()
        self.addCleanup(api_client._registry_and_digest.cache_clear)
        with patch.object(api_schema, 'export_schema', side_effect=api_schema.SchemaExportError('bad')):
            identity = state.install_identity(self.tools, sys.executable)
        self.assertIsNone(identity.schema_digest)
        self.assertEqual(identity.build_id, version.fingerprint(self.tools))
        self.assertEqual(identity.reason, 'install-unreadable')


class _VerifyFixture(unittest.TestCase):
    def setUp(self):
        from relay_engine.tests import test_api_service as fixture

        self.fixture = fixture
        fixture.runtime_home(self)
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.scratch / 'store'
        self.locator = self.root / lifecycle_paths._LIVE_LOCATOR
        self.tick = itertools.count(1)
        self.keys = {}
        self.admission = fixture.admitted_store_fixture(
            self.root, fixture.P, project_name='alpha',
            seed=lambda root: fixture.seed_service_store(root, self.keys, self.tick)).receipt

    def _service(self):
        from relay_engine import api_service

        service = api_service.ApiService(str(self.root), clock=lambda: next(self.tick),
                                         bridge_port=0, notifier_mode='off', admission=self.admission)
        self.addCleanup(service.stop)
        return service

    def _serve(self, service):
        self.fixture.wait_for_served(service, self.fixture.P)
        thread = threading.Thread(target=service.serve_forever)
        thread.start()
        self.addCleanup(thread.join, 60)
        self.addCleanup(service.stop)

    @contextlib.contextmanager
    def _replace_catalogue(self):
        from relay_engine import api_writer

        catalogue = Path(store_layout.catalogue_path(self.root))
        before = catalogue.stat()
        replacement = self.scratch / 'replacement.sqlite'
        replacement.write_bytes(catalogue.read_bytes())
        read = api_writer.StoreWriter.read_declared

        def changed(writer, declared, callback):
            os.replace(replacement, catalogue)
            self.assertNotEqual(before.st_ino, catalogue.stat().st_ino)
            return read(writer, declared, callback)

        with patch.object(api_writer.StoreWriter, 'read_declared', changed):
            yield
        self.assertFalse(replacement.exists())


class StoppedTests(_VerifyFixture):
    def _observe(self, reason=None, *, live=False, root=None):
        observer = threading.get_ident()
        calls = []

        def guard(original):
            def checked(*args, **kwargs):
                if not live or threading.get_ident() == observer:
                    calls.append(original.__name__)
                    self.fail(f'offline check called {original.__name__}')
                return original(*args, **kwargs)
            return checked

        with contextlib.ExitStack() as stack:
            for module, name in ((version, 'fingerprint'), (api_schema, 'export_schema'),
                                 (state, 'probe_held_diagnostic'), (socket, 'socket')):
                stack.enter_context(patch.object(module, name, guard(getattr(module, name))))
            result = state.observe_stopped(str(root or self.root))
        self.assertEqual(calls, [])
        self.assertEqual(result.reason, reason)
        self.assertEqual(result.store_root, str(root or self.root))
        if reason is None:
            self.assertEqual((result.result, result.exit, result.locator), ('stopped', 0, 'missing'))
            self.assertRegex(result.checked_at, r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$')
        else:
            self.assertEqual((result.result, result.exit, result.checked_at), ('not-proven', 4, None))
        return result

    def _start(self):
        service = self._service()
        service.start()
        self._serve(service)
        self.assertTrue(self.locator.is_file())
        return service

    def test_stopped_clean(self):
        self.assertFalse(self.locator.exists())
        self.assertIsNone(lifecycle_paths.read_held_locator(str(self.root)))
        self._observe()

    def test_stopped_store_row(self):
        with contextlib.closing(store_layout.open_catalogue(self.root)) as db:
            store_layout.record_stop(db, 'store', None, 'test operator')
            db.commit()
        self._observe()

    def _held_files(self, invalid=False):
        home = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='h-', dir='/tmp'))).resolve()
        self.enterContext(patch.dict(os.environ, HOME=str(home)))
        instance = '1' * 32
        paths = lifecycle_paths.held_locator_paths(str(self.root), instance)
        pointer = Path(paths.pointer_path)
        held = Path(paths.descriptor_path)
        for folder in reversed(held.parents):
            if not folder.exists():
                folder.mkdir(mode=0o700)
        common = dict(root_key=paths.root_key, runtime_instance_id=instance)
        record = dict(common, format='adt-held-diagnostic-v1', socket=paths.socket_path,
                      build_id=version.fingerprint(Path(__file__).resolve().parents[2]),
                      schema_digest=api_client._registry_and_digest()[1], pid='99999999',
                      held_causes=['catalogue_unopenable'])
        if invalid:
            del record['pid']
        pointer.write_bytes(jcs.jcs_encode(dict(common, format='adt-held-locator-v1')))
        held.write_bytes(jcs.jcs_encode(record))
        pointer.chmod(0o600)
        held.chmod(0o600)
        self.assertFalse(Path(paths.socket_path).exists())

    def test_stopped_held_present(self):
        self._held_files()
        self.assertIsNotNone(lifecycle_paths.read_held_locator(str(self.root)))
        self._observe('held-present')

    def test_stopped_held_invalid(self):
        self._held_files(invalid=True)
        with self.assertRaises(lifecycle_paths.HeldMetadataUnavailable):
            lifecycle_paths.read_held_locator(str(self.root))
        self._observe('held-invalid')

    def test_stopped_locator_present(self):
        self._start()
        self.assertEqual(self._observe('locator-present', live=True).locator, 'ok')

    def test_stopped_locator_invalid(self):
        self.locator.write_bytes(b'{')
        self.locator.chmod(0o600)
        self.assertEqual(self._observe('locator-invalid').locator, 'invalid')

    def test_stopped_lock_held(self):
        with store_cli.held_store(str(self.root), 'engine'):
            self.assertFalse(self.locator.exists())
            self._observe('store-busy')

    def test_stopped_identity_unavailable(self):
        with self._replace_catalogue():
            self._observe('identity-unavailable')

    def test_stopped_restore_unfinished(self):
        unfinished = store_backup.UnfinishedRestore('job', 'backup')
        with patch.object(store_backup, 'unfinished_restore', return_value=unfinished):
            self._observe('restore-unfinished')

    def test_stopped_no_store(self):
        missing = self.scratch / 'absent'
        self._observe('no-store', root=missing)
        self.assertFalse(missing.exists())

    def _shutdown(self, *, before_removal):
        service = self._start()
        self.assertIsNone(service._foreground)
        reached, release = threading.Event(), threading.Event()
        unlink = os.unlink
        withdraw = service._withdraw_runtime

        def pause():
            reached.set()
            if not release.wait(60):
                raise AssertionError('retirement was not released')

        def delayed_unlink(name, **options):
            if name == lifecycle_paths._LIVE_LOCATOR:
                pause()
            return unlink(name, **options)

        def delayed_withdraw():
            pause()
            return withdraw()

        hold = (patch.object(os, 'unlink', delayed_unlink) if before_removal else
                patch.object(service, '_withdraw_runtime', delayed_withdraw))
        with hold, ThreadPoolExecutor(max_workers=1) as pool:
            stopped = pool.submit(service.stop)
            try:
                self.assertTrue(reached.wait(60))
                self.assertTrue(service.is_stopping())
                self.assertEqual(self.locator.exists(), before_removal)
                with self.assertRaises(store_cli.StoreBusy):
                    with store_cli.held_store(str(self.root), 'adt store inspect'):
                        self.fail('start lock already released')
                self._observe('locator-present' if before_removal else 'store-busy', live=True)
            finally:
                release.set()
                stopped.result(timeout=60)

    def test_stopped_delayed_shutdown_locator(self):
        self._shutdown(before_removal=True)

    def test_stopped_delayed_shutdown_lock(self):
        self._shutdown(before_removal=False)

    def test_stopped_restart_between(self):
        self._observe()
        self._start()
        self._observe('locator-present', live=True)

    def test_stopped_two_roots(self):
        other = self.scratch / 'other'
        self.fixture.admitted_store_fixture(other, self.fixture.P, project_name='other')
        self._start()
        read = store_layout.read_store_id
        observed = []

        def selected(root):
            observed.append(Path(root))
            return read(root)

        with patch.object(store_layout, 'read_store_id', selected):
            self._observe(root=other, live=True)
        self.assertEqual(set(observed), {other})


class VerifyLiveTests(_VerifyFixture):
    tools = Path(__file__).resolve().parents[2]
    supported = {'min': '3.0', 'max': '3.0'}

    def setUp(self):
        super().setUp()
        self.install = state.install_identity(self.tools, sys.executable)
        self.assertIsNone(self.install.reason)
        self.build = version.fingerprint(self.tools)
        _, self.schema = api_client._registry_and_digest()
        self.assertEqual((self.install.build_id, self.install.schema_digest), (self.build, self.schema))
        self.other_build = hashlib.sha256(self.build.encode()).hexdigest()
        self.other_schema = hashlib.sha256(self.schema.encode()).hexdigest()
        self.requests = []
        self.replies = []
        self.rewrite = None

    def _start(self, *, build=False, schema=False, held=False):
        from relay_engine import api_service, api_writer

        service = self._service()
        export = api_schema.export_schema

        def changed(*args, **kwargs):
            return replace(export(*args, **kwargs), digest=self.other_schema)

        def refused(_port):
            raise RuntimeError('fixture ingest refused')

        with contextlib.ExitStack() as stack:
            if held:
                stack.enter_context(patch.object(api_service.ingest, 'startup_callback', return_value=refused))
                join = stack.enter_context(patch.object(api_writer.StoreWriter, 'join_project'))
            if build:
                stack.enter_context(patch.object(version, 'fingerprint', return_value=self.other_build))
            if schema:
                stack.enter_context(patch.object(api_schema, 'export_schema', changed))
            ready = service.start()
        self.ready = Path(ready)
        if held:
            join.assert_not_called()
            self.assertFalse(service.runtime.ready)
            thread = threading.Thread(target=service.serve_forever)
            thread.start()
            self.addCleanup(thread.join, 60)
            self.addCleanup(service.stop)
            self.assertEqual(state.probe_held_diagnostic(str(self.root)).kind, 'absent')
            with state._read_publication(str(self.root), self.install.registry) as publication:
                self.assertEqual(publication.ready.pid, os.getpid())
        else:
            self._serve(service)
            self.assertTrue(service.runtime.ready)
        return service

    def _verify(self, *, after=None, install=None):
        dispatch = api_protocol.dispatch_discovery

        def record(current, request, *args, **kwargs):
            response = dispatch(current, request, *args, **kwargs)
            if getattr(request, 'op', None) == 'protocol.connect':
                self.requests.append(request.args)
                if self.rewrite:
                    self.rewrite(response.response)
                self.replies.append(response.response)
            return response

        with contextlib.ExitStack() as guards:
            def protect():
                for module, name in ((api_client, 'read_ready_file'),
                                     (lifecycle_paths, '_read_live_locator'),
                                     (api_client.ApiClient, 'open'), (api_client.ApiClient, '_discover')):
                    guards.enter_context(patch.object(module, name, side_effect=AssertionError(name)))
                guards.enter_context(patch.object(api_protocol, 'dispatch_discovery', record))

            def between(step):
                guards.close()
                after(step)
                protect()

            protect()
            return state.verify_live(str(self.root), install or self.install,
                                     deadline=time.monotonic() + 60,
                                     after_connection=between if after else None)

    def _result(self, result, outcome, reason=None, differs=()):
        code = {'match': 0, 'mismatch': 1, 'not-running': 3, 'not-proven': 4}[outcome]
        self.assertEqual((result.result, result.exit, result.reason), (outcome, code, reason))
        self.assertEqual(result.differs, differs)
        if outcome == 'match':
            self.assertRegex(result.checked_at, r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$')
        else:
            self.assertIsNone(result.checked_at)
        if differs:
            self.assertIsNone(result.engine.store_id)
            self.assertIsNone(result.engine.runtime_instance_id)

    def _build_difference(self, result):
        self._result(result, 'mismatch', differs=('build_id',))
        self.assertEqual(result.engine.build_id, self.other_build)
        self.assertEqual(self.replies[0]['error']['cause']['kind'], 'pin_mismatch')

    def test_match(self):
        service = self._start()
        result = self._verify()
        self._result(result, 'match')
        self.assertEqual((result.locator, result.publication), ('ok', 'ok'))
        self.assertEqual(result.engine.store_id, service.runtime.store_id)
        self.assertEqual(result.engine.runtime_instance_id, service.runtime.runtime_instance_id)
        self.assertEqual(result.engine.pid, os.getpid())
        self.assertEqual((result.engine.build_id, result.engine.schema_digest), (self.build, self.schema))
        self.assertIn('result', self.replies[0])

    def test_connect_arguments(self):
        self._start(build=True)
        result = self._verify()
        self.assertEqual(self.requests, [
            dict(supported=self.supported, required_build_id=self.build, required_schema_digest=self.schema),
            dict(supported=self.supported, required_schema_digest=self.schema)])
        self._build_difference(result)

    def test_build_differs(self):
        self._start(build=True)
        self._build_difference(self._verify())

    def test_equal_schema_other_build(self):
        self._start(build=True)
        result = self._verify()
        self._build_difference(result)
        self.assertEqual(result.engine.schema_digest, self.schema)
        self.assertIn('result', self.replies[1])

    def test_schema_differs_build_equal(self):
        self._start(schema=True)
        result = self._verify()
        self._result(result, 'mismatch', differs=('schema_digest',))
        self.assertEqual((result.engine.build_id, result.engine.schema_digest), (self.build, self.other_schema))
        self.assertEqual(self.replies[0]['error']['cause']['kind'], 'pin_mismatch')
        self.assertEqual(len(self.requests), 1)

    def test_both_pins_differ(self):
        self._start(build=True, schema=True)
        result = self._verify()
        self._result(result, 'mismatch', differs=('build_id', 'schema_digest'))
        self.assertEqual([reply['error']['cause']['field'] for reply in self.replies],
                         ['build_id', 'schema_digest'])
        self.assertEqual(result.engine.build_id, self.other_build)
        self.assertEqual(result.engine.schema_digest, self.other_schema)
        self.assertEqual(self.replies[1]['error']['cause']['actual'], self.other_schema)

    def test_build_differs_not_ready(self):
        self._start(build=True, held=True)
        result = self._verify()
        self._build_difference(result)
        self.assertEqual(self.replies[1]['error']['cause']['kind'], 'runtime_not_ready')
        self.assertEqual(result.engine.schema_digest, self.schema)

    def test_equal_pins_not_ready(self):
        self._start(held=True)
        result = self._verify()
        self._result(result, 'not-proven', 'not-ready')
        self.assertEqual(self.replies[0]['error']['cause']['kind'], 'runtime_not_ready')

    def _publish(self, **values):
        for path in (self.ready, self.locator):
            old = path.stat()
            data = json.loads(path.read_bytes())
            for key, value in values.items():
                field = {'build': 'build_id', 'schema': 'schema_digest'}[key] if path == self.ready else key
                data[field] = value
            path.write_bytes(jcs.jcs_encode(data))
            self.assertEqual(path.stat().st_ino, old.st_ino)

    def test_ready_differs_from_engine(self):
        self._start(build=True)
        self._publish(build=self.build)
        result = self._verify()
        self._build_difference(result)
        self.assertEqual(result.publication, 'stale')

    def test_stale_schema_publication(self):
        self._start(build=True)
        self._publish(schema=self.other_schema)
        result = self._verify()
        self._build_difference(result)
        self.assertEqual(result.publication, 'stale')

    def test_stale_publication_no_difference(self):
        self._start()
        self._publish(build=self.other_build)
        result = self._verify()
        self._result(result, 'not-proven', 'publication-stale')
        self.assertEqual(result.publication, 'stale')

    def test_changed_after_complete_reply(self):
        self._start()
        result = self._verify(after=lambda step: self._publish(schema=self.other_schema))
        self._result(result, 'not-proven', 'owner-changed')
        self.assertEqual(result.publication, 'changed')

    def test_second_connection_lost(self):
        service = self._start(build=True)

        def close(step):
            self.assertEqual(step, 5)
            service._stopping.set()
            service._listener.close()

        result = self._verify(after=close)
        self._build_difference(result)
        self.assertIsNone(result.engine.schema_digest)
        self.assertEqual(len(self.requests), 1)

    def test_second_connection_inconsistent(self):
        self._start(build=True)

        def alter(step):
            if step == 5:
                self.rewrite = lambda reply: reply['result'].update(build_id=self.build)

        result = self._verify(after=alter)
        self._build_difference(result)
        self.assertEqual(self.replies[1]['result']['build_id'], self.build)
        self.assertIsNone(result.engine.schema_digest)

    def test_non_owner_peer(self):
        self._start()
        with patch.object(lifecycle_paths, '_peer_pid', return_value=os.getpid() + 1) as peer:
            result = self._verify()
        peer.assert_called_once()
        self.assertEqual(self.requests, [])
        self.assertEqual((result.result, result.exit), ('not-proven', 4))

    def test_second_peer_birth_differs(self):
        self._start(build=True)
        native = lifecycle_paths._native_identity
        seen = []

        def identity(pid):
            birth, boot = native(pid)
            seen.append(pid)
            return (birth + '0', boot) if len(seen) == 2 else (birth, boot)

        with patch.object(lifecycle_paths, '_native_identity', identity):
            result = self._verify()
        self._build_difference(result)
        self.assertEqual(seen, [os.getpid(), os.getpid()])
        self.assertEqual(len(self.requests), 1)
        self.assertIsNone(result.engine.schema_digest)

    def test_instance_changed_between_connections(self):
        service = self._start(build=True)
        instance = service.runtime.runtime_instance_id

        def restart(step):
            if step == 5:
                service.stop()
                self.admission = service._retired_admission
                new = self._start(build=True)
                self.assertNotEqual(instance, new.runtime.runtime_instance_id)

        result = self._verify(after=restart)
        self._build_difference(result)
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(result.publication, 'changed')
        self.assertIsNone(result.engine.schema_digest)

    def test_inconsistent_success(self):
        self._start()
        for field in ('store_id', 'runtime_instance_id'):
            with self.subTest(field=field):
                self.rewrite = lambda reply: reply['result'].update({field: 'a' * 32})
                result = self._verify()
                self._result(result, 'not-proven', 'reply-inconsistent')
                self.assertIn('result', self.replies[-1])

    def test_inconsistent_pin_reply(self):
        self._start(build=True)
        for changes in ({'field': 'schema_digest'}, {'required': self.other_schema}, {'actual': self.build}):
            with self.subTest(changes=changes):
                self.rewrite = lambda reply: reply['error']['cause'].update(changes)
                result = self._verify()
                self._result(result, 'not-proven', 'reply-inconsistent')
                self.assertEqual(self.replies[-1]['error']['cause']['kind'], 'pin_mismatch')

    def test_held_unproven(self):
        diagnostic = state.HeldDiagnosticObservation('a' * 32, self.build, self.schema,
                                                     ('catalogue_unopenable',))
        for evidence in (state.HeldProbeOutcome('verified', diagnostic), state.HeldProbeOutcome('stale_safe')):
            with self.subTest(evidence=evidence), patch.object(state, 'probe_held_diagnostic', return_value=evidence):
                self._result(self._verify(), 'not-proven', 'held-unproven')

    def test_locator_missing_running_lock(self):
        with store_cli.held_store(str(self.root), 'engine'):
            result = self._verify()
        self._result(result, 'not-proven', 'store-busy')
        self.assertEqual(result.locator, 'missing')

    def test_locator_invalid_running_lock(self):
        service = self._start()
        original = self.locator.read_bytes()
        data = json.loads(original)
        try:
            for key in data:
                with self.subTest(key=key):
                    other = dict(data)
                    other[key] = None
                    self.locator.write_bytes(jcs.jcs_encode(other))
                    result = self._verify()
                    self._result(result, 'not-proven', 'store-busy')
                    self.assertEqual(result.locator, 'invalid')
        finally:
            self.locator.write_bytes(original)
        self.assertFalse(service.is_stopping())

    def test_absence_ordinary(self):
        with contextlib.closing(store_layout.open_catalogue(self.root)) as db:
            store_layout.record_stop(db, 'store', None, 'test operator')
            db.commit()
        self._result(self._verify(), 'not-running', 'stopped')

    def test_identity_unavailable_normal(self):
        with self._replace_catalogue():
            self._result(self._verify(), 'not-proven', 'identity-unavailable')

    def test_null_own_build(self):
        self._start()
        result = self._verify(install=replace(self.install, build_id=None))
        self._result(result, 'not-proven', 'install-unreadable')
        self.assertEqual(self.requests, [dict(supported=self.supported, required_schema_digest=self.schema)])

    def test_null_own_schema(self):
        first = self._start()
        install = replace(self.install, schema_digest=None)
        result = self._verify(install=install)
        self._result(result, 'not-proven', 'install-unreadable')
        first.stop()
        self.admission = first._retired_admission
        self._start(build=True)
        self.replies.clear()
        self._build_difference(self._verify(install=install))
        result = self._verify(install=install, after=lambda step: self._publish(build=self.build))
        self._build_difference(result)
        self.assertEqual(result.publication, 'changed')
        self.assertIsNone(result.engine.schema_digest)
        self.assertEqual(self.requests, [dict(supported=self.supported, required_build_id=self.build)] * 3)

    def _child_store(self, name):
        self.root = self.scratch / name
        self.locator = self.root / lifecycle_paths._LIVE_LOCATOR
        self.seal = self.scratch / (name + '-seal')
        self.admission = self.fixture.admitted_store_fixture(
            self.root, self.fixture.P, project_name='child', seal_root=self.seal,
            seed=lambda root: self.fixture.seed_service_store(root, self.keys, self.tick)).receipt

    @contextlib.contextmanager
    def _child(self, tools):
        admission = self.fixture.AdmissionFixture(*self.admission)
        with self.fixture.private_idle(admission) as (idle, env):
            process = subprocess.Popen(
                [sys.executable, '-B', str(tools / 'adt'), 'engine', 'serve', '--store-root',
                 str(self.root), '--seal-root', str(self.seal), '--bridge-port', '0'],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                pass_fds=(idle,), env=dict(env, PYTHONPATH=str(tools)))
        try:
            self.assertTrue(select.select([process.stdout], [], [], 60)[0])
            ready = process.stdout.readline().strip()
            if not ready:
                self.fail(process.communicate(timeout=60)[1])
            yield process.pid, Path(os.fsdecode(ready))
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.communicate(timeout=60)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate(timeout=60)
                raise

    def test_owner_replaced_between_connections(self):
        self._child_store('replacement')
        service = self._start(build=True)
        peers = []
        peer_pid = lifecycle_paths._peer_pid
        children = []

        def pid(peer):
            peers.append(peer_pid(peer))
            return peers[-1]

        with contextlib.ExitStack() as stack:
            def restart(step):
                if step == 5:
                    service.stop()
                    self.admission = service._retired_admission
                    child, ready = stack.enter_context(self._child(self.tools))
                    children.append(child)
                    self.assertEqual(ready, self.ready)

            with patch.object(lifecycle_paths, '_peer_pid', pid):
                result = self._verify(after=restart)
            self.assertEqual(len(children), 1)
            self.assertEqual(peers, [os.getpid(), children[0]])
        self._build_difference(result)
        self.assertEqual(result.engine.pid, os.getpid())
        self.assertEqual(result.publication, 'changed')
        self.assertIsNone(result.engine.schema_digest)

    def test_schema_export_failure_end_to_end(self):
        other = self.scratch / 'changed' / 'tools'
        shutil.copytree(self.tools, other, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        with (other / 'relay_engine/__init__.py').open('ab') as stream:
            stream.write(b'\n')
        changed = version.fingerprint(other)
        self.assertNotEqual(changed, self.build)
        self.addCleanup(api_client._registry_and_digest.cache_clear)
        for tree in (self.tools, other):
            with self.subTest(tree=tree):
                self._child_store('same' if tree == self.tools else 'different')
                with self._child(tree):
                    api_client._registry_and_digest.cache_clear()
                    with (patch.object(api_schema, 'export_schema', side_effect=api_schema.SchemaExportError('bad')),
                          patch.object(state, '_connect_once', wraps=state._connect_once) as connect):
                        install = state.install_identity(self.tools, sys.executable)
                        self.assertIsNone(install.schema_digest)
                        result = self._verify(install=install)
                    self.assertEqual(connect.call_count, 1)
                    self.assertEqual(connect.call_args.args[1],
                                     dict(supported=self.supported, required_build_id=self.build))
                    self.assertEqual(result.locator, 'ok')
                    self.assertIsNone(result.engine.schema_digest)
                    if tree == self.tools:
                        self._result(result, 'not-proven', 'install-unreadable')
                    else:
                        self._result(result, 'mismatch', differs=('build_id',))
                        self.assertEqual(result.engine.build_id, changed)

    def test_ready_reader_parity(self):
        path = self.scratch / 'ready.json'
        data = dict(format='adt-ready-v1', socket=str(self.scratch / 'api.sock'),
                    store_id=store_layout.read_store_id(self.root), pid=os.getpid(),
                    build_id=self.build, schema_digest=self.schema)
        path.write_bytes(jcs.jcs_encode(data))
        path.chmod(0o600)

        def read():
            return state._read_ready(str(path), self.install.registry)

        def refused():
            with self.assertRaises(api_client.LocalRefusal):
                api_client.read_ready_file(str(path))
            with self.assertRaises(api_client.LocalRefusal):
                read()

        self.assertEqual(read(), api_client.read_ready_file(str(path)))
        for target, mode in ((path, 0o622), (path.parent, 0o755)):
            old = target.stat().st_mode
            try:
                target.chmod(mode)
                refused()
            finally:
                target.chmod(old)
        with patch.object(os, 'getuid', return_value=os.getuid() + 1):
            refused()
        other = path.rename(self.scratch / 'regular')
        path.symlink_to(other)
        refused()
        path.unlink()
        for fault in ([], {}, dict(data, format='wrong'), dict(data, socket='relative'),
                      dict(data, socket=str(self.scratch.parent / 'api.sock')),
                      *(dict(data, **{key: []}) for key in data)):
            with self.subTest(fault=fault):
                path.write_bytes(jcs.jcs_encode(fault))
                path.chmod(0o600)
                refused()


class IdleScanTests(unittest.TestCase):
    def setUp(self):
        self.uid = os.getuid()
        self.own = f'  {os.getpid()} python test\n'.encode()

    def scan(self, rows):
        return state.scan_idle(self.uid, list_processes=lambda uid: rows)

    def real(self, *pids):
        def listing(uid):
            output = subprocess.run(['/bin/ps', '-ww', '-U', str(uid), '-o', 'pid=,args='],
                                    capture_output=True, check=True, timeout=60,
                                    env={**os.environ, 'LC_ALL': 'C'}).stdout
            wanted = {str(pid).encode() for pid in (os.getpid(), *pids)}
            return b'\n'.join(row for row in output.split(b'\n')
                              if row.strip() and row.split(None, 1)[0] in wanted)
        return state.scan_idle(self.uid, list_processes=listing)

    @contextlib.contextmanager
    def pair(self):
        # Hold the hook in the stub's launcher form and its child after exec.
        import shlex
        from adapters import hook_files, launcher_install

        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            stub = hook_files.stub_text('pre-push').decode()
            call = next(line for line in stub.splitlines() if ' hook pre-push "$@"' in line)
            command, *args = shlex.split(call)[:3]
            hook = home / command.removeprefix('$HOME/')
            hook.parent.mkdir(parents=True)
            target = home / 'tools' / 'adt'
            target.parent.mkdir()
            target.write_text("import os, sys\nprint(os.getpid(), flush=True)\nsys.stdin.read()\n")
            launcher = home / 'launch'
            launcher.write_text(launcher_install._script(target, sys.executable))
            hook.write_text(
                "import subprocess, sys\n"
                "with subprocess.Popen(['/bin/sh', sys.argv[3], 'act'], stdin=subprocess.PIPE) as act:\n"
                "    sys.stdin.read()\n"
                "    act.communicate(timeout=60)\n"
                "    sys.exit(act.returncode)\n")
            with subprocess.Popen([sys.executable, '-B', hook, *args, launcher],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE) as parent:
                try:
                    self.assertTrue(select.select([parent.stdout], [], [], 60)[0])
                    child = int(parent.stdout.readline())
                    yield parent.pid, child, str(hook), str(target)
                finally:
                    parent.communicate(timeout=60)
                    self.assertEqual(parent.returncode, 0)

    def test_idle_forms_match(self):
        with self.pair() as (hook, act, launcher, target):
            result = self.real(hook, act)
            self.assertEqual((result.result, result.exit), ('busy', 1))
            self.assertIsNotNone(result.checked_at)
            self.assertCountEqual([(p.pid, p.kind, p.target) for p in result.processes],
                                  [(hook, 'hook', launcher), (act, 'act', target)])

    def test_idle_after_exit(self):
        with self.pair() as (hook, act, _, _):
            pass
        result = self.real(hook, act)
        self.assertEqual((result.result, result.exit, result.processes), ('idle', 0, ()))
        self.assertIsNotNone(result.checked_at)

    def test_idle_other_subcommand(self):
        with subprocess.Popen([sys.executable, '-B', '-c', 'import sys; sys.stdin.read()',
                               '/kit/tools/adt', 'status'], stdin=subprocess.PIPE) as process:
            try:
                result = self.real(process.pid)
                self.assertEqual(result.result, 'idle')
                self.assertIsNone(process.poll())
            finally:
                process.communicate(timeout=60)

    def unproven(self, result):
        self.assertEqual((result.result, result.exit, result.checked_at, result.processes),
                         ('not-proven', 4, None, ()))

    def test_idle_listing_unavailable(self):
        def fail(uid):
            raise OSError('private detail')
        for operation in (None, lambda uid: None, fail):
            result = state.scan_idle(self.uid, list_processes=operation)
            self.unproven(result)
            self.assertNotIn('private detail', repr(result))

    def test_idle_listing_empty(self):
        self.unproven(self.scan(b''))

    def test_idle_own_pid_missing(self):
        self.unproven(self.scan(f'{os.getpid()+1} unrelated\n'.encode()))

    def test_idle_listing_malformed(self):
        for row in (b'no-pid private', b'\xff', b'123x cmd', b'-2 cmd'):
            self.unproven(self.scan(self.own + row + b'\n'))

    def test_idle_non_utf8_argument(self):
        self.assertEqual(self.scan(self.own + b'42 unrelated \xff\n').result, 'idle')
        result = self.scan(self.own + b'42 python /dir\xff/tools/adt act private\n')
        self.assertEqual(result.result, 'busy')
        self.assertEqual(result.processes[0].target, r'/dir\xff/tools/adt')
        self.assertNotIn('private', repr(result))

    def test_idle_uid_passed(self):
        seen = []
        result = state.scan_idle(self.uid + 1, list_processes=lambda uid: seen.append(uid) or self.own)
        self.assertEqual(seen, [self.uid + 1])
        self.assertEqual(result.result, 'idle')

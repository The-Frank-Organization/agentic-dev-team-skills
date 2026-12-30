"""PR P document routing and start-time snapshot behavior."""
from contextlib import closing
from dataclasses import asdict, replace
from hashlib import file_digest
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from relay_engine import api_operator_bridge, api_service, api_wire, jcs, lifecycle_paths, store_layout, version
from relay_engine.api_principals import OperatorPrincipal
from relay_engine.tests import test_api_service as fixture


DOCUMENTS = {
    '/': ('index.html', 'text/html; charset=utf-8'),
    '/page.js': ('page.js', 'text/javascript; charset=utf-8'),
    '/page.css': ('page.css', 'text/css; charset=utf-8'),
}


class DocumentFixture:
    start = fixture.ApiServiceTests.start

    def setUp(self):
        fixture.ApiServiceTests.setUp(self)
        self.service.bridge_port = 0
        self.service._notifier_mode = 'off'
        self.page = self.base / 'console_page'
        self.page.mkdir()
        self.original = {}
        for filename, _ in DOCUMENTS.values():
            self.original[filename] = b'start fixture: ' + filename.encode()
            (self.page / filename).write_bytes(self.original[filename])
        self.enterContext(patch.object(api_operator_bridge, '_PAGE_DIRECTORY', self.page))

    def start_page(self):
        _, ready = self.start()
        self.origin = ready['bridge_origin']

    def request(self, method, path, headers=None):
        with closing(HTTPConnection(urlsplit(self.origin).netloc, timeout=60)) as conn:
            conn.request(method, path, headers=headers or {})
            with conn.getresponse() as response:
                return response.status, dict(response.getheaders()), response.read()


    def start_context(self, item_id):
        self.start_page()
        self.bridge = self.service._bridge
        server = self.bridge._server
        session, token = server.create_session(server.launch_page._page_secret.value)
        self.headers = {'Origin': self.origin, 'Content-Type': 'application/json',
                        'Sec-Fetch-Site': 'same-origin', 'Cookie': f'{server.cookie_name}={session}',
                        'X-ADT-CSRF': token}
        self.args = {'item_id': item_id}
        self.dispatch = self.enterContext(patch.object(self.bridge, '_dispatch', wraps=self.bridge._dispatch))
        self.answer = self.enterContext(patch.object(api_operator_bridge, 'page_answer',
                                                     wraps=api_operator_bridge.page_answer))

    def context_request(self, *, method='POST', headers=None, body=None):
        self.dispatch.reset_mock()
        self.answer.reset_mock()
        self.before = self.bridge.status()
        if method == 'GET':
            path = '/api/read/queue.context?item_id=' + self.args['item_id']
        else:
            path = '/api/op/queue.context'
            if body is None:
                body = jcs.jcs_encode(self.args)
        with closing(HTTPConnection(urlsplit(self.origin).netloc, timeout=60)) as client:
            client.request(method, path, body, self.headers if headers is None else headers)
            with client.getresponse() as response:
                return response.status, response.read()

    def check_refused(self, reason, **options):
        self.check_refusal(self.context_request(**options), reason)

    def check_refusal(self, reply, reason):
        status, body = reply
        self.assertEqual(status, 403)
        self.assertEqual(body, b'{"error":"refused"}')
        expected = dict(self.before)
        expected[reason] = expected.get(reason, 0) + 1
        self.assertEqual(self.bridge.status(), expected)
        self.dispatch.assert_not_called()
        self.answer.assert_not_called()

    def check_answer(self, body):
        self.assertEqual(self.bridge.status(), self.before)
        self.dispatch.assert_called_once_with(self.bridge._page_state(),
                                              api_wire.ApiRequest('1', 'queue.context', self.args),
                                              principal=OperatorPrincipal('page'))
        self.answer.assert_called_once()
        envelope, = self.answer.call_args.args
        self.assertEqual(envelope['request_id'], '1')
        self.assertTrue(body == jcs.jcs_encode(envelope))
        return envelope


def context_page(case):
    """Give a read or operation test its own disposable page and an absent item."""
    from relay_engine.operator_queue import saga
    from relay_engine.submit import new_uuid7

    page = OperatorBridgeDocumentsTests()
    case.addCleanup(page.doCleanups)
    page.setUp()
    page.start_context(new_uuid7(1000))
    queue = page.service.operation_ports['queue.context']
    case.assertEqual(saga.reconcile_pass(queue.port, queue.runtime, queue.clock),
                     saga.ReconcileReport(0, 0, 0))
    case.assertTrue(queue.runtime.ready)
    return page


class OperatorBridgeDocumentsTests(DocumentFixture, unittest.TestCase):
    def _read_context_case(self, seed, path, hidden, project, read):
        from relay_engine.tests import test_queue_component as queue

        self.assertEqual(project, queue.P)
        fields = dict(relays='subject', edges='target_path', repositories='name', seats=None)
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, isolation_level=None)) as db:
            db.execute('PRAGMA foreign_keys=ON')
            seed.check(self, db)
            if hidden:
                db.execute('SAVEPOINT simulate')
            try:
                for table, ids in hidden.items():
                    queue.RegistryTests._project_missing(self, db, table, fields[table], ids)
                context = read(db)
            finally:
                if hidden:
                    db.execute('ROLLBACK TO simulate')
                    db.execute('RELEASE simulate')
                self.assertFalse(db.in_transaction)
                self.assertEqual(db.execute("SELECT name FROM sqlite_temp_master WHERE type='view'").fetchall(), [])
            seed.check(self, db)
        return context

    def _over_limit(self, context, item, observed):
        from relay_engine.operator_queue import component

        # Only this probe exceeds the subject schema limit. Size it before the handler's guard.
        empty = replace(context, claim=replace(context.claim, subject=''))
        sample = dict(item_id=item.item_id, item_revision=item.revision, observed_at_ms=observed,
                      project=dict(project_id=fixture.P, name='p'), **asdict(empty))
        wire = component.result_to_wire('queue.context', sample)
        subject = 'a' * (8388562 - len(jcs.jcs_encode(wire)))
        wire['claim']['subject'] = subject
        self.assertEqual(len(jcs.jcs_encode(wire)), 8388562)
        return replace(context, claim=replace(context.claim, subject=subject))

    def _check_context_case(self, mode, seed, path, port, item, observed, completed):
        from relay_engine.tests import test_queue_component as queue

        hidden = {}
        if mode == 'missing':
            hidden = dict(relays={seed.claim, *(row[2] for row in seed.files)},
                          edges={row[4] for row in seed.files}, repositories={seed.repository},
                          seats=set(seed.seats))
        elif mode == 'mixed':
            hidden = dict(relays={row[2] for row in seed.files[::2]},
                          edges={row[4] for row in seed.files[1::2]}, seats={seed.seats[65]})
        errors = []

        def read_ledger(project, read):
            try:
                context = self._read_context_case(seed, path, hidden, project, read)
                if mode == 'over-limit':
                    return self._over_limit(context, item, observed)
                return context
            except Exception as exc:
                errors.append(exc)
                raise

        with patch.object(port, 'read_ledger', side_effect=read_ledger) as reader:
            try:
                status, body = self.context_request()
                completed.append(mode)
            finally:
                # Surface a fixture failure directly, even if dispatch mapped it to handler_fault.
                if errors:
                    raise errors[0]
        reader.assert_called_once()
        if mode == 'over-limit':
            self.assertEqual(status, 503)
            envelope = self.check_answer(body)
            self.assertEqual(envelope, {
                'request_id': '1',
                'error': {'code': 'E_API_UNAVAILABLE', 'class': 'unavailable',
                          'cause': {'kind': 'runtime_not_ready'}, 'remedy': 'restore_expected_runtime'},
            })
            frame = api_wire.encode_api_response(envelope, self.service.registry, 'queue.context', None)
            self.assertEqual(int.from_bytes(frame[:4], 'big'), len(body))
            self.assertEqual(frame[4:], body)
            self.assertEqual(json.loads(frame[4:]), envelope)
            return

        self.assertEqual(status, 200)
        envelope = self.check_answer(body)
        self.assertEqual(set(envelope), {'request_id', 'result'})
        result = envelope['result']
        self.assertEqual(result['item_id'], item.item_id)
        self.assertEqual(result['item_revision'], str(item.revision))
        self.assertEqual(result['observed_at_ms'], str(observed))
        self.assertEqual(len(result['missing']), {'full': 0, 'missing': 3642, 'mixed': 1202}[mode])
        queue.RegistryTests._expect_large(self, result, seed, hidden)
        self.assertLessEqual(len(jcs.jcs_encode(result)), 6178473)

    def test_context_page_sizes(self):
        from relay_engine.operator_queue import component, saga
        from relay_engine.tests import test_queue_component as queue, test_queue_records

        seed, path = queue.RegistryTests._large_context(self)
        catalogue = test_queue_records.TestQueueRecords()
        self.addCleanup(catalogue.doCleanups)
        catalogue.setUp()
        item = queue.RegistryTests._raise_context_item(self, catalogue.conn, seed.claim, seed.request)
        self.assertFalse(catalogue.conn.in_transaction)
        port = test_queue_records.FileJobPort(catalogue.root)
        observed = 2000
        service = component.QueueService(port, saga.QueueRuntime(), lambda: observed)
        self.assertEqual(saga.reconcile_pass(port, service.runtime, service.clock), saga.ReconcileReport(0, 0, 0))
        self.assertTrue(service.runtime.ready)

        def ledger_digest():
            with path.open('rb') as stream:
                return file_digest(stream, 'sha256').digest()

        before = ledger_digest()
        snapshot = list(catalogue.conn.iterdump())
        self.start_context(item.item_id)
        ports = self.service.operation_ports
        original = ports['queue.context']
        completed = []
        try:
            ports['queue.context'] = service
            for mode in ('full', 'missing', 'mixed', 'over-limit'):
                with self.subTest(mode=mode):
                    self._check_context_case(mode, seed, path, port, item, observed, completed)
                    self.assertEqual(ledger_digest(), before)
                    self.assertEqual(list(catalogue.conn.iterdump()), snapshot)
        finally:
            ports['queue.context'] = original
        self.assertIs(ports['queue.context'], original)
        self.assertEqual(completed, ['full', 'missing', 'mixed', 'over-limit'])

    def test_page_documents_served(self):
        self.start_page()
        for path, (filename, content_type) in DOCUMENTS.items():
            with self.subTest(path=path):
                status, headers, body = self.request('GET', path, {'Sec-Fetch-Site': 'cross-site'})
                self.assertEqual((status, headers.get('Content-Type'), body),
                                 (200, content_type, self.original[filename]))
                self.assertEqual(self.request('GET', path, {'Origin': self.origin})[0], 200)
                for header, value in (('Host', 'other.invalid'), ('Origin', 'http://other.invalid')):
                    with self.subTest(header=header):
                        status, _, body = self.request('GET', path, {header: value})
                        self.assertEqual((status, body), (403, b'{"error":"refused"}'))
        for method, path in (('GET', '/favicon.ico'), ('HEAD', '/'), ('POST', '/')):
            with self.subTest(method=method, path=path):
                count = self.service._bridge.status().get('route', 0)
                self.assertEqual(self.request(method, path)[0], 403)
                self.assertEqual(self.service._bridge.status().get('route', 0), count + 1)

    def test_page_files_read_once(self):
        runtime = Path(lifecycle_paths.runtime_dir(
            self.admitted.idle.store, platform=sys.platform, environ=os.environ, home=str(self.home)))
        ready = runtime / 'ready.json'
        open_file = os.open
        for filename, _ in DOCUMENTS.values():
            target = self.page / filename
            for fault in ('missing', 'unreadable', 'directory'):
                with self.subTest(filename=filename, fault=fault):
                    if fault != 'unreadable':
                        target.unlink()
                    if fault == 'directory':
                        target.mkdir()

                    def open_at_start(path, *args, **kwargs):
                        if fault == 'unreadable' and Path(path) == target:
                            raise PermissionError(str(target))
                        return open_file(path, *args, **kwargs)

                    try:
                        with (patch.object(api_operator_bridge.os, 'open', side_effect=open_at_start),
                              patch.object(version, 'fingerprint',
                                           side_effect=version.FingerprintError('missing-member')) as fingerprint):
                            try:
                                self.service.start()
                            except version.FingerprintError:
                                self.fail('fingerprint masked the page-specific startup refusal')
                            except api_service.ServiceStartRefused as refusal:
                                entry = f'relay_engine/console_page/{filename}'
                                self.assertEqual(refusal.reason, 'console_page_unavailable')
                                self.assertEqual(refusal.entry, entry)
                                self.assertEqual(str(refusal), f'console_page_unavailable: {entry}')
                            else:
                                self.fail('start did not refuse the unavailable page file')
                        fingerprint.assert_not_called()
                        self.assertIsNone(self.service.ready_path)
                        self.assertIsNone(self.service._bridge)
                        self.assertFalse(os.path.lexists(runtime))
                        self.assertFalse(os.path.lexists(ready))
                        with store_layout.IncumbentGuard.acquire(self.root):
                            pass
                    finally:
                        if fault == 'directory':
                            target.rmdir()
                        target.write_bytes(self.original[filename])
        self.assertEqual(str(api_service.ServiceStartRefused('bridge_port_unavailable')),
                         'bridge_port_unavailable')

        self.start_page()
        self.assertTrue(ready.is_file())
        for path, (filename, content_type) in DOCUMENTS.items():
            with self.subTest(path=path):
                (self.page / filename).write_bytes(b'changed while the service was running')
                for _ in range(2):
                    status, headers, body = self.request('GET', path)
                    self.assertEqual((status, headers.get('Content-Type'), body),
                                     (200, content_type, self.original[filename]))

    def test_large_page_file_is_served_byte_exact(self):
        expected = bytes(range(256)) * 4097
        (self.page / 'page.js').write_bytes(expected)
        self.start_page()
        status, headers, body = self.request('GET', '/page.js')
        self.assertEqual((status, headers.get('Content-Type'), body),
                         (200, 'text/javascript; charset=utf-8', expected))

    def test_bridge_rejects_non_roster_page_keys(self):
        with self.assertRaisesRegex(ValueError, '^invalid page file names$'):
            api_operator_bridge.OperatorBridge(
                port=0, run_id='run', store_id='store', clock_ms=lambda: 0,
                dispatch=None, supervisor_post=None,
                page_files={'index.html': b'', 'page.js': b'', 'extra.css': b''})

    def test_start_refusal_rejects_non_roster_entries(self):
        for reason, entry in (('bridge_port_unavailable', 'relay_engine/console_page/page.js'),
                              ('console_page_unavailable', '/foreign/page.js')):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, '^invalid page entry$'):
                api_service.ServiceStartRefused(reason, entry=entry)

    def test_no_bridge_does_not_load_page_files(self):
        self.service.bridge_port = None
        (self.page / 'index.html').unlink()
        ready, data = self.start()
        self.assertTrue(ready.is_file())
        self.assertNotIn('bridge_origin', data)

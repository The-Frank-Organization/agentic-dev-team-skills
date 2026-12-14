"""Exercise the bridge's run-scoped notice and its asynchronous acknowledgement."""
from contextlib import closing
from http.client import HTTPConnection
import threading
import time
import unittest
from uuid import UUID, uuid4

from relay_engine import api_operator_bridge, supervision
from relay_engine.api_principals import ServicePrincipal
from relay_engine.operator_queue import records


def refuse_origin(bridge):
    with closing(HTTPConnection('127.0.0.1', bridge._server.server_port, timeout=60)) as client:
        client.request('GET', '/', headers={'Origin': 'https://wrong.invalid'})
        response = client.getresponse()
        response.read()
        return response.status


class TestBridgeRefusals(unittest.TestCase):
    def bridge(self, post):
        bridge = api_operator_bridge._new_operator_bridge(
            port=0, run_id=str(uuid4()), store_id='store',
            clock_ms=lambda: time.monotonic_ns() // 1_000_000,
            dispatch=self.fail, supervisor_post=post, open_backend=self.fail)
        bridge.start()
        self.addCleanup(bridge.stop)
        return bridge

    def test_bridge_refused_once_per_run(self):
        entries = []
        entered, release, done = threading.Event(), threading.Event(), threading.Event()

        def queue(entry):
            entered.set()
            if release.wait(60):
                entry.on_result({'item_id': 'first'})
                done.set()

        def post(entry):
            entries.append(entry)
            worker = threading.Thread(target=queue, args=(entry,))
            worker.start()
            self.addCleanup(worker.join, 7)
            self.addCleanup(release.set)
            return True

        bridge = self.bridge(post)
        bridge._record('session')
        bridge._record('csrf')
        self.assertEqual(entries, [])
        try:
            self.assertEqual(refuse_origin(bridge), 403)
            self.assertEqual(len(entries), 1)
            self.assertTrue(entered.wait(60))
            self.assertFalse(done.is_set())
        finally:
            release.set()
        self.assertTrue(done.wait(60))
        self.assertEqual(refuse_origin(bridge), 403)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].principal, ServicePrincipal('operator_bridge'))
        self.assertEqual(entries[0].args['condition_key'], bridge._run_id)

        entries.clear()
        pending = self.bridge(lambda entry: entries.append(entry) or True)
        self.assertEqual(refuse_origin(pending), 403)
        entries[0].on_result(records.QueueRefusal('E_API_UNAVAILABLE', 'runtime_not_ready'))
        self.assertEqual(refuse_origin(pending), 403)
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0].args['operation_key'], entries[1].args['operation_key'])
        entries[1].on_result({'item_id': 'second'})
        pending._record('host')
        self.assertEqual(len(entries), 2)

    def test_bridge_refused_raise_args(self):
        entries = []

        def refuse(entry):
            entries.append(entry)
            return False

        bridge = self.bridge(refuse)
        bridge._record('origin')
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertIsInstance(entry, supervision.QueueEntry)
        self.assertEqual(entry.principal, ServicePrincipal('operator_bridge'))
        self.assertEqual((entry.call, entry.dedupe_key), ('raise', 'bridge_refused'))
        expected = dict(kind='notice', subkind='bridge_refused', project_id=None,
                        condition_key=bridge._run_id, pins={}, actor_address=None)
        self.assertEqual({k: entry.args[k] for k in expected}, expected)
        key = entry.args['operation_key']
        self.assertEqual(UUID(key).version, 4)
        bridge._record('host')
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[1].args['operation_key'], key)
        other = self.bridge(refuse)
        other._record('origin')
        self.assertEqual(len(entries), 3)
        self.assertNotEqual(entries[2].args['operation_key'], key)
        self.assertEqual(entries[2].args['condition_key'], other._run_id)

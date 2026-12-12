"""The bridge notice belongs to one run and only the operator can dismiss it."""
from dataclasses import astuple
import unittest
from uuid import uuid4

from relay_engine import store_layout
from relay_engine.api_principals import OperatorPrincipal, ServicePrincipal
from relay_engine.operator_queue import component, kinds, notifier, saga
from relay_engine.tests import test_queue_kinds, test_queue_notifier


TEXT = ('v3 refused a request to act as you that did not come from its own page '
        'address; nothing was changed. If you did not just use a v3 page at '
        'another address, another site may have tried.')


class TestQueueBridge(unittest.TestCase):
    def setUp(self):
        test_queue_notifier.TestQueueNotifier.setUp(self)
        self.queue = component.QueueService(self.port, saga.QueueRuntime(), lambda: 1000)
        self.queue.runtime.ready = True
        self.page = OperatorPrincipal('page')

    def raise_notice(self, run, project=None, service='operator_bridge'):
        args = dict(kind='notice', subkind='bridge_refused', project_id=project,
                    condition_key=run, actor_address=None, pins={},
                    texts={'sentence': 'bridge_refused'}, operation_key=str(uuid4()))
        return self.queue.run('queue.raise', args, ServicePrincipal(service))

    def counts(self):
        return tuple(self.conn.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0]
                     for table in ('queue_items', 'queue_notifications'))

    def test_bridge_refused_once_per_run(self):
        first = self.raise_notice('R')
        self.assertEqual(self.counts(), (1, 1))
        delivered = []
        notifier.notify_pass(self.port, delivered.append, 1000, notifier='notify-send')
        self.assertEqual(len(TEXT.encode()), 183)
        self.assertEqual(delivered, [['notify-send', '--', 'v3: operator_bridge', TEXT]])
        second = self.raise_notice('R')
        self.assertEqual(second['item_id'], first['item_id'])
        self.assertFalse(second['replayed'])
        self.assertEqual(self.counts(), (1, 1))
        self.conn.close()
        self.conn = store_layout.open_catalogue(self.root)
        args = dict(scope='machine', state_filter=None, kind_filter=None,
                    page_size=100, continuation=None)
        items = self.queue.run('queue.list', args, self.page)['items']
        self.assertEqual([(i['item_id'], i['state']) for i in items],
                         [(first['item_id'], 'pending')])
        self.assertNotEqual(self.raise_notice('R+1')['item_id'], first['item_id'])
        self.assertEqual(self.counts(), (2, 2))

    def test_bridge_refused_has_no_raiser_clear(self):
        for action in ('queue.open', 'queue.dismiss'):
            item = self.raise_notice(action)
            before = tuple(self.conn.iterdump())
            refusal = self.queue.clear_condition(ServicePrincipal('operator_bridge'),
                item['item_id'], 'notice', 'bridge_refused', None, action)
            self.assertEqual(refusal.cause_kind, 'subject_unresolved')
            self.assertEqual(tuple(self.conn.iterdump()), before)
            self.assertEqual(item['state'], 'pending')
            args = dict(item_id=item['item_id'], expected_revision=item['revision'],
                        operation_key=str(uuid4()))
            self.assertEqual(self.queue.run(action, args, self.page)['state'], 'dismissed')

    def test_bridge_refused_controls(self):
        for kwargs, cause in ((dict(project=test_queue_notifier.P), 'subject_unresolved'),
                              (dict(service='console_queue'), 'kind_not_raisable')):
            with self.subTest(cause=cause):
                before = tuple(self.conn.iterdump())
                self.assertEqual(self.raise_notice('R', **kwargs).cause_kind, cause)
                self.assertEqual(tuple(self.conn.iterdump()), before)

    def test_matrix_with_bridge_row(self):
        rows = tuple(map(astuple, kinds.RAISER_MATRIX))
        self.assertEqual([r for r in rows if r[1] == 'bridge_refused'],
                         [('notice', 'bridge_refused', 'queue.raise', 'operator_bridge', 'pr4', None)])
        self.assertEqual(rows, test_queue_kinds.EXPECTED_MATRIX)

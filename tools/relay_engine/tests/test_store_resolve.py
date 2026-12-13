"""Reservation questions and checked No turns on an incumbent ledger."""
from contextlib import closing
import json
import sqlite3
from types import SimpleNamespace
import unittest
from unittest import mock

from relay_engine import (api_authority, api_writer, approval_seal, approvals, lifecycle_outbox,
                          restore_cancel, seal_slots, store_items, store_layout)
from relay_engine.api_principals import OperatorPrincipal
from relay_engine.tests import records_seal, test_store_join
from relay_engine.tests.test_api_writer import P, Q, ServiceReleaseFixture


class ResolveTests(unittest.TestCase):
    joined_writer = test_store_join.TestGuardedStoreJoin.joined_writer
    module = test_store_join.TestGuardedStoreJoin.module
    outcome = test_store_join.TestGuardedStoreJoin.outcome

    def setUp(self):
        test_store_join.TestGuardedStoreJoin.setUp(self)
        with self.ledger() as db:
            records_seal.bind_existing_ledger(self, db)
        self.chain = approval_seal.current_chain(P)
        self.seal = approval_seal._installed()
        from relay_engine.api_service import _ServiceSealRenderer
        renderer = _ServiceSealRenderer(
            self.seal, store_root=self.root, open_reader=store_layout.open_ledger_readonly,
            events_after=approvals.events_after, clock_ms=approvals._at_ms, tick=lambda _: False,
            wait=lambda event, seconds: event.wait(seconds), bound_s=5)
        self.seal.attach_renderer(renderer)
        self.addCleanup(renderer.stop)
        self.writer = None

    def ledger(self):
        return closing(store_layout.open_ledger(self.root, P))

    def catalogue(self):
        return closing(store_layout.open_catalogue(self.root))

    def reserve(self, number=1):
        approval_seal.reserve(P, self.chain, kind='slip-revoked', subject='absent',
                              payload=b'{"slip_id":"absent"}', transaction=number,
                              declared_kinds=('slip-revoked',))

    def start(self, *, mixed=False, last=1):
        if last == 420:
            with self.seal._locked(P, exclusive=True):
                state = self.seal._item(P, self.chain, seal_slots.ItemKind.COUNTER)
                with self.seal._open(P, self.chain + '.counter', write=True) as fd:
                    seal_slots.write_next(fd, state, value=419)
            with self.ledger() as db, db:
                for number in range(1, 420):
                    approvals._write_event(db, P, self.chain, number, 'void', b'{}')
            self.seal.renderer._raise(P, self.chain, 419)
        self.reserve(last)
        if mixed:
            self.reserve(2)
            path = self._records_seal_binding.directory / 'seal' / 'projects' / P / (self.chain + '.entry.2')
            data = json.loads(path.read_bytes())
            data['sha256'] = '0' * 64
            path.write_bytes(approval_seal.jcs_encode(data))
        self.assertEqual(self.restart().cause, 'reservation_unresolved')
        self.assertEqual(len(self.raises()), 1)
        self.item = self.raises()[0]

    def restart(self):
        if self.writer:
            self.writer.close()
        self.writer, self.join = self.joined_writer(hooks=self.seal.renderer)
        return self.outcome(self.writer)

    def raises(self):
        with self.catalogue() as cat, closing(cat.execute("SELECT id FROM store_operator_items WHERE kind='project_held_5d' "
                                      "AND ends IS NULL AND project_id=? ORDER BY id", (P,))) as rows:
            return [store_items.read_item(cat, i) for i, in rows.fetchall()]

    def answers(self):
        with self.ledger() as db, closing(db.execute('SELECT * FROM resolve_answers')) as rows:
            return rows.fetchall()

    def snapshot(self):
        with self.ledger() as db, self.catalogue() as cat:
            return list(db.iterdump()), list(cat.iterdump()), self.writer.project_view()

    def answer(self, item=None):
        from relay_engine import store_resolve
        return store_resolve.answer_no(self.writer, P, self.item.id if item is None else item, at_ms=123)

    def read(self):
        from relay_engine import store_resolve
        return store_resolve.question(self.writer, P)

    def pending(self):
        self.start()
        with mock.patch.object(self.writer, 'end_hold'):
            self.assertEqual(self.answer().kind, 'completed')
        self.assertIsNone(self.raises()[0].end_id)

    def test_raise_at_question_reuses_open_raise(self):
        self.start()
        self.assertEqual(self.item.subject, self.chain)
        self.assertEqual(self.restart().cause, 'reservation_unresolved')
        self.assertEqual(self.raises(), [self.item])

    def test_raise_mixed_question_keeps_causes(self):
        self.start(mixed=True)
        self.assertEqual(self.item.fields['entries'], [
            dict(number=1, kind='slip-revoked', subject='absent',
                 runtime_instance_id=approval_seal.runtime_instance_id(), transaction=1),
            dict(number=2, cause='checksum')])

    def test_raise_write_failure_not_served_then_no_duplicate(self):
        self.reserve()
        with mock.patch.object(store_items, 'write_raise', side_effect=OSError):
            self.assertEqual(self.restart().state, 'not_served')
        self.assertNotIn(P, self.writer.project_view()[1])
        self.assertEqual(self.raises(), [])
        with self.assertRaisesRegex(api_writer.WriterUnavailable, 'project_not_reservation_held'):
            self.read()
        submit = api_writer.JoinPort.submit_catalogue

        def unknown(port, job):
            self.assertTrue(submit(port, job).commit)
            return api_writer.JobOutcome(False, None, True, 'commit_unknown')

        with mock.patch.object(api_writer.JoinPort, 'submit_catalogue', unknown):
            self.assertEqual(self.restart().state, 'not_served')
        self.assertNotIn(P, self.writer.project_view()[1])
        self.assertEqual(self.restart().cause, 'reservation_unresolved')
        self.assertEqual(len(self.raises()), 1)

    def test_recovery_before_restore_or_report_hold(self):
        self.pending()
        self.writer.close()
        self.writer, self.join = self.joined_writer(hooks=self.seal.renderer)
        with self.ledger() as db:
            restore_cancel.cancel_all(db, P, 'job', 130)
        self.assertEqual(self.outcome(self.writer).cause, 'restore_held')
        self.join.assert_not_called()
        self.assertIsNone(self.raises()[0].end_id)
        self.writer.close()
        with self.ledger() as db:
            restore_cancel.release(db, P, 'operator', 140, surface='terminal')
        with self.catalogue() as cat, cat:
            report = store_items.write_raise(cat, kind='report_awaiting_confirmation',
                                             subject='report', project_id=P, fields={}, at_ms=150)
        self.assertEqual(self.restart().cause, f'report_unconfirmed:{report}')
        end = self.raises()[0].end_id
        self.assertIsNotNone(end)
        self.assertEqual(self.restart().cause, f'report_unconfirmed:{report}')
        self.assertEqual(self.raises()[0].end_id, end)

    def later(self):
        self.start()
        self.assertEqual(self.answer().kind, 'completed')
        self.assertEqual(self.outcome(self.writer).state, 'served')
        self.writer.close()
        self.reserve(2)
        self.assertEqual(self.restart().cause, 'reservation_unresolved')
        return self.raises()

    def test_later_hold_on_same_chain_gets_new_raise(self):
        old, new = self.later()
        self.assertIsNotNone(old.end_id)
        self.assertIsNone(new.end_id)
        self.assertNotEqual(old.id, new.id)
        self.assertEqual([e['number'] for e in new.fields['entries']], [2])

    def settlement_rows(self):
        with self.ledger() as db:
            return [row for row in lifecycle_outbox.read_after(db, P, 0, limit=10)
                    if isinstance(row, lifecycle_outbox.SettlementRow)]

    def test_answer_completed_writes_resolve_rows(self):
        self.start(mixed=True)
        returned = []
        write = approvals.write_resolve_rows

        def capture(*args, **kwargs):
            unread = write(*args, **kwargs)
            returned.append(unread)
            return unread

        with (mock.patch.object(approvals, 'write_resolve_rows', side_effect=capture),
              mock.patch.object(approvals, 'note_settlement', wraps=approvals.note_settlement) as note):
            result = self.answer()
        self.assertEqual(result.kind, 'completed')
        note.assert_called_once_with(mock.ANY, P, self.chain)
        self.assertEqual(returned, [(2,)])
        answer, = self.answers()
        self.assertEqual(tuple(json.loads(answer[4])), returned[0])
        row, = self.settlement_rows()
        self.assertEqual((row.chain_id, row.runtime_instance_id, row.transaction_ordinal,
                          row.subkind, row.occasion, row.committed_at_ms),
                         (self.chain, approval_seal.runtime_instance_id(), 1, 'settlement_undone', 'resolve', 123))
        self.assertEqual(row.events, (lifecycle_outbox.SettledEvent(1, 'slip-revoked', 'absent'),))

    def assert_no_resolve_rows(self, expected):
        with (mock.patch.object(approvals, 'write_resolve_rows', wraps=approvals.write_resolve_rows) as write,
              mock.patch.object(approvals, 'note_settlement', wraps=approvals.note_settlement) as note):
            self.assertEqual(self.answer().kind, expected)
        write.assert_not_called()
        note.assert_not_called()
        self.assertEqual(self.settlement_rows(), [])

    def test_answer_mismatch_no_resolve_rows(self):
        self.start()
        self.seal.renderer._raise(P, self.chain, 1)
        self.assert_no_resolve_rows('refused_mismatch')

    def test_answer_nothing_open_no_resolve_rows(self):
        self.at_420()
        self.assert_no_resolve_rows('nothing_open')

    def test_answer_completed_then_join_ends_raise(self):
        self.start(mixed=True)
        result = self.answer()
        self.assertEqual((result.kind, result.voided, result.unread), ('completed', 2, (2,)))
        self.assertEqual(self.outcome(self.writer).state, 'served')
        self.assertEqual(self.answers(), [(self.item.id, self.chain, 'no', 2, '[2]', 123)])
        with self.ledger() as db:
            self.assertEqual([e.kind for e in approvals.events_after(db, P, self.chain, 0)], ['void', 'void'])
        self.assertEqual(approval_seal.rendered_through(P, self.chain), 2)
        with self.catalogue() as cat:
            end = store_items.read_item(cat, self.raises()[0].end_id)
        self.assertEqual(end.fields, dict(answer='no', voided=2, unread=[2]))
        for stmt in ('DELETE FROM resolve_answers', 'UPDATE resolve_answers SET voided=3'):
            with self.ledger() as db, self.assertRaises(sqlite3.IntegrityError), db:
                db.execute(stmt).close()

    def test_answer_refused_mismatch_writes_nothing(self):
        self.start()
        self.seal.renderer._raise(P, self.chain, 1)
        before = self.snapshot()
        self.assertEqual(self.answer().kind, 'refused_mismatch')
        self.assertEqual(self.snapshot(), before)

    def at_420(self):
        self.start(last=420)
        with self.ledger() as db, db:
            approvals._write_event(db, P, self.chain, 420, 'void', b'{}')
        self.assertEqual(approval_seal.rendered_through(P, self.chain), 419)
        self.assertEqual(approval_seal.counter_head(P, self.chain), 420)

    def test_answer_nothing_open_with_open_raise(self):
        self.at_420()
        before = self.snapshot()
        result = self.answer()
        self.assertEqual((result.kind, result.voided, result.unread), ('nothing_open', 0, ()))
        self.assertEqual(self.snapshot(), before)

    def test_answer_after_completed_not_held(self):
        self.start()
        self.assertEqual(self.answer().kind, 'completed')
        self.assertEqual(self.outcome(self.writer).state, 'served')
        before = self.snapshot()
        with self.assertRaisesRegex(api_writer.WriterUnavailable, 'project_not_reservation_held'):
            self.answer()
        self.assertEqual(self.snapshot(), before)

    def test_answer_missing_raise(self):
        self.start()
        with self.catalogue() as cat, cat:
            store_items.write_end(cat, raise_id=self.item.id, fields={}, at_ms=3)
        before = self.snapshot()
        self.assertEqual(self.answer().kind, 'not_this_question')
        with self.assertRaisesRegex(api_writer.WriterUnavailable, 'question_item_missing'):
            self.read()
        self.assertEqual(self.snapshot(), before)

    def test_restore_caller_default_hold(self):
        self.start()
        port = api_authority._AuthorityPort(SimpleNamespace(port=self.writer, clock=lambda: 1))
        before = self.snapshot()
        self.assertEqual(port.end_hold(OperatorPrincipal('terminal'), {'project_id': P}), {'outcome': 'not-held'})
        self.assertEqual(self.snapshot(), before)

    def test_answer_not_this_question(self):
        old, new = self.later()
        with self.catalogue() as cat, cat:
            foreign = store_items.write_raise(cat, kind='project_held_5d', project_id=Q,
                                              subject=self.chain, fields={}, at_ms=2)
        before = self.snapshot()
        for key in (old.id, foreign, 999999):
            self.assertEqual(self.answer(key).kind, 'not_this_question')
            self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.read().raise_id, new.id)

    def test_hold_release_declared_kind(self):
        self.start()
        run = mock.Mock()
        job = SimpleNamespace(run=run, files=frozenset({str(store_layout.ledger_path(self.root, P))}))
        with self.assertRaisesRegex(api_writer.WriterUnavailable, 'project_not_restore_held'):
            self.writer.submit_hold_release(P, job, hold=api_writer.Hold('other', 'restore_held'))
        run.assert_not_called()

    def test_answer_commit_unknown(self):
        self.start()
        self.writer.bind_service_owner(None, SimpleNamespace(attempt=None, admission_closed=False))
        commit = approvals.commit

        def deferred(conn):
            conn.execute('CREATE TEMP TABLE parent(id INTEGER PRIMARY KEY)').close()
            conn.execute('CREATE TEMP TABLE child(id INTEGER REFERENCES parent(id) '
                         'DEFERRABLE INITIALLY DEFERRED)').close()
            conn.execute('INSERT INTO child VALUES (42)').close()
            try:
                return commit(conn)
            except sqlite3.IntegrityError as error:
                self.assertEqual(error.sqlite_errorname, 'SQLITE_CONSTRAINT_FOREIGNKEY')
                raise

        with mock.patch.object(approvals, 'commit', deferred):
            self.assertEqual(self.answer().kind, 'commit_unknown')
        self.assertNotIn(P, self.writer.served_projects())

    def test_close_failure_after_commit_stays_completed(self):
        self.start()
        close = self.writer._close_handle

        def fail(conn):
            close(conn)
            raise OSError('close')

        with mock.patch.object(self.writer, '_close_handle', fail):
            self.assertEqual(self.answer().kind, 'completed')
        self.assertIn(P, self.writer._rollback_errors)
        self.assertNotIn(P, self.writer.served_projects())
        self.assertIsNone(self.raises()[0].end_id)
        self.assertEqual(self.restart().state, 'served')
        self.assertIsNotNone(self.raises()[0].end_id)
        self.assertEqual(len(self.answers()), 1)

    def test_crash_before_end_then_seal_hold_recovers_once(self):
        self.pending()
        with mock.patch.object(approval_seal, 'current_chain', return_value=None):
            self.assertEqual(self.restart().cause, 'pointer_unset')
            end = self.raises()[0].end_id
            self.assertIsNotNone(end)
            self.assertEqual(self.restart().cause, 'pointer_unset')
            self.assertEqual(self.raises()[0].end_id, end)

    def test_question_lists_raise_and_open_numbers(self):
        self.start(mixed=True)
        before = self.snapshot()
        q = self.read()
        self.assertEqual((q.raise_id, q.chain_id, q.minted_at_ms),
                         (self.item.id, self.chain, self.item.fields['minted_at']))
        self.assertEqual(list(q.entries), self.item.fields['entries'])
        self.assertEqual([e['number'] for e in q.entries], [1, 2])
        self.assertEqual(q.entries[1]['cause'], 'checksum')
        self.assertEqual(self.snapshot(), before)

    def test_question_after_completed_not_held(self):
        self.start()
        self.assertEqual(self.answer().kind, 'completed')
        self.assertEqual(self.outcome(self.writer).state, 'served')
        with self.assertRaisesRegex(api_writer.WriterUnavailable, 'project_not_reservation_held'):
            self.read()

    def test_question_none_at_420(self):
        self.at_420()
        with self.ledger() as db, db:
            db.execute("INSERT INTO resolve_answers VALUES (?,?,'no',1,'[]',123)",
                            (self.item.id, self.chain)).close()
        before = self.snapshot()
        self.assertIsNone(self.read())
        self.assertEqual(self.snapshot(), before)

    def test_question_read_failure_raises(self):
        self.start()
        with mock.patch.object(approval_seal, 'reservations_above', side_effect=OSError('read')):
            with self.assertRaisesRegex(OSError, 'read'):
                self.read()

    def test_question_mismatch(self):
        self.start()
        from relay_engine import store_resolve
        self.seal.renderer._raise(P, self.chain, 1)
        before = self.snapshot()
        self.assertIsInstance(self.read(), store_resolve.MismatchResult)
        self.assertEqual(self.snapshot(), before)

    def test_failed_end_at_join_not_served(self):
        self.pending()
        with mock.patch.object(store_items, 'write_end', side_effect=OSError):
            self.assertEqual(self.restart().state, 'not_served')
        self.assertNotIn(P, self.writer.project_view()[1])
        self.assertNotIn(P, self.writer.served_projects())
        self.assertIsNone(self.raises()[0].end_id)


class ServiceAnswerTests(ServiceReleaseFixture, unittest.TestCase):
    def setUp(self):
        from relay_engine import store_resolve

        self.held_service(restore=False)
        self.question = store_resolve.question(self.writer, P)
        self.hooks = self.writer._hooks

    def answer(self):
        from relay_engine import store_resolve

        return store_resolve.answer_no(self.writer, P, self.question.raise_id, at_ms=123)

    def test_answer_through_service_hooks(self):
        self.assertEqual(self.answer().kind, 'completed', self.writer._rollback_errors)
        self.assertEqual(approval_seal.rendered_through(P, self.chain), 1)
        self.assert_rejoined()
        with closing(store_layout.open_catalogue_readonly(self.root)) as cat:
            self.assertIsNotNone(store_items.read_item(cat, self.question.raise_id).end_id)

    def snapshot(self):
        path = store_layout.ledger_path(self.root, P)
        with closing(store_layout._immutable_incumbent_read(path)) as db, \
                closing(store_layout.open_catalogue_readonly(self.root)) as cat:
            return list(db.iterdump()), list(cat.iterdump()), self.writer.project_view()

    def test_answer_owner_open_failure_writes_nothing(self):
        before = self.snapshot()
        fault = OSError('open owner')
        with mock.patch.object(self.hooks, 'ledger_opened', side_effect=fault):
            with self.assertRaises(OSError) as raised:
                self.answer()
        self.assertIs(raised.exception, fault)
        self.assertEqual(self.snapshot(), before)

    def close_answer(self, outcome):
        close = self.hooks.ledger_closing

        def finish(project, *, deadline=None):
            self.assertTrue(close(project, deadline=deadline))
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        with mock.patch.object(self.hooks, 'ledger_closing', finish):
            self.assertEqual(self.answer().kind, 'completed', self.writer._rollback_errors)
        if outcome is None:
            self.assert_rejoined()
        else:
            self.assertIn(P, self.writer._rollback_errors)
            self.assertNotIn(P, self.writer.served_projects())
            self.assertEqual(self.writer._held[P].cause, 'reservation_unresolved')

    def test_answer_owner_close_false(self):
        self.close_answer(False)

    def test_answer_owner_close_raised(self):
        self.close_answer(OSError('close owner'))

    def test_answer_owner_close_none(self):
        self.close_answer(None)

    def test_answer_drain_fault_holds_seal(self):
        with self.fail_drain() as fault:
            answer = self.answer()
        self.assertEqual(answer.kind, 'completed')
        self.assert_seal_hold(fault)
        with closing(store_layout.open_catalogue_readonly(self.root)) as cat:
            self.assertIsNone(store_items.read_item(cat, self.question.raise_id).end_id)
        self.writer.seal_cleared(P, fault.cause)
        self.assert_rejoined()
        with closing(store_layout.open_catalogue_readonly(self.root)) as cat:
            self.assertIsNotNone(store_items.read_item(cat, self.question.raise_id).end_id)

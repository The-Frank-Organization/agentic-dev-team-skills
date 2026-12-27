"""After-restore holds and start settlement on the project join."""
from contextlib import closing, contextmanager, redirect_stdout
from io import StringIO
import os
from pathlib import Path
import runpy
import sqlite3
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock
from uuid import uuid4

from relay_engine import (api_platform, api_writer, approval_seal, approvals, lifecycle_cli,
                          lifecycle_state, restore_cancel, store_backup, store_items, store_join,
                          store_layout, store_steps)
from relay_engine.seal_types import SealUnusable
from relay_engine.tests import records_seal, test_api_service, test_records_slips
from relay_engine.tests.test_api_writer import P, Q, ProjectWriterFixture
from relay_engine.tests.test_store_lifecycle import (
    _INCUMBENT_STORE_ID, _incumbent_birth, _incumbent_boot, _materialize_incumbent_store,
)

REPORT = 'report_awaiting_confirmation'
NEW_FOLDER = 'project_held_new_folder'


class TestStoreJoin(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'store'
        self.cat = store_layout.open_catalogue(self.root, kind='isolated')
        self.addCleanup(self.cat.close)
        self.ledger = store_layout.open_ledger(self.root, P, create=True)
        self.addCleanup(self.ledger.close)
        self.ledger.execute(
            "INSERT INTO projects (id,name,created_at) VALUES (?, 'test', 1)", (P,)).close()
        self.ledger.commit()
        self.port = mock.Mock(spec=api_writer.JoinPort)
        self.port.read.side_effect = lambda fn: fn(self.ledger)
        self.port.read_catalogue.side_effect = lambda fn: fn(self.cat)

    def module(self):
        try:
            from relay_engine import store_join
        except ImportError as error:
            self.fail(f'project_join is missing: {error}')
        return store_join

    def raise_report(self, subject, scope):
        return store_items.write_raise(
            self.cat, kind=REPORT, subject=subject, project_id=scope, fields={}, at_ms=1)

    def hold(self, cause):
        with self.assertRaises(api_writer.ProjectHeld) as error:
            self.module().project_join(self.port, P)
        self.assertEqual((error.exception.project_id, error.exception.kind, error.exception.cause),
                         (P, 'other', cause))

    def test_join_holds_restore_held(self):
        restore_cancel.cancel_all(self.ledger, P, 'job', 1)
        self.hold('restore_held')
        self.port.read_catalogue.assert_not_called()
        records_seal.bind_existing_ledger(self, self.ledger)
        restore_cancel.release(self.ledger, P, 'operator', 2, surface='terminal')
        mod = self.module()
        with mock.patch.object(mod, 'row_11') as tail:
            mod.project_join(self.port, P)
        self.port.read_catalogue.assert_called_once()
        tail.assert_called_once_with(self.port, P)

    def test_join_holds_report_unconfirmed(self):
        first = self.raise_report('store report', None)
        second = self.raise_report('project report', P)
        self.hold(f'report_unconfirmed:{first}')
        store_items.write_end(self.cat, raise_id=first, fields={}, at_ms=2)
        self.hold(f'report_unconfirmed:{second}')
        store_items.write_end(self.cat, raise_id=second, fields={}, at_ms=3)
        mod = self.module()
        with mock.patch.object(mod, 'row_11') as tail:
            mod.project_join(self.port, P)
        tail.assert_called_once_with(self.port, P)

    def test_join_order_and_no_writes(self):
        self.raise_report('report', P)
        restore_cancel.cancel_all(self.ledger, P, 'job', 1)
        changes = self.ledger.total_changes, self.cat.total_changes
        self.hold('restore_held')
        self.port.read_catalogue.assert_not_called()
        self.port.submit.assert_not_called()
        self.assertEqual((self.ledger.total_changes, self.cat.total_changes), changes)

    def test_held_gate_read_only(self):
        with store_backup.jobs_lock(self.root), self.cat:
            self.cat.execute('BEGIN IMMEDIATE').close()
            key = store_items.ensure_raise(self.cat, kind=NEW_FOLDER, subject='job-a',
                                           project_id=P, fields={}, at_ms=1)
        changes = self.ledger.total_changes, self.cat.total_changes
        with mock.patch.object(store_join, 'row_11') as tail:
            self.hold('new_folder')
            tail.assert_not_called()
            self.port.submit.assert_not_called()
            self.port.submit_catalogue.assert_not_called()
            self.assertEqual((self.ledger.total_changes, self.cat.total_changes), changes)
            with store_backup.jobs_lock(self.root), self.cat:
                store_items.write_end(self.cat, raise_id=key, fields={}, at_ms=2)
            store_join.project_join(self.port, P)
            tail.assert_called_once_with(self.port, P)


class TestNewFolderJoin(ProjectWriterFixture):
    def setUp(self):
        super().setUp()
        self.make_ledger(Q)
        for project in (P, Q):
            with closing(store_layout.open_ledger(self.root, project)) as conn:
                records_seal.bind_existing_ledger(self, conn)

    def raise_hold(self, project, *, duplicate=False):
        key = dict(kind=NEW_FOLDER, project_id=project, subject='job-a', fields={})
        with (store_backup.jobs_lock(self.root),
              closing(store_layout.open_catalogue(self.root)) as cat, cat):
            cat.execute('BEGIN IMMEDIATE').close()
            store_items.ensure_raise(cat, **key, at_ms=1)
            if duplicate:
                # Model a corrupt catalogue by bypassing the replay check.
                store_items.write_raise(cat, **key, at_ms=2)

    @contextmanager
    def serving_writer(self):
        with closing(api_writer.StoreWriter(self.root, runtime_instance_id='join')) as writer:
            writer.start(mode='service', project_join=store_join.project_join)
            self.assertEqual(writer.wait_started().state, 'serving')
            yield writer

    def check_join(self, writer, project, expected):
        result = writer.join_project(project).wait(time.monotonic() + 60)
        self.assertEqual(result, expected)
        self.assertEqual(project in writer.served_projects(), expected.state == 'served')

    def _end_raise(self, key):
        with (store_backup.jobs_lock(self.root),
              closing(store_layout.open_catalogue(self.root)) as cat, cat):
            cat.execute('BEGIN IMMEDIATE').close()
            store_items.write_end(cat, raise_id=key, fields={}, at_ms=3)

    def _check_real_fence(self, writer):
        self.check_join(writer, P, api_writer.JoinOutcome('held', 'other', 'new_folder'))
        self.assertIn(P, writer._pass_fence)
        self.assertNotIn(P, writer._pass_jobs)
        self.assertNotIn(P, writer._bindings)

    def test_real_gate_sets_fence_and_job_reacquires(self):
        self.raise_hold(P)
        with self.serving_writer() as writer:
            self._check_real_fence(writer)
            self.assertIsNone(writer.hold_for_job(P, 'job-a').check())
            self.check_join(writer, Q, api_writer.JoinOutcome('served'))

    def test_real_gate_fences_again_until_the_raise_ends(self):
        self.raise_hold(P)
        with self.serving_writer() as writer:
            self._check_real_fence(writer)
            self.assertIsNone(writer.hold_for_job(P, 'job-a').check())
            self.assertIn(P, writer._pass_jobs)
        with self.serving_writer() as restarted:
            self._check_real_fence(restarted)
            self.assertFalse(restarted._pass_jobs)
        with closing(store_layout.open_catalogue(self.root)) as cat:
            key = store_items.lowest_unended_raise(cat, kind=NEW_FOLDER, project_id=P)
        self.assertIsNotNone(key)
        self._end_raise(key)
        with self.serving_writer() as released:
            self.check_join(released, P, api_writer.JoinOutcome('served'))
            self.assertNotIn(P, released._pass_fence)

    def test_report_hold_wins_and_sets_no_fence(self):
        self.raise_hold(P)
        with (store_backup.jobs_lock(self.root),
              closing(store_layout.open_catalogue(self.root)) as cat, cat):
            cat.execute('BEGIN IMMEDIATE').close()
            key = store_items.write_raise(cat, kind=REPORT, subject='store report',
                                          project_id=None, fields={}, at_ms=2)
        cause = f'report_unconfirmed:{key}'
        with self.serving_writer() as writer:
            self.check_join(writer, P, api_writer.JoinOutcome('held', 'other', cause))
            self.assertFalse(writer._pass_fence)
            with self.assertRaises(api_writer.PassHoldRefused) as exc:
                writer.hold_for_job(P, 'job-a')
            self.assertEqual(str(exc.exception), 'project_held_other:' + cause)
        self._end_raise(key)
        with self.serving_writer() as restarted:
            self._check_real_fence(restarted)

    def test_held_gate_blocks_join(self):
        self.raise_hold(Q)
        with self.serving_writer() as writer:
            self.check_join(writer, P, api_writer.JoinOutcome('served'))
            self.check_join(writer, Q, api_writer.JoinOutcome('held', 'other', 'new_folder'))
            self.assertIn(P, writer.served_projects())

    def test_held_gate_survives_seal_cleared(self):
        self.raise_hold(P)
        held = api_writer.JoinOutcome('held', 'other', 'new_folder')
        with self.serving_writer() as writer:
            self.check_join(writer, P, held)
            writer.seal_cleared(P, 'new_folder')
            self.flush(writer)
            self.check_join(writer, P, held)
        with self.serving_writer() as restarted:
            self.check_join(restarted, P, held)
            self.check_join(restarted, Q, api_writer.JoinOutcome('served'))

    def test_held_gate_duplicate_fault(self):
        self.raise_hold(P, duplicate=True)
        with self.serving_writer() as writer:
            self.check_join(writer, P, api_writer.JoinOutcome('not_served'))
            self.check_join(writer, Q, api_writer.JoinOutcome('served'))


class TestGuardedStoreJoin(ProjectWriterFixture):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'store'
        self.guard, birth = store_layout.IncumbentGuard._create_new(
            self.root, _INCUMBENT_STORE_ID, P)
        self.addCleanup(self.guard.close)
        idle, _ = self.guard.enroll_new(birth)
        owner = store_layout._IncumbentOwner(
            str(uuid4()), os.getpid(), _incumbent_birth(os.getpid()), _incumbent_boot(),
            'fixture-runtime', 'off')
        self.arm = self.guard.arm(idle, owner)
        _materialize_incumbent_store(self.root)

    module = TestStoreJoin.module

    def joined_writer(self, *, hooks=None):
        project_join = self.module().project_join
        self.join_entered = threading.Event()

        def run(port, project):
            self.join_entered.set()
            project_join(port, project)

        join = mock.Mock(side_effect=run)
        writer = api_writer.StoreWriter(self.root, runtime_instance_id='fixture-runtime', hooks=hooks)
        writer.bind_store_arm(self.guard, self.arm, lambda: False,
                              self.guard._admit_members(self.arm))
        self.addCleanup(writer.close)
        writer.start(mode='service', project_join=join)
        self.assertEqual(writer.wait_started().state, 'serving')
        return writer, join

    def outcome(self, writer):
        return writer.join_project(P).wait(time.monotonic() + 60)

    def cancel(self):
        with closing(store_layout.open_ledger(self.root, P)) as ledger:
            restore_cancel.cancel_all(ledger, P, 'job', 1)

    def test_restore_held_not_rejoined_by_seal_cleared(self):
        hooks = mock.Mock()
        writer, join = self.joined_writer(hooks=hooks)
        self.cancel()
        self.assertEqual(self.outcome(writer), api_writer.JoinOutcome('held', 'other', 'restore_held'))
        hooks.ledger_opened.assert_not_called()
        join.assert_not_called()
        writer.seal_cleared(P, 'restore_held')
        self.flush(writer)
        hooks.ledger_opened.assert_not_called()
        join.assert_not_called()
        self.assertEqual(self.outcome(writer), api_writer.JoinOutcome('held', 'other', 'restore_held'))
        with mock.patch.object(writer, '_open_guarded',
                               side_effect=store_layout.LayoutFault('member-changed')):
            writer.end_hold(P)
            self.assertNotEqual(self.outcome(writer).cause, 'restore_held')

    def test_end_hold_rejoin_runs_the_join(self):
        writer, join = self.joined_writer()
        self.cancel()
        self.assertEqual(self.outcome(writer), api_writer.JoinOutcome('held', 'other', 'restore_held'))
        join.assert_not_called()
        self.assertNotIn(P, writer._pass_fence)
        with closing(store_layout.open_ledger(self.root, P)) as ledger:
            records_seal.bind_existing_ledger(self, ledger)
            restore_cancel.release(ledger, P, 'operator', 2, surface='terminal')
        writer.end_hold(P, rejoin=True)
        self.assertTrue(self.join_entered.wait(60), "release did not start a join")
        join.assert_called_once()
        self.outcome(writer)
        self.assertNotIn(P, writer._pass_fence)


class TestRow11(unittest.TestCase):
    causes = ('folder_unusable', 'counter_unusable', 'high_water_unusable',
              'pointer_unset', 'ledger_chain_mismatch', 'pointer_damaged')

    @contextmanager
    def subcase(self):
        try:
            yield
        finally:
            self.doCleanups()

    def start(self, *, reservation=None, successor=False, missing_chain=False):
        fixture = ProjectWriterFixture()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.make_ledger(Q)
        self.root = fixture.root
        with closing(store_layout.open_ledger(self.root, Q)) as other:
            records_seal.bind_existing_ledger(fixture, other)
        conn = store_layout.open_ledger(self.root, P)
        fixture.addCleanup(conn.close)
        if missing_chain:
            with closing(sqlite3.connect(':memory:')) as earlier:
                conn.backup(earlier)
                records_seal.bind_existing_ledger(fixture, conn)
                earlier.backup(conn)
        else:
            records_seal.bind_existing_ledger(fixture, conn)
        self.chain = approval_seal.current_chain(P)
        if successor:
            conn.execute('BEGIN IMMEDIATE').close()
            approvals.mint_chain(conn, P, predecessor=(self.chain, 0), job_id=None)
            conn.commit()
        if reservation:
            payload = {'slip_id': 'missing'}
            if reservation == 'branch-bound':
                with conn:
                    conn.execute("INSERT INTO repositories VALUES ('repo', ?, 'repo')", (P,)).close()
                    conn.execute("INSERT INTO team_instances(id,project_id,name,level,opened_at,opened_by)"
                                 " VALUES ('team',?,'team','pair',1,'operator')", (P,)).close()
                    conn.execute("INSERT INTO seats(id,team_instance_id,role,state)"
                                 " VALUES ('seat','team','planner','vacant')").close()
                    conn.execute("INSERT INTO bundles(id,project_id,team_instance_id,name,opened_by_special)"
                                 " VALUES ('bundle',?,'team','work','operator')", (P,)).close()
                payload = dict(repository_id='repo', branch='work', seat_id='seat', bundle_id='bundle')
            conn.execute('BEGIN IMMEDIATE').close()
            self.number = approvals.record(conn, P, reservation, payload)
            conn.rollback()
            conn = records_seal.restart(fixture, conn)
            test_records_slips.attach_renderer(fixture, P, store_layout.ledger_path(self.root, P))
        self.conn = conn
        self.serving = threading.Event()
        hooks = mock.Mock()
        hooks.ledger_serving.side_effect = lambda project: self.serving.set() if project == P else None
        writer = api_writer.StoreWriter(self.root, runtime_instance_id='join', hooks=hooks)
        fixture.addCleanup(writer.close)
        self.submissions, self.results, self.refusals = [], [], []
        join = store_join.project_join

        def observe(port, project):
            if project != P:
                return join(port, project)
            submit = port.submit

            def record(job):
                self.submissions.append(job)
                result = submit(job)
                self.results.append(result)
                return result

            with mock.patch.object(port, 'submit', record):
                try:
                    join(port, project)
                except api_writer.WriterUnavailable as error:
                    self.refusals.append(error)
                    raise

        writer.start(mode='service', project_join=observe)
        self.assertEqual(writer.wait_started().state, 'serving')
        self.writer = writer

    def outcome(self, project=P):
        return self.writer.join_project(project).wait(time.monotonic() + 60)

    def held(self, kind, cause):
        self.assertEqual(self.outcome(), api_writer.JoinOutcome('held', kind, cause))
        self.assertEqual(self.writer._held[P], api_writer.Hold(kind, cause))
        self.assertNotIn(P, self.writer.served_projects())
        self.assertEqual(self.outcome(Q).state, 'served')

    def settlement(self, expected):
        events = approvals.events_after(self.conn, P, self.chain, 0)
        self.assertEqual([(e.number, e.kind) for e in events],
                         [(self.number, 'void')] if expected else [])
        with closing(self.conn.execute('SELECT subkind FROM lifecycle_outbox')) as rows:
            self.assertEqual(rows.fetchall(), [('settlement_undone',)] if expected else [])

    def test_join_holds_store_reverted_at_step_1(self):
        self.start(reservation='slip-issued')
        # A prior ledger image lacks the event already rendered by the seal.
        approval_seal._installed().renderer._raise(P, self.chain, self.number)
        self.assertGreater(approval_seal.rendered_through(P, self.chain),
                           approvals.highest_number(self.conn, P, self.chain))
        self.held('seal', 'ledger_chain_mismatch')
        self.assertEqual(self.submissions, [])

    def test_join_holds_counter_behind_as_chain_mismatch(self):
        self.start()
        with self.conn:
            approvals._write_event(self.conn, P, self.chain, 1, 'void', b'{}')
        self.assertEqual(approval_seal.counter_head(P, self.chain), 0)
        self.held('seal', 'ledger_chain_mismatch')
        self.assertTrue(approval_seal.is_broken(P, self.chain))

    def test_join_holds_chain_missing_as_chain_mismatch(self):
        self.start(missing_chain=True)
        self.assertEqual(approval_seal.current_chain(P), self.chain)
        with closing(self.conn.execute('SELECT count(*) FROM approval_chains')) as rows:
            self.assertEqual(rows.fetchone(), (0,))
        self.held('seal', 'ledger_chain_mismatch')

    def refused(self, reason):
        self.assertEqual(self.outcome().state, 'not_served')
        self.assertNotIn(P, self.writer._held)
        self.assertNotIn(P, self.writer.served_projects())
        error, = self.refusals
        self.assertEqual(error.reason, reason)
        self.assertEqual(self.outcome(Q).state, 'served')
        return error

    def test_join_commit_refused_ends_not_served(self):
        self.start(reservation='slip-issued')
        commit = approvals.commit

        def refuse_preflight(conn):
            # Forbid the MAX read in the real preflight, before SQL COMMIT.
            def authorize(action, table, column, db, trigger):
                if action == sqlite3.SQLITE_READ and table == 'authority_events':
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            conn.set_authorizer(authorize)
            try:
                return commit(conn)
            finally:
                conn.set_authorizer(None)

        with mock.patch.object(approvals, 'commit', refuse_preflight):
            error = self.refused('project_not_served')
        self.assertIsInstance(error.__cause__, approvals.CommitRefused)
        self.assertIsInstance(error.__cause__.__cause__, sqlite3.DatabaseError)
        self.settlement(False)

    def test_join_settlement_commit_unknown_ends_not_served(self):
        self.start(reservation='slip-issued')
        self.writer.bind_service_owner(None, SimpleNamespace(attempt=None, admission_closed=False))
        commit = approvals.commit

        def deferred_failure(conn):
            conn.execute('CREATE TEMP TABLE parent(id INTEGER PRIMARY KEY)').close()
            conn.execute('CREATE TEMP TABLE child(id INTEGER REFERENCES parent(id) '
                         'DEFERRABLE INITIALLY DEFERRED)').close()
            conn.execute('INSERT INTO child VALUES (42)').close()
            return commit(conn)

        with mock.patch.object(approvals, 'commit', deferred_failure):
            self.refused('commit_unknown')
        result, = self.results
        self.assertTrue(result.indeterminate)
        self.assertEqual(result.fault, 'commit_unknown')
        self.assertIsInstance(result.value, sqlite3.IntegrityError)
        self.assertEqual(result.value.sqlite_errorname, 'SQLITE_CONSTRAINT_FOREIGNKEY')

    def test_join_outcome_unknown_ends_not_served(self):
        # Injected: start settlement has no direct OutcomeUnknown raiser.
        self.start(reservation='slip-issued')
        fault = approvals.OutcomeUnknown('authority.outcome-unknown')
        with mock.patch.object(approvals, 'note_settlement', side_effect=fault):
            self.assertIs(self.refused('commit_unknown').__cause__, fault)

    def test_join_other_records_fault_ends_not_served(self):
        self.start(reservation='slip-issued')
        fault = approvals.RecordsFault('authority.settlement-chain')
        with mock.patch.object(approvals, 'note_settlement', side_effect=fault):
            self.assertIs(self.refused('project_not_served').__cause__, fault)

    def test_start_settlement_rolled_forward(self):
        self.start(reservation='branch-bound')
        self.assertEqual(self.outcome().state, 'served')
        result, = self.results
        self.assertEqual((result.commit, result.value), (True, 'rolled-forward'))
        with closing(self.conn.execute('SELECT branch, seat_id FROM branch_bindings')) as rows:
            self.assertEqual(rows.fetchall(), [('work', 'seat')])
        events = approvals.events_after(self.conn, P, self.chain, 0)
        self.assertEqual([(e.number, e.kind) for e in events], [(self.number, 'branch-bound')])
        with closing(self.conn.execute('SELECT subkind, occasion FROM lifecycle_outbox')) as rows:
            self.assertEqual(rows.fetchall(), [('settlement_finished', 'start')])

    def test_join_retries_after_drain_fails_before_rendering(self):
        self.start(reservation='slip-issued')
        outcomes = []
        settle = approvals.settle_open

        def observe(conn, project, chain):
            result = settle(conn, project, chain)
            if project == P:
                outcomes.append(result.outcome)
            return result

        fault = SealUnusable('folder_unusable', self.chain)
        with (mock.patch.object(approvals, 'settle_open', observe),
              mock.patch.object(approval_seal, 'drain', side_effect=[fault]) as drain):
            self.held('seal', fault.cause)
            self.settlement(True)
            self.assertEqual(approval_seal.rendered_through(P, self.chain), self.number - 1)
            self.writer.seal_cleared(P, fault.cause)
            self.assertTrue(self.serving.wait(60))
            self.assertEqual(self.outcome().state, 'served')
            self.assertEqual(outcomes, ['voided', 'nothing-open'])
            drain.assert_called_once_with(P, self.chain, through=self.number)
            self.settlement(True)

    def test_join_holds_unused_successor_chain(self):
        self.start(successor=True)
        before = approvals._current_chain(self.conn, P)
        self.held('seal', 'ledger_chain_mismatch')
        self.assertNotEqual(before, self.chain)
        self.assertEqual(approvals._current_chain(self.conn, P), before)
        self.assertEqual(approval_seal.current_chain(P), self.chain)

    def test_join_holds_for_every_seal_cause(self):
        for step in (1, 3):
            for cause in self.causes:
                with self.subTest(step=step, cause=cause), self.subcase():
                    self.start(reservation='slip-issued' if step == 3 else None)
                    fault = SealUnusable(cause, self.chain)
                    if step == 1:
                        current = approval_seal.current_chain

                        def read(project):
                            if project == P:
                                raise fault
                            return current(project)

                        with mock.patch.object(approval_seal, 'current_chain', read):
                            self.held('seal', cause)
                    else:
                        drain = approval_seal.drain

                        def fail_once(*args, **kwargs):
                            drain(*args, **kwargs)
                            raise fault

                        with mock.patch.object(approval_seal, 'drain', side_effect=fail_once) as called:
                            self.held('seal', cause)
                        called.assert_called_once_with(P, self.chain, through=self.number)
                        self.assertEqual(approval_seal.rendered_through(P, self.chain), self.number)
                        self.settlement(True)
                        self.writer.seal_cleared(P, cause)
                        self.assertTrue(self.serving.wait(60))
                        self.assertEqual(self.outcome().state, 'served')
        self.start(reservation='slip-issued')
        self.assertEqual(self.outcome().state, 'served')
        self.settlement(True)

    def test_seal_cleared_rejoins_from_step_1(self):
        join = store_join.project_join
        current = approval_seal.current_chain
        entries, reads = [], []

        def observe(port, project):
            if project == P:
                entries.append(threading.current_thread())
            return join(port, project)

        def read(project):
            if project == P:
                reads.append(len(entries))
                if len(reads) == 1:
                    raise SealUnusable('folder_unusable', self.chain)
            return current(project)

        # The writer retains the callback supplied at start.
        with mock.patch.object(store_join, 'project_join', observe):
            self.start()
        with (mock.patch.object(approval_seal, 'current_chain', read),
              mock.patch.object(api_writer.JoinPort, 'submit',
                                return_value=api_writer.JobOutcome(False, 'nothing-open')) as submit):
            self.held('seal', 'folder_unusable')
            self.assertEqual((len(entries), reads), (1, [1]))
            submit.reset_mock()
            self.writer.seal_cleared(P, 'folder_unusable')
            served = self.serving.wait(60)
            self.assertEqual((len(entries), served), (2, True))
            self.assertIn(2, reads)
            self.assertNotIn(self.writer._worker, entries)
            submit.assert_called_once()

    def test_seal_cleared_rejoin_serves(self):
        self.start(reservation='slip-issued')
        with mock.patch.object(approval_seal, 'current_chain', return_value=None):
            self.assertEqual(self.outcome(), api_writer.JoinOutcome('held', 'seal', 'pointer_unset'))
        self.writer.seal_cleared(P, 'pointer_unset')
        self.assertTrue(self.serving.wait(60))
        self.assertEqual(self.outcome().state, 'served')
        self.settlement(True)

    def test_join_holds_on_settlement_question(self):
        with self.subcase():
            self.start(reservation='slip-revoked')
            self.held('other', 'reservation_unresolved')
            self.assertIsNotNone(self.writer.read_catalogue(
                lambda cat: store_items.open_question(cat, P, self.chain)))
            self.settlement(False)
            routes = self.writer.read_catalogue(store_layout.project_routes)
            rows = api_platform.service_projects(routes, [], *self.writer.project_view())
            state = SimpleNamespace(state='running', lines=[], offline_routes=None, store_state='serving',
                                    projects=[lifecycle_state.ProjectLine(**row) for row in rows])
            self.assertIn(f'Project project-{P} is held: an approval change from before the engine last '
                          "stopped could not be settled, so the project is not served. "
                          f"To answer v3's question about it, run adt store resolve-reservation --project project-{P}.",
                          list(lifecycle_cli._status_lines(state, self.root)))
        self.start(reservation='slip-issued')
        self.assertEqual(self.outcome().state, 'served')
        self.settlement(True)


class TestServingJoin(unittest.TestCase):
    def setUp(self):
        fixture = self.fixture = test_api_service.ApiServiceTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.root = fixture.root
        self.assertEqual(fixture._second_routed_project()[0], Q)
        for project in (P, Q):
            with closing(store_layout.open_ledger(self.root, project)) as conn:
                records_seal.bind_existing_ledger(fixture, conn)
        with closing(store_layout.open_catalogue(self.root)) as cat, cat:
            store_layout.record_stop(cat, 'project', Q, 'operator')
        self.hooks = mock.Mock()
        self.ready = threading.Event()
        self.hooks.ledger_serving.side_effect = lambda project: self.ready.set() if project == P else None

    def restore(self):
        from relay_engine import submit
        with closing(store_layout.open_ledger(self.root, P)) as conn:
            job = submit.new_uuid7(1700000000000)
            restore_cancel.cancel_all(conn, P, job, 4)
        return job

    def start(self):
        fixture = self.fixture
        service = fixture.m.ApiService(str(self.root), clock=lambda: next(fixture.tick),
                                       admission=fixture.admitted.receipt, writer_hooks=self.hooks,
                                       project_join=store_join.project_join)
        fixture.addCleanup(service.stop)
        original = api_writer.StoreWriter.join_project
        tickets = {}

        def capture(writer, project):
            tickets[project] = original(writer, project)
            return tickets[project]

        with mock.patch.object(api_writer.StoreWriter, 'join_project', autospec=True,
                               side_effect=capture) as joins:
            fixture.start(service)
            writer = service.writer
            self.assertEqual(joins.call_args_list.count(mock.call(writer, P)), 1)
            initial = service._join_tickets[Q]
            self.assertNotEqual(initial.wait(time.monotonic() + 60).state, 'served')
            self.assertNotIn(Q, writer.served_projects())
            self.assertEqual(writer.request_project_start(Q, 'operator'), 'started')
            self.assertIsNot(tickets[Q], initial)
        return writer, service._join_tickets[P], tickets[Q]

    def assert_start(self, expected):
        writer, first, requested = self.start()
        self.assertEqual(first.wait(time.monotonic() + 60), expected)
        self.assertEqual(P in writer.served_projects(), expected.state == 'served')
        # A failure on Q must not mask the terminal release witness on P.
        with self.subTest(requested_project=Q):
            self.assertEqual(requested.wait(time.monotonic() + 60).state, 'served')
            self.assertIn(Q, writer.served_projects())
        return writer

    def test_serving_start_holds_restored_project(self):
        # Model the installed ledger after the moves but before restore-done.
        job = self.restore()
        backup = str(self.root.parent / 'backup')
        folder = store_steps.recovery_dir(self.root, job)
        with closing(store_steps.open_journal(folder, create=True)) as journal:
            journal.checkpoint('restore-start', dict(job_id=job, backup=backup))
            journal.checkpoint('restore-swap', [str(store_layout.ledger_path(self.root, P).relative_to(self.root))])
            journal.checkpoint('restore-swapped', True)
        self.assertEqual(store_backup.unfinished_restore(self.root),
                         store_backup.UnfinishedRestore(job, backup))
        with closing(store_layout.open_ledger(self.root, P)) as conn:
            self.assertEqual(restore_cancel.held(conn, P).job_id, job)
        self.assert_start(api_writer.JoinOutcome('held', 'other', 'restore_held'))
        self.assertNotIn(
            mock.call(P), self.hooks.ledger_opened.call_args_list)

    def test_serving_start_holds_unconfirmed_report_project(self):
        with closing(store_layout.open_catalogue(self.root)) as cat, cat:
            first = store_items.write_raise(cat, kind=REPORT, subject='one', project_id=P,
                                            fields={}, at_ms=1)
            store_items.write_raise(cat, kind=REPORT, subject='two', project_id=P, fields={}, at_ms=2)
        self.assert_start(api_writer.JoinOutcome('held', 'other', f'report_unconfirmed:{first}'))

    def test_serving_start_serves_unheld_project(self):
        self.assert_start(api_writer.JoinOutcome('served'))
        self.hooks.ledger_serving.assert_any_call(P)

    def test_end_hold_command_releases_and_serves(self):
        from relay_engine import adt_cli, operator_terminal
        from relay_engine.authority_cli import authority_group

        self.restore()
        writer = self.assert_start(api_writer.JoinOutcome('held', 'other', 'restore_held'))
        launcher = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'adt'))

        def confirm(client, purpose, args, *, act_line):
            return launcher['confirm_with_service'](
                client, purpose, args, act_line=act_line, prove=lambda *_: b'fixture-signature',
                show=lambda _: None)

        with (mock.patch.object(store_layout, 'production_root', return_value=self.root),
              mock.patch.object(operator_terminal, '_verify_signature', return_value=None),
              redirect_stdout(StringIO())):
            status = adt_cli.main(['authority', 'end-hold', P], groups=(authority_group(confirm),))
        self.assertEqual(status, 0)
        self.assertTrue(self.ready.wait(60))
        self.assertEqual(writer.join_project(P).wait(time.monotonic() + 60).state, 'served')

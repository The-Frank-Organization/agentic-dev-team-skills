"""Live new-folder pass boundaries, with the actual ledger and approval seal."""
from contextlib import ExitStack, closing, contextmanager
import errno
import hashlib
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

import relay_engine.store_rechain as store_rechain
from relay_engine import (approval_seal, approvals, restore_cancel, seal_renderer, store_backup,
                          store_bind, store_items, store_layout, store_steps, submit)
from relay_engine.tests.test_api_writer import P
from relay_engine.tests.test_store_lifecycle import _INCUMBENT_STORE_ID


_DEFAULT = object()


class WriterHoldLost(Exception):
    def __init__(self, project_id, job_id, cause):
        super().__init__(project_id, job_id, cause)
        self.project_id = project_id
        self.job_id = job_id
        self.cause = cause


class _WriterHold:
    def __init__(self, project_id, job_id, *, lose_at=None, cause=None):
        self.project_id = project_id
        self.job_id = job_id
        self.lose_at = lose_at
        self.cause = cause
        self.checks = 0

    def check(self):
        self.checks += 1
        if self.checks == self.lose_at:
            raise WriterHoldLost(self.project_id, self.job_id, self.cause)


class TestNewFolderPass(unittest.TestCase):
    NEXT = 'b3ef1727-4085-75f9-bc53-ee09cd91d934'
    HOLD = 'project_held_new_folder'
    REPORT = 'report_awaiting_confirmation'

    JOB = '2255155b-5ae4-780d-8e71-f5dbc9d15b98'
    OTHER = 'b3ef1727-4085-45f9-bc53-ee09cd91d934'

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root = self.base / 'store'
        incumbent, _ = store_layout.IncumbentGuard._create_new(self.root, _INCUMBENT_STORE_ID, P)
        self.addCleanup(incumbent.close)
        self.incumbent = incumbent
        self.guard = store_bind.StoreGuard.of(incumbent)
        with closing(store_layout.open_catalogue(self.root)) as catalogue, catalogue:
            store_layout.reserve_project(catalogue, P, 'Example', 1)
            store_layout.activate_project(catalogue, P)
        self.store = store_layout.read_store_id(self.root)
        self.path = store_layout.ledger_path(self.root, P)
        self.seal_path = self.base / 'seal'
        self.runtime_id = submit.new_uuid7(10)
        self.seal = self.new_seal()
        self.fixture_seal = self.enterContext(ExitStack())
        self.fixture_seal.enter_context(approval_seal.install(self.seal))
        with closing(store_layout.open_ledger(self.root, P, create=True)) as conn, conn:
            conn.execute("INSERT INTO projects (id,name,created_at) VALUES (?, 'Example', 1)",
                         (P,)).close()
            self.prior = approvals.mint_chain(conn, P, predecessor=None, job_id=None)
        self.job_path = store_steps.recovery_dir(self.root, self.JOB)
        with closing(store_steps.open_journal(self.job_path, create=True)) as journal:
            journal.checkpoint('new-folder-authorized', {
                'project_id': P, 'store_id': self.store, 'job_id': self.JOB,
            })

    def new_seal(self):
        return approval_seal.SealService(
            self.seal_path, runtime_instance_id=self.runtime_id, clock_ms=lambda: 10,
            report=lambda _: None)

    def run_pass(self, *, now_ms=17, job=None, service=None, writer_hold=_DEFAULT):
        job = self.JOB if job is None else job
        if writer_hold is _DEFAULT:
            writer_hold = _WriterHold(P, job)
        self.fixture_seal.close()
        try:
            with approval_seal.install(self.new_seal() if service is None else service):
                return store_rechain.new_folder_pass(
                    self.guard, self.root, P, job, now_ms=now_ms, writer_hold=writer_hold)
        finally:
            self.fixture_seal.enter_context(approval_seal.install(self.seal))

    @property
    def folder(self):
        return self.seal_path / 'projects' / P

    def bind_prior(self, path=None, chain=None):
        fd = os.open(self.path if path is None else path, os.O_RDONLY)
        try:
            approval_seal.set_current(P, self.prior if chain is None else chain,
                                      ledger_fd=fd, expected=None, bind='first')
        finally:
            os.close(fd)

    def reserve(self):
        return approval_seal.reserve(
            P, self.prior, kind='slip-revoked', subject='sample slip', payload=b'{}',
            transaction=1, declared_kinds=('slip-revoked',))

    def state(self, path=None):
        with closing(sqlite3.connect(self.path if path is None else path)) as conn:
            row = restore_cancel.row_of(conn, P)
            minted = [chain for chain, in conn.execute(
                'SELECT chain_id FROM approval_chains WHERE project_id=? AND settle_job_id=?',
                (P, self.JOB))]
        return row, minted

    def journal_record(self, step):
        with closing(store_steps.open_journal(self.job_path)) as journal:
            return store_bind._journal_step(journal, step, P)

    def assert_cut_and_mint(self, report, *, time=17):
        row, chains = self.state()
        self.assertEqual(len(chains), 1)
        chain, = chains
        self.assertEqual(report.chain_id, chain)
        self.assertEqual((row.job_id, row.held_at), (self.JOB, time))
        with closing(sqlite3.connect(self.path)) as conn:
            start, = approvals.events_after(conn, P, chain, -1)
        self.assertEqual(start.payload, {
            'predecessor': {'chain_id': self.prior, 'm': 0},
            'restore_cancel': {'job_id': self.JOB, 'cut_handle': row.cut_handle,
                               'held_at': time},
        })
        self.assertEqual(approval_seal.current_chain(P), chain)
        cut = self.journal_record('live-cut')
        mint = self.journal_record('live-mint')
        self.assertLess(cut[0], mint[0])
        self.assertIsNotNone(cut[3])
        self.assertEqual(mint[3], {'chain': chain})
        return chain

    def test_every_restore_mint_attests_its_cut_absent(self):
        self.assertEqual(approval_seal.folder_state(P), 'absent')
        with mock.patch.object(approvals, 'void_own_open',
                               side_effect=AssertionError('absent folder must not void')):
            report = self.run_pass()
        self.assert_cut_and_mint(report)
        self.assertIn('new or empty', '\n'.join(report.lines()))

    def test_every_restore_mint_attests_its_cut_counter_unusable(self):
        self.bind_prior()
        self.reserve()
        (self.folder / (self.prior + '.counter')).unlink()
        with mock.patch.object(approvals, 'void_own_open',
                               side_effect=AssertionError('lost counter must not void')):
            report = self.run_pass()
        self.assert_cut_and_mint(report)
        self.assertIn('lost or damaged its counters', '\n'.join(report.lines()))
        self.assertNotIn('sample slip', '\n'.join(report.lines()))

    def test_every_restore_mint_attests_its_cut_high_water_unusable(self):
        self.bind_prior()
        self.reserve()
        (self.folder / (self.prior + '.high-water')).unlink()
        with mock.patch.object(approvals, 'void_own_open',
                               side_effect=AssertionError('lost high-water must not void')):
            report = self.run_pass()
        self.assert_cut_and_mint(report)
        lines = '\n'.join(report.lines())
        self.assertIn('lost or damaged its record of what was written', lines)
        self.assertIn('sample slip', lines)
        self.assertIn('not in effect', lines)

    def test_every_restore_mint_attests_its_cut_unset_no_listed_ledger_chain(self):
        self.bind_prior(chain=self.OTHER)
        approval_seal.clear_current(P, expected=self.OTHER)
        with mock.patch.object(approval_seal, 'ledger_matches',
                               side_effect=AssertionError('there is no listed ledger chain')), \
             mock.patch.object(approvals, 'void_own_open',
                               side_effect=AssertionError('unset pointer must not void')):
            report = self.run_pass()
        self.assert_cut_and_mint(report)
        self.assertIn('named no current history, so v3 cannot tell', '\n'.join(report.lines()))

    def test_every_restore_mint_attests_its_cut_unset_listing_chain(self):
        self.bind_prior()
        self.reserve()
        approval_seal.clear_current(P, expected=self.prior)
        with mock.patch.object(approval_seal, 'ledger_matches',
                               wraps=approval_seal.ledger_matches) as compare, \
             mock.patch.object(approval_seal, 'rendered_through',
                               wraps=approval_seal.rendered_through) as high_water, \
             mock.patch.object(approvals, 'check_current',
                               side_effect=AssertionError('no current pointer')), \
             mock.patch.object(approvals, 'void_own_open',
                               side_effect=AssertionError('unset pointer must not void')):
            report = self.run_pass()
        self.assertGreaterEqual(compare.call_count, 2)
        self.assertGreaterEqual(high_water.call_count, 2)
        self.assert_cut_and_mint(report)
        lines = '\n'.join(report.lines())
        self.assertIn('checked the newest history it holds', lines)
        self.assertIn('sample slip', lines)

    def test_pass_needs_the_guard(self):
        self.incumbent.close()
        with mock.patch.object(store_bind, 'witness',
                               side_effect=AssertionError('witness ran before guard check')):
            with self.assertRaises(store_bind.GuardLost):
                self.run_pass()
        self.assertEqual(self.state(), (None, []))
        self.assertIsNone(self.journal_record('live-cut'))

    def test_pass_needs_the_guard_after_pointer_receipt(self):
        write_report = store_rechain._make_report

        def release(*args):
            self.assertIsNotNone(self.journal_record('pass-pointer')[3])
            self.incumbent.close()
            return write_report(*args)

        with mock.patch.object(store_rechain, '_make_report', side_effect=release):
            with self.assertRaises(store_bind.GuardLost):
                self.run_pass()
        self.assertFalse((self.job_path / 'new-folder-report.txt').exists())
        self.assertIsNone(self.journal_record('pass-last'))

    def test_pass_needs_the_guard_before_pass_last_intent(self):
        report = self.job_path / 'new-folder-report.txt'
        sync = store_steps._sync_dir

        def release_after_report(path):
            sync(path)
            if path == self.job_path and report.exists():
                self.assertIsNone(self.journal_record('pass-last'))
                self.incumbent.close()

        with mock.patch.object(store_steps, '_sync_dir', side_effect=release_after_report):
            with self.assertRaises(store_bind.GuardLost):
                self.run_pass()
        self.assertTrue(report.is_file())
        self.assertIsNone(self.journal_record('pass-last'))

    def test_pass_needs_the_guard_before_pass_last_receipt(self):
        report = self.job_path / 'new-folder-report.txt'
        intent = store_steps.Journal.intent

        def release_after_intent(journal, step, *args):
            ident = intent(journal, step, *args)
            if step == 'pass-last':
                self.assertTrue(report.is_file())
                self.incumbent.close()
            return ident

        with mock.patch.object(store_steps.Journal, 'intent', autospec=True,
                               side_effect=release_after_intent):
            with self.assertRaises(store_bind.GuardLost):
                self.run_pass()
        self.assertTrue(report.is_file())
        self.assertIsNone(self.journal_record('pass-last')[3])

    def test_pass_needs_the_guard_before_pointer_receipt(self):
        after_write = store_bind.BoundLedger.after_write

        def release_after_pointer(bound):
            after_write(bound)
            pointer = self.journal_record('pass-pointer')
            if pointer is not None:
                self.assertEqual(approval_seal.current_chain(P), pointer[2]['chain'])
                self.incumbent.close()

        with mock.patch.object(store_bind.BoundLedger, 'after_write', autospec=True,
                               side_effect=release_after_pointer):
            with self.assertRaises(store_bind.GuardLost):
                self.run_pass()
        self.assertIsNone(self.journal_record('pass-pointer')[3])
        self.assertIsNone(self.journal_record('pass-last'))
        self.assertFalse((self.job_path / 'new-folder-report.txt').exists())

    def test_pass_ledger_open_failure_parks_and_resumes(self):
        open_ledger = store_bind._open

        def temporary(path):
            if self.journal_record('live-cut') is not None:
                raise OSError(errno.EMFILE, 'test file-limit fault', path)
            return open_ledger(path)

        with mock.patch.object(store_bind, '_open', side_effect=temporary):
            with self.assertRaises(OSError) as failure:
                self.run_pass()
        self.assertEqual(failure.exception.errno, errno.EMFILE)
        cut = self.journal_record('live-cut')
        self.assertIsNotNone(cut[3])
        self.assertIsNotNone(self.journal_record('new-folder-pass'))
        self.assertIsNone(self.journal_record('pass-refused'))
        self.assertEqual(self.state()[1], [])
        self.assert_cut_and_mint(self.run_pass(now_ms=22))
        self.assertEqual(self.journal_record('live-cut'), cut)

    def test_pass_drift_after_cut(self):
        old = self.path.with_name('recorded.sqlite3')
        replacement = self.base / 'replacement'
        with closing(sqlite3.connect(self.path)) as source, \
             closing(sqlite3.connect(replacement)) as target:
            source.backup(target)
        bound_ledger = store_bind.bound_ledger

        @contextmanager
        def drift(*args, **kwargs):
            with bound_ledger(*args, **kwargs) as bound:
                yield bound
            cut = self.journal_record('live-cut')
            if cut is not None and cut[3] is not None and not old.exists():
                # Swap after the cut's SQLite handle has been closed, so the
                # replacement is not accidentally opened with the old WAL.
                self.path.rename(old)
                replacement.rename(self.path)

        with mock.patch.object(store_bind, 'bound_ledger', side_effect=drift):
            with self.assertRaisesRegex(Exception, 'authority.store-reverted'):
                self.run_pass()
        self.assertEqual(self.state(), (None, []))
        row, chains = self.state(old)
        self.assertEqual(row.job_id, self.JOB)
        self.assertEqual(chains, [])
        self.assertIsNotNone(self.journal_record('live-cut')[3])
        self.assertIsNone(self.journal_record('live-mint'))
        self.assertEqual(approval_seal.folder_state(P), 'absent')

    def test_pass_precheck_refusal_writes_no_cut(self):
        other = self.base / 'different'
        other.touch()
        self.bind_prior(path=other)
        approval_seal.clear_current(P, expected=self.prior)
        with self.assertRaisesRegex(Exception, 'authority.store-reverted'):
            self.run_pass()
        self.assertEqual(self.state(), (None, []))
        self.assertIsNone(self.journal_record('live-cut'))
        self.assertIsNone(self.journal_record('live-mint'))

    def test_resume_between_cut_and_mint(self):
        with mock.patch.object(store_bind, 'mint_intent', side_effect=OSError('interruption')):
            with self.assertRaisesRegex(OSError, 'interruption'):
                self.run_pass()
        cut_before = self.journal_record('live-cut')
        self.assertIsNotNone(cut_before[3])
        self.assertEqual(self.state()[1], [])
        with mock.patch.object(restore_cancel, 'cancel_all',
                               side_effect=AssertionError('a durable cut needs no repeat')):
            report = self.run_pass(now_ms=21)
        self.assert_cut_and_mint(report)
        self.assertEqual(self.journal_record('live-cut'), cut_before)

    def test_pass_folder_unreadable_parks(self):
        folder_state = approval_seal.folder_state
        for drift in (False, True):
            with self.subTest(fault_after_cut=drift):
                def unreadable(*args):
                    if not drift or self.state()[0] is not None:
                        return 'unreadable'
                    return folder_state(*args)

                with mock.patch.object(approval_seal, 'folder_state', side_effect=unreadable):
                    with self.assertRaises(approval_seal.SealUnusable) as failure:
                        self.run_pass()
                self.assertEqual(failure.exception.cause, 'folder_unusable')
                self.assertIsNotNone(self.journal_record('new-folder-pass'))
                self.assertEqual(self.state()[0] is not None, drift)
                self.assertEqual(self.state()[1], [])
                self.assertIsNone(self.journal_record('pass-last'))
        self.assert_cut_and_mint(self.run_pass(now_ms=25))

    def test_resume_after_cut_commit_before_receipt(self):
        receipt = store_steps.Journal.receipt

        def interrupt(journal, ident, observed):
            if 'cut_handle' in observed:
                raise OSError('interruption')
            return receipt(journal, ident, observed)

        with mock.patch.object(store_steps.Journal, 'receipt', interrupt):
            with self.assertRaisesRegex(OSError, 'interruption'):
                self.run_pass()
        self.assertIsNone(self.journal_record('live-cut')[3])
        self.assertEqual(self.state()[0].held_at, 17)
        reporting = []

        def track(*args):
            result = cancel(*args)
            reporting.append(result.already)
            return result

        cancel = restore_cancel.cancel_all
        with mock.patch.object(restore_cancel, 'cancel_all', side_effect=track):
            report = self.run_pass(now_ms=25)
        self.assertEqual(reporting, [True])
        self.assert_cut_and_mint(report)

    def test_pass_restart_row_7_when_minted_at_pointer_before_value(self):
        with mock.patch.object(approval_seal, 'set_current', side_effect=OSError('interruption')):
            with self.assertRaisesRegex(OSError, 'interruption'):
                self.run_pass()
        self.assertEqual(approval_seal.folder_state(P), 'absent')
        row, chains = self.state()
        self.assertIsNotNone(row)
        self.assertEqual(len(chains), 1)
        with mock.patch.object(store_bind, 'stage_mint',
                               side_effect=AssertionError('mint repeated')), \
             mock.patch.object(approval_seal, 'folder_state', return_value='unreadable') as state, \
             mock.patch.object(approval_seal, 'set_current',
                               wraps=approval_seal.set_current) as set_current:
            report = self.run_pass(now_ms=22)
        state.assert_not_called()
        self.assertEqual(set_current.call_count, 1)
        self.assert_cut_and_mint(report)

    def test_pass_restart_row_7a_when_pointer_already_at_after_value(self):
        receipt = store_steps.Journal.receipt

        def interrupt(journal, ident, observed):
            pointer = store_bind._journal_step(journal, 'pass-pointer', P)
            if pointer is not None and pointer[0] == ident:
                raise OSError('interruption')
            return receipt(journal, ident, observed)

        with mock.patch.object(store_steps.Journal, 'receipt', interrupt):
            with self.assertRaisesRegex(OSError, 'interruption'):
                self.run_pass()
        _, chains = self.state()
        self.assertEqual([approval_seal.current_chain(P)], chains)
        self.assertIsNone(self.journal_record('pass-pointer')[3])
        with mock.patch.object(approval_seal, 'set_current',
                               side_effect=AssertionError('pointer already at after value')), \
             mock.patch.object(approval_seal, 'folder_state', return_value='absent') as state, \
             mock.patch.object(store_bind, 'stage_mint',
                               side_effect=AssertionError('mint repeated')):
            report = self.run_pass(now_ms=22)
        state.assert_not_called()
        self.assertIsNotNone(self.journal_record('pass-pointer')[3])
        self.assertIsNotNone(self.journal_record('pass-last')[3])
        self.assert_cut_and_mint(report)

    def test_pass_restart_row_7_remembers_whole_folder_loss_through_partial_rebind(self):
        self.bind_prior()
        (self.folder / (self.prior + '.counter')).unlink()
        with mock.patch.object(approval_seal, 'set_current', side_effect=OSError('pause pointer')):
            with self.assertRaisesRegex(OSError, 'pause pointer'):
                self.run_pass()
        minted, = self.state()[1]
        self.assertEqual(self.journal_record('pass-pointer')[1], {'chain': self.prior})
        self.folder.rename(self.base / 'lost-folder')

        with mock.patch.object(approval_seal.SealService, '_write_pointer',
                               side_effect=OSError('pause after link')):
            with self.assertRaises(approval_seal.SealUnusable):
                self.run_pass()
        self.assertEqual(approval_seal.folder_state(P), 'present')
        self.assertIsNone(approval_seal.current_chain(P))
        self.assertEqual(approval_seal.counter_head(P, minted), 0)
        with mock.patch.object(approval_seal, 'folder_state', return_value='unreadable') as state:
            report = self.run_pass()
        state.assert_not_called()
        self.assertEqual(self.assert_cut_and_mint(report), minted)

    def test_pass_refusal_after_cut_keeps_cut(self):
        # Readers and later restarts must never see the aborted step-2 chain.
        stage = store_bind.stage_mint

        def refuse_after_stage(conn, intent):
            stage(conn, intent)
            raise OSError('step two write fault')

        with mock.patch.object(store_bind, 'stage_mint', side_effect=refuse_after_stage):
            with self.assertRaisesRegex(OSError, 'step two write fault'):
                self.run_pass()
        row, chains = self.state()
        self.assertEqual(row.job_id, self.JOB)
        self.assertIsNone(row.released_at)
        self.assertEqual(chains, [])
        self.assertIsNotNone(self.journal_record('live-cut')[3])
        self.assertIsNone(self.journal_record('live-mint')[3])
        self.assertIsNone(self.journal_record('pass-pointer'))

    def test_pass_store_reverted_is_not_b_high_water(self):
        self.bind_prior()
        approval_seal.clear_current(P, expected=self.prior)
        with mock.patch.object(approval_seal, 'rendered_through', return_value=1):
            with self.assertRaisesRegex(approvals.RecordsFault, 'authority.store-reverted'):
                self.run_pass()
        self.assertEqual(self.state(), (None, []))
        self.assertIsNone(self.journal_record('live-cut'))

    def test_pass_store_reverted_is_not_b_pointer_set(self):
        self.bind_prior()
        with mock.patch.object(approvals, 'check_current', wraps=approvals.check_current) as check, \
             mock.patch.object(approval_seal, 'rendered_through', return_value=1):
            with self.assertRaisesRegex(approvals.RecordsFault, 'authority.store-reverted'):
                self.run_pass()
        check.assert_called_once()
        self.assertEqual(self.state(), (None, []))
        self.assertIsNone(self.journal_record('live-cut'))
        self.assertEqual(self.journal_record('pass-refused')[3]['record'], 'T13.c')

    def test_pass_store_reverted_is_not_b_pointer_set_identity_mismatch(self):
        other = self.base / 'different'
        other.touch()
        self.bind_prior(path=other)
        with mock.patch.object(approvals, 'check_current', wraps=approvals.check_current) as check:
            with self.assertRaisesRegex(approvals.RecordsFault, 'authority.store-reverted'):
                self.run_pass()
        check.assert_called_once()
        self.assertEqual(self.state(), (None, []))
        self.assertIsNone(self.journal_record('live-cut'))
        self.assertEqual(self.journal_record('pass-refused')[3]['record'], 'T13.c')

    @contextmanager
    def recording_after_cut(self):
        self.bind_prior()
        self.reserve()
        high_water = self.folder / (self.prior + '.high-water')
        saved_high_water = self.base / 'kept-high-water'
        high_water.rename(saved_high_water)
        cut = store_bind.cut

        def repair_after_cut(*args):
            handle = cut(*args)
            saved_high_water.rename(high_water)
            return handle

        with mock.patch.object(store_bind, 'cut', side_effect=repair_after_cut):
            yield

    def test_recording_pass_void_and_mint_publishes_on_first_run(self):
        service = self.new_seal()
        observed = []
        with self.recording_after_cut():
            cut = store_bind.cut

            def before_cut(*args):
                observed.append(service.renderer)
                return cut(*args)

            with mock.patch.object(store_bind, 'cut', side_effect=before_cut), \
                 mock.patch.object(service, 'attach_renderer', wraps=service.attach_renderer) as attach, \
                 mock.patch.object(seal_renderer.SealRenderer, 'stop', autospec=True,
                                   side_effect=seal_renderer.SealRenderer.stop) as stop:
                report = self.run_pass(service=service)
        self.assertIsInstance(service.renderer, seal_renderer.SealRenderer)
        self.assertEqual(observed, [service.renderer])
        attach.assert_called_once_with(service.renderer)
        stop.assert_called_once_with(service.renderer)
        self.assert_cut_and_mint(report)
        with closing(sqlite3.connect(self.path)) as conn:
            void, = approvals.events_after(conn, P, self.prior, 0)
            self.assertEqual((void.number, void.kind), (1, 'void'))
            self.assertEqual(conn.execute('SELECT count(*) FROM lifecycle_outbox').fetchone(), (1,))
        self.assertEqual(approval_seal.rendered_through(P, self.prior), 1)
        self.assertIsNotNone(self.journal_record('pass-last')[3])

    def test_pass_refuses_a_preattached_renderer_without_writing(self):
        service = self.new_seal()
        attached = seal_renderer.SealRenderer(
            service, store_root=self.root, open_reader=mock.Mock(),
            events_after=approvals.events_after, clock_ms=service.clock_ms,
            tick=lambda _seconds: False, wait=lambda event, seconds: event.wait(seconds),
            bound_s=5,
        )
        service.attach_renderer(attached)
        with self.recording_after_cut(), \
             mock.patch.object(attached, 'stop', wraps=attached.stop) as stopped:
            with self.assertRaisesRegex(RuntimeError, 'seal_renderer_already_attached'):
                self.run_pass(service=service)
            stopped.assert_not_called()
        self.assertIs(service.renderer, attached)
        attached.open_reader.assert_not_called()
        self.assertEqual(self.state(), (None, []))
        self.assertIsNone(self.journal_record('new-folder-pass'))
        self.assertIsNone(self.journal_record('pass-precheck'))
        self.assertIsNone(self.journal_record('live-cut'))
        self.assertFalse((self.job_path / 'new-folder-report.txt').exists())

    def test_recording_pass_refuses_remaining_open_number_and_rolls_back_void(self):
        service = self.new_seal()
        void = approvals.void_own_open

        def leave_open(conn, *args, **kwargs):
            renderer = service.renderer
            self.assertIsInstance(renderer, seal_renderer.SealRenderer)

            def stop_if_open():
                if any(g.state != 'closed' for g in renderer.generations(P)):
                    renderer.stop()

            self.addCleanup(stop_if_open)
            self.assertEqual(tuple(g.state for g in renderer.generations(P)), ('opened',))
            void(conn, *args, **kwargs)
            self.assertEqual([row.kind for row in approvals.events_after(conn, P, self.prior, 0)],
                             ['void'])
            approval_seal.reserve(P, self.prior, kind='slip-revoked', subject='remaining open',
                                  payload=b'{}', transaction=2, declared_kinds=('slip-revoked',))

        with self.recording_after_cut(), \
             mock.patch.object(approvals, 'void_own_open', side_effect=leave_open), \
             mock.patch.object(seal_renderer.SealRenderer, 'stop', autospec=True,
                               side_effect=seal_renderer.SealRenderer.stop) as stopped:
            with self.assertRaisesRegex(approvals.RecordsFault, 'authority.reservation-unresolved'):
                self.run_pass(service=service)
        stopped.assert_called_once_with(service.renderer)
        self.assertEqual(tuple(g.state for g in service.renderer.generations(P)), ('closed',))
        self.assertEqual(self.state()[0].job_id, self.JOB)
        self.assertEqual(self.state()[1], [])
        self.assertIsNotNone(self.journal_record('live-cut')[3])
        self.assertIsNone(self.journal_record('live-mint')[3])
        self.assertIsNone(self.journal_record('pass-last'))
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(approvals.events_after(conn, P, self.prior, 0), ())
            self.assertEqual(conn.execute('SELECT count(*) FROM lifecycle_outbox').fetchone(), (0,))

    def test_pass_rollback_keeps_neither_own_void_nor_settlement(self):
        self.bind_prior()
        self.reserve()
        high_water = self.folder / (self.prior + '.high-water')
        saved_high_water = self.base / 'kept-high-water'
        high_water.rename(saved_high_water)
        cut, stage = store_bind.cut, store_bind.stage_mint

        def repair_after_cut(*args):
            result = cut(*args)
            saved_high_water.rename(high_water)
            return result

        def refuse_after_void(conn, intent):
            self.assertEqual([row.kind for row in approvals.events_after(conn, P, self.prior, 0)],
                             ['void'])
            stage(conn, intent)
            raise OSError('mint write interrupted')

        with mock.patch.object(store_bind, 'cut', side_effect=repair_after_cut), \
             mock.patch.object(store_bind, 'stage_mint', side_effect=refuse_after_void):
            with self.assertRaisesRegex(OSError, 'mint write interrupted'):
                self.run_pass()
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(approvals.events_after(conn, P, self.prior, 0), ())
            self.assertEqual(conn.execute('SELECT count(*) FROM lifecycle_outbox').fetchone(), (0,))
        self.assertEqual(self.state()[0].job_id, self.JOB)
        self.assertEqual(self.state()[1], [])
        self.assertIsNone(self.journal_record('live-mint')[3])

    def test_end_hold_after_successor_mints(self):
        with mock.patch.object(store_bind, 'stage_mint',
                               side_effect=approvals.RecordsFault('authority.store-reverted')):
            with self.assertRaisesRegex(approvals.RecordsFault, 'authority.store-reverted'):
                self.run_pass()
        self.assertEqual(self.state()[0].job_id, self.JOB)
        self.assertEqual(self.state()[1], [])
        with closing(store_layout.open_ledger(self.root, P)) as conn:
            with self.assertRaises((approval_seal.SealUnusable, approvals.RecordsFault)):
                restore_cancel.release(conn, P, 'operator', 19, surface='terminal')
        self.assertEqual(self.state()[0].job_id, self.JOB)
        successor = 'b3ef1727-4085-75f9-bc53-ee09cd91d934'
        job = store_steps.recovery_dir(self.root, successor)
        with closing(store_steps.open_journal(job, create=True)) as journal:
            journal.checkpoint('new-folder-authorized', {
                'project_id': P, 'store_id': self.store, 'job_id': successor,
            })
        report = self.run_pass(job=successor, now_ms=21)
        with closing(store_layout.open_ledger(self.root, P)) as conn:
            self.assertEqual(restore_cancel.row_of(conn, P).job_id, successor)
            restore_cancel.release(conn, P, 'operator', 22, surface='terminal')
            release, = approvals.events_after(conn, P, report.chain_id, 0)
            self.assertEqual(release.kind, 'restore-released')
            self.assertEqual(release.payload['job_id'], successor)
            self.assertEqual(restore_cancel.row_of(conn, P).released_at, 22)
        self.assertEqual(self.run_pass(job=successor, now_ms=25), report)

    def test_resume_between_mint_commit_and_receipt(self):
        with mock.patch.object(store_bind, 'publish_mint', side_effect=OSError('interruption')):
            with self.assertRaisesRegex(OSError, 'interruption'):
                self.run_pass()
        self.assertEqual(len(self.state()[1]), 1)
        self.assertIsNone(self.journal_record('live-mint')[3])
        with mock.patch.object(store_bind, 'stage_mint',
                               side_effect=AssertionError('mint repeated')):
            report = self.run_pass(now_ms=24)
        self.assert_cut_and_mint(report)

    def test_retake_only_over_unreserved_chain(self):
        def interrupt(*args):
            raise OSError('after pointer receipt')

        with mock.patch.object(store_rechain, '_make_report', side_effect=interrupt):
            with self.assertRaisesRegex(OSError, 'after pointer receipt'):
                self.run_pass()
        _, chains = self.state()
        new, = chains
        approval_seal.clear_current(P, expected=new)
        with mock.patch.object(store_rechain, '_make_report', side_effect=interrupt):
            with self.assertRaisesRegex(OSError, 'after pointer receipt'):
                self.run_pass()
        self.assertEqual(approval_seal.current_chain(P), new)
        approval_seal.reserve(P, new, kind='slip-revoked', subject='open attempt', payload=b'{}',
                              transaction=1, declared_kinds=('slip-revoked',))
        approval_seal.clear_current(P, expected=new)
        with self.assertRaises(approval_seal.SealUnusable) as refused:
            self.run_pass()
        self.assertEqual(refused.exception.cause, 'counter_unusable')
        self.assertIsNone(approval_seal.current_chain(P))
        self.assertIsNone(self.journal_record('pass-last'))
        self.assertEqual(self.state()[1], [new])

    def test_no_new_folder_from_ordinary_call(self):
        with closing(store_steps.open_journal(self.job_path)) as journal:
            journal._conn.execute("DELETE FROM checkpoints").close()
        with mock.patch.object(store_bind, 'witness',
                               side_effect=AssertionError('no operator admission')):
            with self.assertRaisesRegex(store_rechain.PassRefused, 'new-folder-pass-not-authorized'):
                self.run_pass()
        self.assertEqual(self.state(), (None, []))
        self.assertIsNone(self.journal_record('new-folder-pass'))

    def item(self, kind, job=None):
        with closing(store_layout.open_catalogue(self.root)) as conn:
            return store_items.find_raise(conn, kind=kind, project_id=P, subject=job or self.JOB)

    def chain_record(self, step, chain):
        with closing(store_steps.open_journal(self.job_path)) as journal:
            return store_bind._journal_step(journal, step, [P, chain])

    def records(self):
        with closing(sqlite3.connect(self.job_path / 'job.sqlite3')) as conn:
            return list(conn.execute(
                'SELECT * FROM intents LEFT JOIN receipts ON intent_id=id ORDER BY id'))

    def pass_state(self):
        return store_rechain.pass_state(self.root, P, self.JOB)

    def reset_case(self):
        self.doCleanups()
        self.setUp()

    def assert_unpublished(self):
        self.assertIsNone(self.journal_record('live-mint')[3])
        self.assertIsNone(self.journal_record('pass-pointer'))
        self.assertFalse((self.job_path / 'new-folder-report.txt').exists())
        self.assertIsNone(self.journal_record('pass-last'))
        self.assertIsNone(self.item(self.REPORT))
        self.assertIsNone(self.item(self.HOLD).end_id)

    def drain_fault(self):
        return mock.patch.object(approval_seal, 'drain', side_effect=approval_seal.SealUnusable(
            'folder_unusable', self.prior))

    def park(self):
        with self.recording_after_cut(), self.drain_fault() as drain:
            with self.assertRaises(store_rechain.PassParked) as parked:
                self.run_pass()
        self.assertEqual(parked.exception.cause, 'folder_unusable')
        drain.assert_called_once_with(P, self.prior, through=1)
        self.assert_unpublished()
        row, (chain,) = self.state()
        self.assertEqual(row.job_id, self.JOB)
        self.assertEqual(self.journal_record('live-cut')[3], {'cut_handle': row.cut_handle})
        detail = self.chain_record('pass-mint-detail', chain)[2]
        self.assertIs(detail['recording'], True)
        self.assertEqual(detail['settle'], {'chain': self.prior, 'through': 1})
        self.assertIsNone(self.chain_record('pass-settled', chain))
        self.assertEqual(approval_seal.current_chain(P), self.prior)
        return chain

    def test_drain_fault_parks(self):
        self.park()
        self.assertTrue(issubclass(store_rechain.PassParked, store_rechain.PassRefused))
        with closing(sqlite3.connect(self.path)) as conn:
            void, = approvals.events_after(conn, P, self.prior, 0)
            self.assertEqual((void.number, void.kind), (1, 'void'))
            self.assertEqual(conn.execute('SELECT count(*) FROM lifecycle_outbox').fetchone(), (1,))

    def test_persistent_fault_parks_twice(self):
        self.park()
        original = self.records(), self.state()
        with self.drain_fault() as drain, mock.patch.object(store_bind, 'stage_mint') as mint:
            for now in (18, 19):
                with self.assertRaisesRegex(store_rechain.PassParked, 'folder_unusable'):
                    self.run_pass(now_ms=now)
                self.assertEqual((self.records(), self.state()), original)
                self.assert_unpublished()
            self.assertEqual(drain.call_args_list, [mock.call(P, self.prior, through=1)] * 2)
            mint.assert_not_called()

    def assert_settled(self, chain):
        settle = {'chain': self.prior, 'through': 1}
        record = self.chain_record('pass-settled', chain)
        self.assertEqual(record[2:], (settle, settle))
        return record[0]

    def test_one_shot_fault_clears(self):
        chain = self.park()
        with mock.patch.object(approval_seal, 'drain', wraps=approval_seal.drain) as drain:
            report = self.run_pass(now_ms=20)
        drain.assert_called_once_with(P, self.prior, through=1)
        self.assert_settled(chain)
        self.assertEqual(self.assert_cut_and_mint(report), chain)
        self.assertEqual(self.journal_record('pass-pointer')[3], {'chain': chain})
        self.assertEqual(self.journal_record('pass-last')[3], {'chain': chain})
        self.assertIsNone(self.item(self.REPORT).end_id)

    def test_first_run_settles_before_publish(self):
        publish = store_bind.publish_mint

        def check(journal, bound, mint, chain):
            self.assert_settled(chain)
            self.assertIsNone(self.journal_record('live-mint')[3])
            return publish(journal, bound, mint, chain)

        with self.recording_after_cut(), mock.patch.object(
                store_bind, 'publish_mint', side_effect=check) as observed:
            self.assert_cut_and_mint(self.run_pass())
        observed.assert_called_once()

    @contextmanager
    def crash_before_receipt(self, step):
        receipt = store_steps.Journal.receipt

        def interrupt(journal, ident, data):
            if journal._conn.execute('SELECT step FROM intents WHERE id=?', (ident,)).fetchone() == (step,):
                raise OSError('before ' + step)
            return receipt(journal, ident, data)

        with mock.patch.object(store_steps.Journal, 'receipt', interrupt):
            with self.assertRaisesRegex(OSError, 'before ' + step):
                yield

    def resume_settlement(self):
        self.assert_unpublished()
        _, (chain,) = self.state()
        with mock.patch.object(approval_seal, 'drain', wraps=approval_seal.drain) as drain:
            self.assertEqual(self.assert_cut_and_mint(self.run_pass()), chain)
        drain.assert_called_once_with(P, self.prior, through=1)
        return self.assert_settled(chain)

    def test_crash_after_commit_resumes(self):
        commit = approvals.commit

        def crash(conn, *args, **kwargs):
            result = commit(conn, *args, **kwargs)
            if self.state()[1]:
                raise OSError('after mint commit')
            return result

        with self.recording_after_cut(), mock.patch.object(approvals, 'commit', side_effect=crash):
            with self.assertRaisesRegex(OSError, 'after mint commit'):
                self.run_pass()
        self.resume_settlement()

    def test_bare_settled_intent_resumes(self):
        with self.recording_after_cut(), self.crash_before_receipt('pass-settled'):
            self.run_pass()
        _, (chain,) = self.state()
        bare = self.chain_record('pass-settled', chain)
        self.assertIsNone(bare[3])
        self.assertEqual(self.resume_settlement(), bare[0])

    def test_no_void_no_drain(self):
        for missing in (None, '.counter', '.high-water'):
            with self.subTest(missing=missing):
                if missing:
                    self.reset_case()
                    self.bind_prior()
                    self.reserve()
                    (self.folder / (self.prior + missing)).unlink()
                with mock.patch.object(approval_seal, 'drain') as drain:
                    chain = self.assert_cut_and_mint(self.run_pass())
                drain.assert_not_called()
                detail = self.chain_record('pass-mint-detail', chain)[2]
                self.assertIs(detail['recording'], False)
                self.assertIsNone(detail['settle'])
                self.assertIsNone(self.chain_record('pass-settled', chain))

    def test_binding_and_counter_refuse_first(self):
        for method, value, cause in (
                ('ledger_matches', False, 'authority.store-reverted'),
                ('counter_head', 0, 'authority.counter-behind'),
                ('rendered_through', 2, 'authority.store-reverted')):
            with self.subTest(method=method):
                self.reset_case()
                self.park()
                with mock.patch.object(approval_seal, method, return_value=value) as check, \
                     mock.patch.object(approval_seal, 'drain') as drain, \
                     mock.patch.object(approval_seal, 'set_current') as pointer:
                    with self.assertRaises(approvals.RecordsFault) as fault:
                        self.run_pass()
                self.assertEqual(fault.exception.cause, cause)
                check.assert_called()
                self.assertEqual(check.call_args.args[:2], (P, self.prior))
                drain.assert_not_called()
                pointer.assert_not_called()
                self.assert_unpublished()

    def test_mint_mismatch_refuses_first(self):
        for receipted in (False, True):
            with self.subTest(receipted=receipted):
                self.reset_case()
                chain = self.park()
                if receipted:
                    with closing(store_steps.open_journal(self.job_path)) as journal:
                        journal.receipt(self.journal_record('live-mint')[0], {'chain': chain})
                with mock.patch.object(store_bind, 'committed_mint', return_value=None) as check, \
                     mock.patch.object(approval_seal, 'drain') as drain:
                    with self.assertRaisesRegex(approvals.RecordsFault, 'authority.store-reverted'):
                        self.run_pass()
                check.assert_called_once()
                drain.assert_not_called()
                self.assertIsNone(self.journal_record('pass-pointer'))

    def test_start_order(self):
        for hold in (None, _WriterHold(self.OTHER, self.JOB), _WriterHold(P, self.NEXT)):
            with self.subTest(hold=hold):
                with self.assertRaises(store_rechain.PassRefused):
                    self.run_pass(writer_hold=hold)
                self.assertEqual(self.records(), [])
                self.assertIsNone(self.item(self.HOLD))
                self.assertEqual(self.state(), (None, []))

        intent = store_steps.Journal.intent
        seen = []

        def observe(journal, step, *args):
            if not seen:
                self.assertIsNone(self.item(self.HOLD).end_id)
                self.assertEqual(self.state(), (None, []))
            seen.append(step)
            return intent(journal, step, *args)

        hold = _WriterHold(P, self.JOB)
        with mock.patch.object(store_steps.Journal, 'intent', observe):
            self.assert_cut_and_mint(self.run_pass(writer_hold=hold))
        self.assertEqual(seen[0], 'new-folder-pass')
        self.assertEqual(hold.checks, 4)

    def test_hold_lost_stops_before_write(self):
        for cause in ('hold_ended', 'hold_replaced', 'writer_stopped'):
            for phase in range(1, 5):
                with self.subTest(cause=cause, phase=phase):
                    self.reset_case()
                    hold = _WriterHold(P, self.JOB, lose_at=phase, cause=cause)
                    with self.assertRaises(WriterHoldLost) as lost:
                        self.run_pass(writer_hold=hold)
                    self.assertEqual(lost.exception.args, (P, self.JOB, cause))
                    self.assertEqual(hold.checks, phase)
                    if phase == 1:
                        self.assertIsNone(self.item(self.HOLD))
                        self.assertEqual(self.records(), [])
                    else:
                        self.assertIsNone(self.item(self.HOLD).end_id)
                        self.assertIsNotNone(self.journal_record('new-folder-pass'))
                    if phase <= 2:
                        self.assertEqual(self.state(), (None, []))
                        self.assertIsNone(self.journal_record('live-cut'))
                    else:
                        _, (chain,) = self.state()
                        receipt = self.journal_record('live-mint')[3]
                        self.assertEqual(receipt, None if phase == 3 else {'chain': chain})
                    self.assertIsNone(self.journal_record('pass-pointer'))
                    self.assertIsNone(self.journal_record('pass-last'))
                    self.assertIsNone(self.item(self.REPORT))
                    self.assertEqual(approval_seal.folder_state(P), 'absent')

    def test_superseded_start_refuses(self):
        with closing(store_layout.open_catalogue(self.root)) as conn, conn:
            ident = store_items.write_raise(conn, kind=self.HOLD, project_id=P,
                                            subject=self.JOB, fields={}, at_ms=10)
            end = store_items.write_end(conn, raise_id=ident, fields={}, at_ms=11)
        with self.assertRaisesRegex(store_rechain.PassRefused, 'new-folder-pass-superseded'):
            self.run_pass()
        self.assertEqual(self.item(self.HOLD).end_id, end)
        self.assertEqual(self.records(), [])
        self.assertEqual(self.state(), (None, []))

    def test_pending_pass_blocks_other(self):
        chain = self.park()
        job = store_steps.recovery_dir(self.root, self.NEXT)
        with closing(store_steps.open_journal(job, create=True)) as journal:
            journal.checkpoint('new-folder-authorized', {
                'project_id': P, 'store_id': self.store, 'job_id': self.NEXT,
            })
        with self.assertRaises(store_rechain.PassRefused):
            self.run_pass(job=self.NEXT)
        self.assertIsNone(self.item(self.HOLD, self.NEXT))
        with closing(store_steps.open_journal(job)) as journal:
            self.assertIsNone(store_bind._journal_step(journal, 'new-folder-pass', P))
        self.assertEqual(self.assert_cut_and_mint(self.run_pass()), chain)

    def test_refusal_receipt_once(self):
        fault = approvals.RecordsFault('authority.store-reverted')
        with mock.patch.object(store_bind, 'stage_mint', side_effect=fault), \
             self.crash_before_receipt('pass-refused'):
            self.run_pass()
        ident, _, outcome, receipt = self.journal_record('pass-refused')
        self.assertEqual(outcome, {'record': 'T13.c', 'cause': 'authority.store-reverted'})
        self.assertIsNone(receipt)
        with mock.patch.object(store_bind, 'publish_mint') as publish:
            for _ in range(2):
                with self.assertRaisesRegex(approvals.RecordsFault, 'authority.store-reverted'):
                    self.run_pass()
                self.assertEqual(self.journal_record('pass-refused'), (ident, None, outcome, outcome))
                self.assert_unpublished()
            publish.assert_not_called()

    def abandon(self):
        abandon = getattr(store_rechain, 'abandon_pass', None)
        self.assertTrue(callable(abandon), 'missing abandon_pass')
        self.assertIsNone(abandon(self.guard, self.root, P, self.JOB))

    def test_abandon_terminal(self):
        for bare_last in (False, True):
            with self.subTest(bare_last=bare_last):
                if bare_last:
                    self.reset_case()
                    with self.crash_before_receipt('pass-last'):
                        self.run_pass()
                else:
                    self.park()
                last = self.journal_record('pass-last')
                if bare_last:
                    self.assertIsNone(last[3])
                else:
                    self.assertIsNone(last)
                self.assertEqual(self.pass_state().state, 'pending')
                hold = self.item(self.HOLD)
                self.assertIsNone(hold.end_id)
                with closing(sqlite3.connect(self.path)) as ledger:
                    version = ledger.execute('PRAGMA data_version').fetchone()
                    self.abandon()
                    self.assertEqual(ledger.execute('PRAGMA data_version').fetchone(), version)
                state = self.pass_state()
                self.assertEqual((state.state, state.cause), ('refused', 'abandoned'))
                self.assertNotIn(self.JOB, store_rechain.open_passes(self.root))
                outcome = {'cause': 'abandoned'}
                self.assertEqual(self.journal_record('pass-refused')[1:], (None, outcome, outcome))
                before = self.records()
                with self.assertRaises(store_rechain.PassRefused) as refused:
                    self.run_pass()
                self.assertEqual(refused.exception.cause, 'abandoned')
                self.assertEqual(self.records(), before)
                self.assertEqual(self.journal_record('pass-last'), last)
                self.assertEqual(self.item(self.HOLD), hold)
                self.assertIsNone(self.item(self.REPORT))

    def test_abandon_crash_receipt_once(self):
        self.park()
        with self.crash_before_receipt('pass-refused'):
            self.abandon()
        ident, _, outcome, receipt = self.journal_record('pass-refused')
        self.assertEqual(outcome, {'cause': 'abandoned'})
        self.assertIsNone(receipt)
        self.assertEqual(self.pass_state().state, 'refused')
        with mock.patch.object(store_bind, 'publish_mint') as publish:
            with self.assertRaises(store_rechain.PassRefused) as refused:
                self.run_pass()
            self.assertEqual(refused.exception.cause, 'abandoned')
            self.assertEqual(self.journal_record('pass-refused'), (ident, None, outcome, outcome))
            settled = self.records()
            with mock.patch.object(store_steps.Journal, 'receipt', side_effect=AssertionError('duplicate')):
                with self.assertRaises(store_rechain.PassRefused) as replay:
                    self.run_pass()
            self.assertEqual(replay.exception.cause, 'abandoned')
            self.assertEqual(self.records(), settled)
            self.assert_unpublished()
            publish.assert_not_called()

    def test_report_raise_after_last(self):
        ensure = store_items.ensure_raise

        def stop(conn, **kwargs):
            if kwargs['kind'] == self.REPORT:
                self.assertEqual(self.pass_state().state, 'completed')
                raise OSError('before report raise')
            return ensure(conn, **kwargs)

        with mock.patch.object(store_items, 'ensure_raise', side_effect=stop):
            with self.assertRaisesRegex(OSError, 'before report raise'):
                self.run_pass()
        self.assertIsNone(self.item(self.REPORT))
        before = self.records()
        with mock.patch.object(store_layout, 'read_store_id', return_value=self.OTHER):
            with self.assertRaises(store_rechain.PassRefused):
                self.run_pass()
        self.assertIsNone(self.item(self.REPORT))
        self.assertEqual(self.records(), before)
        report = self.run_pass()
        raw = ('\n'.join(report.lines()) + '\n').encode()
        self.assertEqual(report.path.read_bytes(), raw)
        raised = self.item(self.REPORT)
        self.assertEqual(raised.fields, {
            'report_path': str(report.path), 'report_sha256': hashlib.sha256(raw).hexdigest(),
        })
        with mock.patch.object(store_items, 'write_raise', side_effect=AssertionError('duplicate')):
            self.assertEqual(self.run_pass(), report)
        self.assertEqual(self.item(self.REPORT), raised)
        self.assertEqual(self.records(), before)

    def add_start(self, journal, project=P):
        journal.intent('new-folder-pass', project, None, {
            'store_id': self.store, 'project_name': 'Example', 'switch': 'not known',
            'witness': [1, 2, None, {self.prior: 0}],
        })

    def end_with_restore(self, *, named=None, swapped=True, member=True):
        job = store_steps.recovery_dir(self.root, self.NEXT)
        with closing(store_steps.open_journal(job, create=True)) as journal:
            journal.checkpoint('restore-start', {'job_id': named or self.NEXT})
            journal.intent('restore-suspend', self.NEXT, None,
                           {'pass_job_ids': [self.JOB] if member else []})
            if swapped:
                journal.checkpoint('restore-swapped', True)
        with closing(store_steps.open_journal(self.job_path)) as journal:
            self.add_start(journal)
            outcome = {'ended_by': self.NEXT}
            journal.receipt(journal.intent('pass-last', P, None, outcome), outcome)

    def test_pass_state_each_state(self):
        self.assertEqual(self.pass_state().state, 'absent')
        with closing(store_steps.open_journal(self.job_path)) as journal:
            self.add_start(journal)
            self.assertEqual(self.pass_state().state, 'pending')
            self.assertEqual(self.pass_state().store_id, self.store)
            refusal = {'record': 'T13.c', 'cause': 'authority.store-reverted'}
            journal.intent('pass-refused', P, None, refusal)
            before = self.records()
            state = self.pass_state()
            self.assertEqual((state.state, state.cause), ('refused', refusal['cause']))
            self.assertEqual(self.records(), before)
        self.reset_case()
        report = self.run_pass()
        state = self.pass_state()
        self.assertEqual((state.state, state.chain, state.store_id),
                         ('completed', report.chain_id, self.store))
        self.assertTrue(store_rechain.pass_eligible(self.root, state))
        self.reset_case()
        self.end_with_restore()
        state = self.pass_state()
        self.assertEqual((state.state, state.store_id), ('ended', self.store))
        self.assertFalse(store_rechain.pass_eligible(self.root, state))

    def assert_reader_fault(self):
        before = self.records()
        with self.assertRaises(store_steps.StepStateUnknown):
            self.pass_state()
        self.assertEqual(self.records(), before)

    def test_pass_state_faults(self):
        with self.assertRaises(ValueError):
            store_rechain.pass_state(self.root, P, self.OTHER)
        for step in ('pass-refused', 'pass-last', 'pass-settled', 'pass-mint-detail'):
            with self.subTest(orphan=step):
                self.reset_case()
                target = [P, self.OTHER] if step in ('pass-settled', 'pass-mint-detail') else P
                with closing(store_steps.open_journal(self.job_path)) as journal:
                    journal.intent(step, target, None, {})
                self.assert_reader_fault()
        for case in ('wrong project', 'two starts', 'duplicate step', 'foreign step',
                     'foreign job', 'receipt without intent', 'bad receipt', 'bad restore id',
                     'absent restore', 'missing mint', 'refusal mismatch'):
            with self.subTest(case=case):
                self.reset_case()
                with closing(store_steps.open_journal(self.job_path)) as journal:
                    self.add_start(journal, self.OTHER if case == 'wrong project' else P)
                    if case == 'two starts':
                        self.add_start(journal)
                    elif case == 'duplicate step':
                        for _ in range(2):
                            journal.intent('pass-last', P, None, {'chain': self.OTHER})
                    elif case == 'foreign step':
                        journal.intent('pass-last', self.OTHER, None, {'chain': self.OTHER})
                    elif case == 'foreign job':
                        journal.intent('live-cut', P, None, {'job_id': self.NEXT})
                    elif case == 'receipt without intent':
                        journal._conn.execute('PRAGMA foreign_keys=OFF').close()
                        journal.receipt(999, {})
                    elif case == 'refusal mismatch':
                        ident = journal.intent('pass-refused', P, None, {'cause': 'abandoned'})
                        journal.receipt(ident, {'cause': 'different'})
                    elif case != 'wrong project':
                        data = {'bad receipt': {'unexpected': True},
                                'bad restore id': {'ended_by': self.OTHER},
                                'absent restore': {'ended_by': self.NEXT},
                                'missing mint': {'chain': self.OTHER}}[case]
                        journal.receipt(journal.intent('pass-last', P, None, data), data)
                self.assert_reader_fault()
        for fault in ({'named': self.JOB}, {'swapped': False}, {'member': False}):
            with self.subTest(restore=fault):
                self.reset_case()
                self.end_with_restore(**fault)
                self.assert_reader_fault()

    def test_completed_requires_matching_mint_settlement_and_no_refusal(self):
        for fault in ('mint', 'settlement', 'refusal'):
            with self.subTest(fault=fault):
                self.reset_case()
                with self.recording_after_cut():
                    self.run_pass()
                with closing(store_steps.open_journal(self.job_path)) as journal:
                    if fault == 'refusal':
                        journal.intent('pass-refused', P, None, {'cause': 'abandoned'})
                    elif fault == 'mint':
                        journal._conn.execute(
                            "UPDATE receipts SET observed=? WHERE intent_id IN "
                            "(SELECT id FROM intents WHERE step='live-mint')",
                            (store_steps._json({'chain': self.OTHER}),)).close()
                    else:
                        journal._conn.execute(
                            "DELETE FROM receipts WHERE intent_id IN "
                            "(SELECT id FROM intents WHERE step='pass-settled')").close()
                self.assert_reader_fault()

    def test_replaced_store_not_eligible(self):
        self.run_pass()
        for expected in ('completed', 'ended'):
            if expected == 'ended':
                self.reset_case()
                self.end_with_restore()
            with mock.patch.object(store_layout, 'read_store_id', return_value=self.OTHER):
                state = self.pass_state()
                self.assertEqual((state.state, state.store_id), (expected, self.store))
                self.assertFalse(store_rechain.pass_eligible(self.root, state))

    def test_suspended_pass_ended_at_commit_point(self):
        backup = store_backup.backup(store_steps.DirectTurns(self.root), self.root, 'daily',
                                     1_700_000_000_000)
        self.suspend_at_pointer()
        cut, chains = self.state()
        minted, = chains
        self.assertEqual(approval_seal.current_chain(P), minted)
        self.assertIsNotNone(self.journal_record('pass-pointer')[3])
        cut_record = self.journal_record('live-cut')
        restore_job = '01a42e94-7848-7237-a2cd-8b475e5a0942'
        pointer_step = store_backup._pointer_step

        def before_swap(*args):
            pointer_step(*args)
            raise OSError('pause restore before swap')

        with mock.patch.object(store_backup, '_pointer_step', side_effect=before_swap):
            with self.assertRaisesRegex(OSError, 'pause restore before swap'):
                store_backup.restore(self.root, backup.path, restore_job, serving_stopped=True,
                                     confirm=True, minting=True, now_ms=1_700_000_000_100)
        self.assertEqual(store_backup.open_restores(self.root), (restore_job,))
        intent, _ = self.restore_suspension(restore_job)
        self.assertIsNotNone(intent)
        self.assertEqual(intent.after['pass_job_ids'], [self.JOB])
        self.assertIsNone(self.journal_record('pass-last'))
        with self.assertRaisesRegex(store_rechain.PassRefused, 'new-folder-pass-suspended'):
            self.run_pass(now_ms=23)
        self.assertEqual(self.state(), (cut, [minted]))
        store_backup.close_restore(self.root, restore_job, 'closed')
        self.assertEqual(store_backup.open_restores(self.root), ())
        self.assertEqual(approval_seal.current_chain(P), minted)
        self.assertIsNone(self.journal_record('pass-last'))
        with mock.patch.object(store_bind, 'stage_mint',
                               side_effect=AssertionError('suspended pass minted twice')):
            self.assertEqual(self.assert_cut_and_mint(self.run_pass(now_ms=25)), minted)
        self.assertEqual(self.journal_record('live-cut'), cut_record)

    def snapshot(self):
        return store_backup.backup(store_steps.DirectTurns(self.root), self.root, 'daily',
                                   1_700_000_000_000)

    def restore_snapshot(self, snapshot, job, *, confirm, **kwargs):
        return store_backup.restore(self.root, snapshot.path, job, serving_stopped=True,
                                    confirm=confirm, minting=True, now_ms=1_700_000_000_100,
                                    **kwargs)

    def suspend_at_pointer(self):
        with mock.patch.object(store_rechain, '_make_report', side_effect=OSError('pause pass')):
            with self.assertRaisesRegex(OSError, 'pause pass'):
                self.run_pass()
        self.assertIsNotNone(self.journal_record('pass-pointer')[3])
        self.assertIsNone(self.journal_record('pass-last'))

    def restore_suspension(self, job):
        folder = self.root / 'recovery' / job
        with closing(store_steps.open_journal(folder)) as journal:
            return store_backup._journal_record(journal, 'restore-suspend', lambda target: target == job)

    def test_confirmed_restore_ends_pass_only_after_swap(self):
        snapshot = self.snapshot()
        self.suspend_at_pointer()
        job = '01a42e94-7848-7237-a2cd-8b475e5a0942'
        checkpoint = store_steps.Journal.checkpoint
        calls = []

        def track(journal, phase, data):
            if phase == 'restore-swapped':
                self.assertIsNone(self.journal_record('pass-last'))
                intent, _ = self.restore_suspension(job)
                self.assertIsNotNone(intent)
                self.assertEqual(intent.after['pass_job_ids'], [self.JOB])
                calls.append(phase)
            return checkpoint(journal, phase, data)

        with mock.patch.object(store_steps.Journal, 'checkpoint', track):
            self.restore_snapshot(snapshot, job, confirm=True)
        self.assertEqual(calls, ['restore-swapped'])
        self.assertEqual(self.journal_record('pass-last')[3], {'ended_by': job})
        with mock.patch.object(store_bind, 'stage_mint', side_effect=AssertionError('pass reopened')):
            with self.assertRaisesRegex(store_rechain.PassRefused, 'new-folder-pass-ended'):
                self.run_pass()

    def test_restore_swap_receipt_replay_uses_frozen_census_and_ends_once(self):
        snapshot = self.snapshot()
        self.suspend_at_pointer()
        job = '01a42e94-7848-7237-a2cd-8b475e5a0942'
        checkpoint = store_steps.Journal.checkpoint

        def stop_after_receipt(journal, phase, data):
            checkpoint(journal, phase, data)
            if phase == 'restore-swapped':
                raise OSError('after swap receipt')

        with mock.patch.object(store_steps.Journal, 'checkpoint', stop_after_receipt):
            with self.assertRaisesRegex(OSError, 'after swap receipt'):
                self.restore_snapshot(snapshot, job, confirm=True)
        self.assertIsNone(self.journal_record('pass-last'))

        def stop_before_done(journal, phase, data):
            if phase == 'restore-done':
                raise OSError('before restore done')
            return checkpoint(journal, phase, data)

        with mock.patch.object(store_rechain, 'open_passes', create=True,
                               side_effect=AssertionError('restore re-took the census')):
            with mock.patch.object(store_steps.Journal, 'checkpoint', stop_before_done):
                with self.assertRaisesRegex(OSError, 'before restore done'):
                    self.restore_snapshot(snapshot, job, confirm=True)
            last = self.journal_record('pass-last')
            self.assertEqual(last[3], {'ended_by': job})
            with mock.patch.object(store_steps.Journal, 'receipt',
                                   side_effect=AssertionError('receipt repeated after durable end')):
                self.restore_snapshot(snapshot, job, confirm=True)
        self.assertEqual(self.journal_record('pass-last'), last)

    def test_preview_then_confirm_suspends_at_confirm(self):
        snapshot = self.snapshot()
        job = '01a42e94-7848-7237-a2cd-8b475e5a0942'
        fields = dict(check='passed', command='restore', principal='terminal',
                      scope='the whole store', started_at='2023-11-14T22:13:20Z')
        self.restore_snapshot(snapshot, job, confirm=False, start_fields=fields)
        with closing(store_backup._offline_read(store_layout.catalogue_path(self.root))) as conn:
            self.assertEqual(store_backup._rows(
                conn, 'SELECT kind FROM store_operator_items'), [('restore_command_started',)])
        self.assertIsNone(self.restore_suspension(job)[0])
        self.assertIsNone(self.journal_record('new-folder-pass'))
        self.suspend_at_pointer()
        self.assert_stale_preview(snapshot, job)
        self.assertIsNone(self.journal_record('pass-last'))
        self.restore_snapshot(snapshot, self.NEXT, confirm=False)
        self.assertIsNone(self.restore_suspension(self.NEXT)[0])
        self.restore_snapshot(snapshot, self.NEXT, confirm=True)
        intent, _ = self.restore_suspension(self.NEXT)
        self.assertEqual(intent.after['pass_job_ids'], [self.JOB])
        self.assertEqual(self.journal_record('pass-last')[3], {'ended_by': self.NEXT})
        self.assertIsNone(self.item(self.HOLD).end_id)
        self.assertIsNone(self.item(self.REPORT))

    def assert_stale_preview(self, snapshot, job):
        path = self.root / 'recovery' / job
        start = store_backup._probe_restore(self.root, path)[0]['restore-start']
        chain = approval_seal.current_chain(P)
        before = self.records()
        with mock.patch.object(store_backup, '_pointer_step',
                               side_effect=AssertionError('pointer before preview fence')), \
             mock.patch.object(store_rechain, 'open_passes',
                               side_effect=AssertionError('census before preview fence')):
            with self.assertRaisesRegex(store_backup.RestoreRefused, 'restore-preview-stale'):
                self.restore_snapshot(snapshot, job, confirm=True)
        self.assertEqual(approval_seal.current_chain(P), chain)
        self.assertEqual(self.records(), before)
        self.assertIsNone(self.restore_suspension(job)[0])
        phases, last = store_backup._probe_restore(self.root, path)
        self.assertEqual(phases['restore-start'], start)
        self.assertNotIn('restore-swap', phases)
        self.assertTrue(store_backup._abandoned(job, phases, last))
        self.assertEqual(store_backup.open_restores(self.root), ())

    def test_unchanged_holds_new_report_stale(self):
        snapshot = self.snapshot()
        self.suspend_at_pointer()
        held = self.item(self.HOLD)
        self.assertIsNone(held.end_id)
        self.assertIsNone(self.item(self.REPORT))
        self.restore_snapshot(snapshot, self.NEXT, confirm=False)
        self.run_pass()
        self.assertEqual(self.item(self.HOLD), held)
        report = self.item(self.REPORT)
        self.assertIsNone(report.end_id)
        self.assert_stale_preview(snapshot, self.NEXT)
        self.assertEqual(self.item(self.REPORT), report)
        self.assertEqual(self.item(self.HOLD), held)
        fresh = '01a42e94-7848-7237-a2cd-8b475e5a0942'
        self.restore_snapshot(snapshot, fresh, confirm=False)
        self.assertEqual(store_backup.open_restores(self.root), (fresh,))
        self.assertIsNone(self.restore_suspension(fresh)[0])

    def test_fresh_preview_carries(self):
        self.suspend_at_pointer()
        held = self.item(self.HOLD)
        self.assertIsNone(held.end_id)
        snapshot = self.snapshot()
        self.restore_snapshot(snapshot, self.NEXT, confirm=False)
        staged = self.root / 'recovery' / self.NEXT / 'store'
        with closing(store_backup._offline_read(store_layout.catalogue_path(staged))) as cat:
            self.assertEqual(store_backup._rows(cat,
                'SELECT id, ends FROM store_operator_items WHERE kind=? AND project_id=? AND subject=?',
                (self.HOLD, P, self.JOB)), [(held.id, None)])
        chain = approval_seal.current_chain(P)
        pointer = store_backup._pointer_step

        def interrupt(*args):
            pointer(*args)
            raise OSError('after restore pointer')

        with mock.patch.object(store_backup, '_pointer_step', side_effect=interrupt):
            with self.assertRaisesRegex(OSError, 'after restore pointer'):
                self.restore_snapshot(snapshot, self.NEXT, confirm=True)
        self.assertNotEqual(approval_seal.current_chain(P), chain)
        store_backup.close_restore(self.root, self.NEXT, 'closed')
        self.assertEqual(approval_seal.current_chain(P), chain)
        self.assertEqual(self.item(self.HOLD), held)
        self.assertEqual(self.pass_state().state, 'pending')

    def test_frozen_bare_last_ended_once(self):
        snapshot = self.snapshot()
        with self.crash_before_receipt('pass-last'):
            self.run_pass()
        bare = self.journal_record('pass-last')
        self.assertIsNone(bare[3])
        self.restore_snapshot(snapshot, self.NEXT, confirm=False)
        checkpoint = store_steps.Journal.checkpoint

        def interrupt(journal, phase, data):
            checkpoint(journal, phase, data)
            if phase == 'restore-swapped':
                raise OSError('swap durable')

        with mock.patch.object(store_steps.Journal, 'checkpoint', interrupt):
            with self.assertRaisesRegex(OSError, 'swap durable'):
                self.restore_snapshot(snapshot, self.NEXT, confirm=True)
        self.assertEqual(self.journal_record('pass-last'), bare)
        intent, _ = self.restore_suspension(self.NEXT)
        self.assertEqual(intent.after['pass_job_ids'], [self.JOB])
        self.restore_snapshot(snapshot, self.NEXT, confirm=True)
        self.assertEqual(self.journal_record('pass-last'), (*bare[:3], {'ended_by': self.NEXT}))
        self.assertEqual(self.pass_state().state, 'ended')
        self.assertIsNone(self.item(self.HOLD).end_id)
        self.assertIsNone(self.item(self.REPORT))
        records = self.records()
        with mock.patch.object(store_steps.Journal, 'receipt',
                               side_effect=AssertionError('repeated receipt')):
            self.restore_snapshot(snapshot, self.NEXT, confirm=True)
        self.assertEqual(self.records(), records)

    def test_terminal_refused_pass_not_in_frozen_list(self):
        snapshot = self.snapshot()
        with mock.patch.object(store_bind, 'stage_mint',
                               side_effect=approvals.RecordsFault('authority.store-reverted')):
            with self.assertRaisesRegex(approvals.RecordsFault, 'authority.store-reverted'):
                self.run_pass()
        self.assertIsNotNone(self.journal_record('pass-refused')[3])
        job = '01a42e94-7848-7237-a2cd-8b475e5a0942'
        self.restore_snapshot(snapshot, job, confirm=True)
        intent, _ = self.restore_suspension(job)
        self.assertEqual(intent.after['pass_job_ids'], [])
        self.assertIsNone(self.journal_record('pass-last'))

    def test_swap_without_suspend_intent_ends_no_pass(self):
        snapshot = self.snapshot()
        self.suspend_at_pointer()
        job = '01a42e94-7848-7237-a2cd-8b475e5a0942'
        checkpoint = store_steps.Journal.checkpoint

        def stop_at_swap_intent(journal, phase, data):
            checkpoint(journal, phase, data)
            if phase == 'restore-swap':
                raise OSError('old swap intent')

        with mock.patch.object(store_steps.Journal, 'checkpoint', stop_at_swap_intent):
            with self.assertRaisesRegex(OSError, 'old swap intent'):
                self.restore_snapshot(snapshot, job, confirm=True)
        # Model a journal written by the version that had no suspension intent.
        with closing(store_steps.open_journal(self.root / 'recovery' / job)) as journal:
            journal._conn.execute("DELETE FROM intents WHERE step='restore-suspend'").close()
        with mock.patch.object(store_rechain, 'open_passes', create=True,
                               side_effect=AssertionError('legacy swap must not census')):
            self.restore_snapshot(snapshot, job, confirm=True)
        self.assertIsNone(self.journal_record('pass-last'))

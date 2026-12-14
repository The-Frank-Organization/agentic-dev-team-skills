"""R10 runs real Store readers inside the harness write audit."""

import sqlite3
import sys
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parents[1]


class R10Reads(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(sys, 'path', [str(TOOLS), *sys.path]))
        from relay_engine.tests import test_store_migrate
        from release_stage_r import migration

        self.fixture = test_store_migrate.StoreMigrationCopyTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.session = mock.Mock(repo=TOOLS.parent)
        self.session.act.side_effect = lambda *args: migration.StepRecord('act', args, 0, 'pass', 'pass')
        self.runner = migration.MigrationRun(self.session, self.fixture.scratch, 'test-head')

    def prepare(self):
        from relay_engine import store_migrate

        store, turns, legacy = self.fixture.fixture('step with spaces')
        job = self.fixture.start(store_migrate, store, turns, legacy)
        return store, legacy, job

    @contextmanager
    def audit(self, store):
        from release_stage_r import migration

        before = migration.file_manifest(store)
        scope = self.runner.scope = migration.WriteScope(store.parent, TOOLS.parent)
        try:
            with scope.observe():
                yield scope
        finally:
            self.assertEqual(migration.file_manifest(store), before)

    def test_move_reads_manifest_under_scope(self):
        from release_stage_r import migration

        store, legacy, job = self.prepare()
        with self.audit(store) as scope:
            # The fake child reports success but leaves the real manifest checkpoint intact.
            try:
                self.runner._move(store, legacy, 'fixture', seal_root=store.parent / 'seal')
            except migration._FailedStep:
                step = self.runner.steps[-1]
                self.assertEqual((step.step, step.exit), ('migration finished', 1))
                self.assertEqual(step.observed, {'job': job, 'phase': 'manifest'})
                self.assertEqual(scope.denied, [])
            else:
                self.fail('Expected the manifest checkpoint to fail the cutover check')

    def test_job_state_through_symlink(self):
        from relay_engine import store_cli

        store, _, job = self.prepare()
        alias = self.fixture.scratch / 'linked step'
        alias.symlink_to(store.parent, target_is_directory=True)
        with self.audit(alias / 'store') as scope, scope.product_reads():
            phase, data, _ = store_cli._job_state(alias / 'store', job)
            self.assertEqual((phase, data['job_id']), ('manifest', job))
            self.assertEqual(scope.denied, [])

    def test_copied_source_uses_preserved_scratch(self):
        migrate, store, turns, _, job = self.fixture._check_fixture('copied')
        migrate.import_staging(store, turns, job, self.fixture.import_time)
        phase, data = self.fixture.checkpoint(store, job)
        self.assertEqual(phase, 'import')
        with self.audit(store) as scope, self.runner._store_read_scratch(store.parent):
            source, = migrate._read_committed_sources(
                store / 'migrations' / job, phase, data, job, prepared_ok=True)
            self.assertIn('.engine/ledger.db', source.manifest)
            self.assertEqual(scope.denied, [])

    def test_find_started_allows_only_literal_memory(self):
        from relay_engine import store_cli, store_migrate
        from release_stage_r.write_scope import ScopeViolation

        store, legacy, job = self.prepare()
        manifest = store_migrate.MigrationManifest('new-project', 'fixture', (legacy,))
        with self.audit(store) as scope:
            self.assertFalse(Path.cwd().is_relative_to(scope.root))
            with scope.product_reads():
                for uri in ('file::memory:', 'file:other?mode=memory'):
                    with self.assertRaisesRegex(ScopeViolation, 'write outside the step scratch'):
                        with closing(sqlite3.connect(uri, uri=True)):
                            pass
                self.assertEqual(len(scope.denied), 2)
                self.assertEqual(store_cli.find_started(store, manifest), (job,))
                self.assertEqual(len(scope.denied), 2)

    def test_protected_and_external_opens_still_denied(self):
        from release_stage_r.write_scope import ScopeViolation

        store, _, _ = self.prepare()
        db = store / 'machine.sqlite3'
        queries = ('mode=rw', 'mode=rwc', '', 'mode=ro&mode=rw', 'mode=ro&vfs=unix',
                   'immutable=1&mode=ro', 'mode=', 'mode=ro&')
        with self.audit(store) as scope, scope.product_reads():
            protected = 'harness write to a protected artifact'
            with self.assertRaisesRegex(ScopeViolation, protected):
                with closing(sqlite3.connect(db)):
                    pass
            for query in queries:
                with self.subTest(query=query), self.assertRaisesRegex(ScopeViolation, protected):
                    with closing(sqlite3.connect(db.as_uri() + '?' + query, uri=True)):
                        pass
            outside = self.fixture.scratch / 'outside.sqlite3'
            with self.assertRaisesRegex(ScopeViolation, 'write outside the step scratch'):
                with closing(sqlite3.connect(outside.as_uri() + '?mode=ro', uri=True)):
                    pass
            self.assertEqual(len(scope.denied), len(queries) + 2)

    def test_window_closes_on_error(self):
        from release_stage_r.write_scope import ScopeViolation

        store, _, _ = self.prepare()
        with self.audit(store) as scope:
            with self.assertRaisesRegex(RuntimeError, 'interrupted'), scope.product_reads():
                raise RuntimeError('interrupted')
            uri = (store / 'machine.sqlite3').as_uri() + '?mode=ro&immutable=1'
            with self.assertRaisesRegex(ScopeViolation, 'harness write to a protected artifact'):
                with closing(sqlite3.connect(uri, uri=True)):
                    pass
            self.assertFalse(Path.cwd().is_relative_to(scope.root))
            with self.assertRaisesRegex(ScopeViolation, 'write outside the step scratch'):
                with closing(sqlite3.connect(':memory:')):
                    pass
            self.assertEqual(len(scope.denied), 2)

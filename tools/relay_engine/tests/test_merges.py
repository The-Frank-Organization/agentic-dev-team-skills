"""Merge-path and queue-apply contracts."""

from contextlib import ExitStack, closing
from dataclasses import replace
from pathlib import Path
import re
import sqlite3
import tempfile
import unittest
from unittest import mock

from relay_engine import approval_seal, approvals, claims, errors, merges, queries, restore_cancel, schema, slips, strings, submit
from relay_engine import lifecycle_outbox
from relay_engine.tests import records_support
from relay_engine.tests.test_claims import REVIEWER, SECOND
from relay_engine.tests.test_records_slips import attach_renderer
from relay_engine.tests.test_slips import SlipStore
from relay_engine.tests.test_submit import GIT_STATE, IMPL, ORCH, OTHER, PLANNER, PROJECT, draft


class TestMergeSchema(unittest.TestCase):
    def setUp(self):
        self.catalogue = sqlite3.connect(":memory:")
        self.addCleanup(self.catalogue.close)
        schema.init_v3(self.catalogue)

    def probe(self, table):
        """Execute the stored DDL under a probe name, outside the Authority schema."""
        row = self.catalogue.execute(
            "SELECT sql FROM sqlite_schema WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        self.assertIsNotNone(row, table)
        ddl, substitutions = re.subn(
            r"^CREATE TABLE (?:IF NOT EXISTS )?" + re.escape(table) + r"(?=\s*\()",
            "CREATE TABLE probe",
            row[0],
        )
        self.assertEqual(substitutions, 1, table)
        self.assertTrue(ddl.rstrip().endswith("STRICT"), table)
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.execute("PRAGMA foreign_keys = OFF")  # Column constraints only.
        conn.execute(ddl)
        return conn

    def insert(self, table, *, invalid=False, **fields):
        # One independent probe per row, so an existing key cannot cause the refusal.
        conn = self.probe(table)
        columns = ", ".join(fields)
        slots = ", ".join("?" for _ in fields)
        sql = f"INSERT INTO probe ({columns}) VALUES ({slots})"
        if invalid:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "CHECK constraint failed"):
                conn.execute(sql, tuple(fields.values()))
        else:
            conn.execute(sql, tuple(fields.values()))
            self.assertEqual(conn.execute("SELECT count(*) FROM probe").fetchone(), (1,))

    def test_new_kinds_declare_class(self):
        granting = ("merge-requested", "merge-go-ahead", "apply-stale")
        removing = ("merge-claim-closed", "merge-target-changed")
        for expected, kinds in (("granting", granting), ("removing", removing)):
            for kind in kinds:
                with self.subTest(kind=kind):
                    self.assertEqual(approvals.KINDS.get(kind), expected)
                    self.assertEqual(approvals._declaration(kind, None), (kind,))
        for first, second in ((granting[0], removing[0]), (removing[0], granting[0])):
            with self.subTest(first=first, second=second):
                with self.assertRaisesRegex(approvals.RecordsFault, "authority.declaration-mixed"):
                    approvals._declaration(first, (first, second))

    def test_merge_tables_strict(self):
        intent = dict(claim_id="relay", source="orchestrator", surface=None, waive=0,
                      slip_id="slip", recorded_at=1)
        outcome = dict(apply_key="key", project_id="project", call="merges.operator_go_ahead",
                       arguments_sha256="a" * 64, status="applied", receipt_id="receipt",
                       stale_pin=None, recorded_at=1)
        claim = dict(id="relay", project_id="project", bundle_id="bundle",
                     repository_id="repo", pr=1, head="a" * 40, head_branch="change",
                     target_branch="main", claimer_seat_id="seat", measured_by="seat-supplied",
                     state="open", close_reason=None, created_at=1, closed_at=None)
        alarm = dict(slip_id="slip", project_id="project", pr=1, merge_commit="a" * 40,
                     target="main", measured_base="other", recorded_at=1)
        controls = (
            ("merge_intents", intent), ("apply_outcomes", outcome), ("merge_claims", claim),
            ("merge_requests", dict(claim_id="relay", seat_id="seat", requested_at=1)),
            ("waiver_findings", dict(claim_relay_id="relay", finding_id="finding", finding_set="shown")),
            ("merge_alarms", alarm), ("merge_alarms", dict(alarm, merge_commit="a" * 64)),
        )
        for table, row in controls:
            with self.subTest(table=table, control=True, row=row):
                self.insert(table, **row)
        invalid = (
            ("merge_intents", intent, {"surface": "page"}),
            ("merge_intents", intent, {"waive": 1}),
            ("apply_outcomes", outcome, {"status": "stale"}),
            ("apply_outcomes", outcome, {"apply_key": "x" * 257}),
            ("apply_outcomes", outcome, {"apply_key": "x\0x"}),
            ("merge_claims", claim, {"closed_at": 2, "close_reason": "merged"}),
            ("merge_alarms", alarm, {"pr": 0}),
            ("merge_alarms", alarm, {"merge_commit": "A" * 40}),
            ("merge_alarms", alarm, {"merge_commit": "a" * 39}),
            ("merge_alarms", alarm, {"measured_base": "main"}),
            ("merge_alarms", alarm, {"target": ""}),
            ("merge_alarms", alarm, {"recorded_at": -1}),
        )
        for table, row, change in invalid:
            with self.subTest(table=table, change=change):
                self.insert(table, invalid=True, **(row | change))

    def test_lock_free_requests(self):
        merge = dict(claim_relay_id="relay", artifact="merge", kind="merge",
                     snapshot_handle=None, snapshot_request_relay_id=None, content_sha256=None,
                     request_relay_id=None, reviewer_seat_id=None, created_at=1)
        design = dict(merge, artifact="design", kind="design", snapshot_handle=1,
                      snapshot_request_relay_id="request", content_sha256="a" * 64)
        for row in (merge, design):
            with self.subTest(kind=row["kind"], control=True):
                self.insert("verification_requests", **row)
        for row in (dict(merge, artifact="design", kind="design"),
                    dict(merge, content_sha256="a" * 64), dict(design, content_sha256=None)):
            with self.subTest(row=row):
                self.insert("verification_requests", invalid=True, **row)


def _read_fixture_session(conn):
    conn.execute('SELECT 1').close()


MERGE_REPOSITORY = '10000000-0000-4000-8000-00000000000a'
MERGE_DIFFERENCES = (
    ('claim', {'claim': '10000000-0000-4000-8000-00000000000b'}),
    ('repository', {'repository': '10000000-0000-4000-8000-00000000000c'}),
    ('pr', {'pr': 99}),
    ('head', {'head': 'b' * 40}),
    ('target', {'target': 'next'}),
    ('pr, head', {'pr': 99, 'head': 'b' * 40}),
)


def merge_line(claim, repository=MERGE_REPOSITORY, pr=24, head='a' * 40, target='v3'):
    return f'{claim} {repository} {pr} {head} {target}'


class MergeStore(SlipStore):
    def setUp(self):
        super().setUp()
        self.repository = MERGE_REPOSITORY
        with self.conn:
            self.conn.execute("UPDATE repositories SET id=? WHERE id='repo-1'", (self.repository,))

    def ctx(self, sender=PLANNER, **kwargs):
        kwargs.setdefault('git_state', replace(GIT_STATE, repository_id=self.repository))
        return super().ctx(sender, **kwargs)

    def approval_line(self, claim, verdict):
        if verdict == 'approve':
            row = self.conn.execute(
                'SELECT id,repository_id,pr,head,target_branch FROM merge_claims WHERE id=?',
                (claim,)).fetchone()
            if row:
                return ' '.join(map(str, row))
        return None


class TestMergeClaims(MergeStore):
    head = 'a' * 40
    head_branch = 'work'
    target_branch = 'v3'
    pr = 24

    def setUp(self):
        super().setUp()
        start = self.submit(draft(kind='SITREP', to=ORCH.address, bundle='merge-work'), PLANNER)
        _, _, grant = self.build(bundle='merge-work', prefix=start.relay_id)
        self.assertEqual(self.act(branch=self.head_branch).outcome, 'allow')
        self.bundle_id = self.relay(grant.relay_id)['bundle_id']
        self.merge_grant = grant.relay_id

    def merge_claim(self, *, sender=PLANNER, repo=None, head=None, branch=None, pr=None, target=None,
                    sender_check=_read_fixture_session, now_ms=None, restore_authorizer=None):
        from relay_engine import merges
        ctx = replace(self.ctx(sender), sender_check=sender_check)
        return merges.merge_claim(self.conn, ctx,
                                  self.repository if repo is None else repo, self.pr if pr is None else pr,
                                  self.head if head is None else head,
                                  self.head_branch if branch is None else branch,
                                  self.target_branch if target is None else target,
                                  self.clock if now_ms is None else now_ms,
                                  restore_authorizer=restore_authorizer)

    def assert_refused(self, code, **kwargs):
        from relay_engine import merges
        before = self.conn.total_changes
        with self.assertRaises(merges.MergeClaimRefused) as error:
            self.merge_claim(**kwargs)
        self.assertEqual(error.exception.code, code)
        self.assertEqual(self.conn.total_changes, before)
        self.assertFalse(self.conn.in_transaction)

    def bind_branch(self, branch, *, seat=IMPL, repo=None):
        repo = self.repository if repo is None else repo
        answer = self.act(seat=seat, repo=repo, branch=branch)
        self.assertEqual(answer.outcome, 'allow', answer)
        return self.conn.execute(
            'SELECT bundle_id FROM branch_bindings WHERE repository_id=? AND branch=? AND seat_id=?',
            (repo, branch, seat.seat_id)).fetchone()[0]

    def bind_other_bundle(self, branch, *, owner=PLANNER, holder=IMPL, repo=None):
        repo = self.repository if repo is None else repo
        from relay_engine.tests.test_slips import with_repo
        self.submit(draft(to=ORCH.address, bundle='second-work'), owner)
        operator = submit.SeatRef('operator', 'operator', 'operator', None, PROJECT)
        grant = self.submit(with_repo(draft(kind='IMPL', needs='act', bundle='second-work',
                                            to=holder.address), 'bivpak' if repo == self.repository else 'other'),
                            operator)
        other = self.bind_branch(branch, seat=holder, repo=repo)
        self.assertEqual(other, self.relay(grant.relay_id)['bundle_id'])
        self.assertNotEqual(other, self.bundle_id)
        self.assertEqual(self.conn.execute('SELECT team_instance_id FROM bundles WHERE id=?',
                                           (other,)).fetchone(), (owner.team_instance_id,))
        return other

    def expect_binding(self, branch, pr, bundle, *, sender=PLANNER):
        if bundle is None:
            self.assert_refused('head-branch-unbound', branch=branch, pr=pr, sender=sender)
            return
        claim = self.merge_claim(branch=branch, pr=pr, sender=sender)
        self.assertEqual(self.conn.execute(
            'SELECT bundle_id, head_branch, pr FROM merge_claims WHERE id=?', (claim,)).fetchone(),
            (bundle, branch, pr))

    def test_full_ref_binding_full_request(self):
        self.bind_branch('refs/heads/x')
        for pr, caller in enumerate(('new', 'api'), 31):
            with self.subTest(caller=caller):
                self.expect_binding('refs/heads/x', pr, self.bundle_id)

    def test_full_ref_binding_old_short_request(self):
        self.bind_branch('refs/heads/x')
        self.expect_binding('x', 31, None)

    def test_short_binding_cases(self):
        self.bind_branch('x')
        self.expect_binding('x', 31, self.bundle_id)
        self.expect_binding('refs/heads/x', 32, None)

    def test_duplicate_spellings_one_bundle(self):
        for branch in ('x', 'refs/heads/x'):
            self.assertEqual(self.bind_branch(branch), self.bundle_id)
        self.expect_binding('x', 31, self.bundle_id)
        self.expect_binding('refs/heads/x', 32, self.bundle_id)

    def test_conflicting_spellings_one_team(self):
        self.bind_branch('x')
        self.bind_other_bundle('refs/heads/x')
        for pr, branch in enumerate(('x', 'refs/heads/x'), 31):
            with self.subTest(branch=branch):
                self.expect_binding(branch, pr, None)

    def test_conflicting_spellings_two_teams(self):
        self.bind_branch('x')
        self.bind_other_bundle('refs/heads/x', owner=OTHER, holder=SECOND)
        for pr, (branch, sender) in enumerate((('x', PLANNER), ('refs/heads/x', OTHER)), 31):
            with self.subTest(branch=branch):
                self.expect_binding(branch, pr, None, sender=sender)

    def test_closed_rows(self):
        self.bind_branch('x')
        self.bind_branch('closed-only')
        other = self.bind_other_bundle('refs/heads/x')
        with self.conn:
            self.conn.execute('UPDATE bundles SET closed_at=? WHERE id=?', (self.clock, self.bundle_id))
        self.expect_binding('x', 31, None)
        self.expect_binding('refs/heads/x', 32, other)
        self.expect_binding('closed-only', 33, None)

    def test_literal_names(self):
        ordinary, literal = 'refs/heads/x', 'refs/heads/refs/heads/x'
        self.bind_branch(ordinary)
        for pr, (caller, name, bundle) in enumerate((
                ('new', literal, None), ('old', ordinary, self.bundle_id),
                ('api', ordinary, self.bundle_id), ('api', literal, None)), 31):
            with self.subTest(caller=caller, name=name, both=False):
                self.expect_binding(name, pr, bundle)
        other = self.bind_other_bundle(literal)
        for pr, (caller, name, bundle) in enumerate((
                ('new', literal, other), ('api', literal, other), ('old', ordinary, self.bundle_id)), 35):
            with self.subTest(caller=caller, name=name, both=True):
                self.expect_binding(name, pr, bundle)

    def test_raw_head_refused(self):
        self.expect_binding('HEAD', 31, None)
        self.bind_branch('HEAD')
        self.expect_binding('HEAD', 32, None)

    def test_refs_heads_head_exact(self):
        self.bind_branch('HEAD')
        self.expect_binding('refs/heads/HEAD', 31, None)
        named = self.bind_other_bundle('refs/heads/HEAD')
        self.expect_binding('refs/heads/HEAD', 32, named)

    def test_repository_order(self):
        self.assert_refused('repository-unknown', repo='unregistered', branch='HEAD')

    def test_repository_isolation(self):
        self.bind_branch('x')
        self.assert_refused('head-branch-unbound', repo='repo-2', branch='x', pr=31)
        self.bind_other_bundle('refs/heads/x', repo='repo-2')
        self.expect_binding('x', 32, self.bundle_id)

    def test_wrong_team_not_planner(self):
        self.assert_refused('not-planner', sender=OTHER)

    def test_conflict_before_reuse(self):
        claim = self.merge_claim()
        self.bind_other_bundle('refs/heads/work')
        self.assert_refused('head-branch-unbound')
        self.assertEqual(self.conn.execute(
            'SELECT state, bundle_id FROM merge_claims WHERE id=?', (claim,)).fetchone(),
            ('open', self.bundle_id))

    def test_identical_retry_reuses(self):
        claim = self.merge_claim()
        before = self.conn.total_changes
        self.assertEqual(self.merge_claim(), claim)
        self.assertEqual(self.conn.total_changes, before)

    def test_merge_claim_files_request(self):
        claims.assign_reviewer(self.conn, PLANNER.team_instance_id, SECOND.seat_id,
                               'operator', self.clock, surface='page')
        def granting_rows():
            return (self.counts()['relays'],
                    self.conn.execute('SELECT count(*) FROM merge_claims').fetchone()[0],
                    self.conn.execute('SELECT count(*) FROM verification_requests').fetchone()[0],
                    len(self.events('claim-recorded')))

        before = granting_rows()
        record = approvals.record
        observed = []
        injected = OSError('fail in the granting turn after the filer')

        def record_or_stop(conn, project_id, kind, payload, **kwargs):
            if kind == 'claim-recorded':
                claim_id = payload['claim_relay_id']
                observed.append((conn.in_transaction, self.relay(claim_id)['sender_special']))
                raise injected
            return record(conn, project_id, kind, payload, **kwargs)

        with mock.patch.object(approvals, 'record', side_effect=record_or_stop):
            with self.assertRaises(Exception) as caught:
                self.merge_claim()
        chain = caught.exception
        while chain is not None and chain is not injected:
            chain = chain.__cause__
        self.assertIs(chain, injected)
        self.assertEqual(observed, [(True, 'system')])
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(granting_rows(), before)

        claim_ms = self.clock + 100
        claim_id = self.merge_claim(now_ms=claim_ms)
        relay = self.relay(claim_id)
        self.assertEqual(relay['created_at'], claim_ms)
        self.assertEqual(self.conn.execute(
            'SELECT created_at FROM merge_claims WHERE id = ?', (claim_id,)).fetchone(), (claim_ms,))
        self.assertEqual(granting_rows(), tuple(value + 1 for value in before))
        self.assertEqual((relay['kind'], relay['needs'], relay['sender_special'], relay['bundle_id']),
                         ('REVIEW', 'review', 'system', self.bundle_id))
        self.assertEqual(self.conn.execute(
            'SELECT seat_id FROM recipients WHERE relay_id = ? AND role = ?',
            (claim_id, 'to')).fetchall(), [(SECOND.seat_id,)])
        row = self.conn.execute(
            'SELECT artifact, kind, snapshot_handle, snapshot_request_relay_id, content_sha256,'
            ' request_relay_id, reviewer_seat_id FROM verification_requests WHERE claim_relay_id = ?',
            (claim_id,)).fetchall()
        self.assertEqual(row, [('merge', 'merge', None, None, None, claim_id, SECOND.seat_id)])
        body = self.conn.execute('SELECT body FROM bodies WHERE relay_id = ?', (claim_id,)).fetchone()[0]
        self.assertIn(claims.CLAIM_CHECKS['merge'][0].encode(), body)
        before = self.conn.total_changes
        self.assertEqual(self.merge_claim(), claim_id)
        self.assertEqual(self.conn.total_changes, before)

    def test_merge_claim_busy_at_begin_never_checks_session_or_writes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = directory + '/merge.db'
            writer = sqlite3.connect(path)
            caller = sqlite3.connect(path, timeout=0)
            try:
                self.conn.backup(writer)
                writer.execute('BEGIN IMMEDIATE')
                sender_check = mock.Mock(side_effect=_read_fixture_session)
                filer = mock.Mock(wraps=submit.file_system_review_request)
                trace = []
                caller.set_trace_callback(trace.append)
                with mock.patch.object(self, 'conn', caller), mock.patch.object(
                        submit, 'file_system_review_request', filer):
                    with self.assertRaises(errors.EngineError) as refused:
                        self.merge_claim(sender_check=sender_check)
                self.assertEqual(refused.exception.code, 'E-STORE-BUSY')
                self.assertIn('BEGIN IMMEDIATE', [sql.strip().upper() for sql in trace])
                sender_check.assert_not_called()
                filer.assert_not_called()
                self.assertEqual(caller.total_changes, 0)
                self.assertFalse(caller.in_transaction)
            finally:
                caller.close()
                writer.close()

    def test_merge_claim_refuses_stale_session_before_write(self):
        fault = errors.error_for('E-SENDER-NOT-CURRENT', reason='session_not_current')
        seen = []

        def stale(conn):
            seen.append(conn.in_transaction)
            raise fault

        before = self.conn.total_changes
        with self.assertRaises(errors.EngineError) as refused:
            self.merge_claim(sender_check=stale)
        self.assertEqual(refused.exception.code, fault.code)
        self.assertEqual(seen, [True])
        self.assertEqual(self.conn.total_changes, before)
        self.assertFalse(self.conn.in_transaction)

    def test_merge_claim_propagates_denied_sender_sql_as_fault(self):
        before = self.conn.total_changes

        def write(conn):
            conn.execute('CREATE TABLE sender_check_probe (value TEXT)').close()

        with self.assertRaises(sqlite3.DatabaseError):
            self.merge_claim(sender_check=write)
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.conn.total_changes, before)
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE name = 'sender_check_probe'").fetchone())

    def test_merge_claim_restores_caller_authorizer(self):
        def authorizer(action, table, column, database, trigger):
            if action == sqlite3.SQLITE_READ and table == 'findings':
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        self.conn.set_authorizer(authorizer)
        self.addCleanup(self.conn.set_authorizer, None)
        with mock.patch.object(submit, 'run_sender_check', wraps=submit.run_sender_check) as check, \
                mock.patch.object(submit, 'file_system_review_request',
                                  wraps=submit.file_system_review_request) as filer:
            claim_id = self.merge_claim(restore_authorizer=authorizer)
        self.assertIs(check.call_args.kwargs['restore_authorizer'], authorizer)
        self.assertIs(filer.call_args.kwargs['restore_authorizer'], authorizer)
        self.assertIsNone(filer.call_args.args[1].sender_check)
        with self.assertRaises(sqlite3.DatabaseError):
            self.conn.execute('SELECT * FROM findings')
        self.assertEqual(self.relay(claim_id)['sender_special'], 'system')

        def assert_authorizer():
            with self.assertRaises(sqlite3.DatabaseError) as rejected:
                self.conn.execute('SELECT count(*) FROM findings').close()
            self.assertEqual(rejected.exception.sqlite_errorcode, sqlite3.SQLITE_AUTH)

        with self.subTest(path='same-head'):
            self.assertEqual(self.merge_claim(restore_authorizer=authorizer), claim_id)
            assert_authorizer()

        self.restore()
        self.conn.set_authorizer(authorizer)
        record = approvals.record

        def observe_close(conn, project, kind, payload, **kwargs):
            if kind == 'merge-claim-closed':
                self.assertEqual(payload['reason'], 'withdrawn')
                assert_authorizer()
            return record(conn, project, kind, payload, **kwargs)

        with self.subTest(path='cut-successor'), \
                mock.patch.object(approvals, 'record', side_effect=observe_close) as records:
            self.assertNotEqual(self.merge_claim(restore_authorizer=authorizer), claim_id)
            self.assertIn('merge-claim-closed', [call.args[2] for call in records.call_args_list])
            assert_authorizer()

    def test_merge_claim_refuses_missing_session_check(self):
        before = self.conn.total_changes
        with self.assertRaises(errors.EngineError):
            self.merge_claim(sender_check=None)
        self.assertEqual(self.conn.total_changes, before)
        self.assertFalse(self.conn.in_transaction)

    def test_merge_claim_refuses_reviewer_address_bound_to_other_seat(self):
        original = self.directory.resolve

        def misroute(address, sender):
            return SECOND if address == REVIEWER.address else original(address, sender)

        with mock.patch.object(self.directory, 'resolve', side_effect=misroute):
            self.assert_refused('no-reviewer')

    def test_claim_recorded_carries_merge_identity(self):
        claim_id = self.merge_claim()
        event, = [event for event in self.events('claim-recorded')
                  if event.payload['claim_relay_id'] == claim_id]
        payload = event.payload
        self.assertEqual(payload['kind'], 'merge')
        self.assertEqual(payload['body_sha256'], self.relay(claim_id)['body_sha256'])
        self.assertEqual(payload['request_relay_id'], claim_id)
        self.assertEqual(payload['reviewer_seat_id'], REVIEWER.seat_id)
        self.assertEqual(payload['merge_claim'], {
            'repository_id': self.repository, 'bundle_id': self.bundle_id, 'pr': self.pr,
            'head': self.head, 'head_branch': self.head_branch, 'target_branch': self.target_branch,
            'claimer_seat_id': PLANNER.seat_id, 'measured_by': 'seat-supplied',
        })

    def test_merge_claim_bundle_from_binding(self):
        self.assert_refused('head-branch-unbound', branch='unbound')
        self.assert_refused('not-planner', sender=OTHER)
        claim_id = self.merge_claim()
        row = self.conn.execute('SELECT bundle_id, repository_id, pr, head, head_branch, target_branch,'
                                ' claimer_seat_id, measured_by FROM merge_claims WHERE id = ?',
                                (claim_id,)).fetchone()
        self.assertEqual(row, (self.bundle_id, self.repository, self.pr, self.head, self.head_branch,
                               self.target_branch, PLANNER.seat_id, 'seat-supplied'))

    def test_merge_claim_refusals(self):
        self.assert_refused('repository-unknown', repo='unregistered')
        self.conn.execute("UPDATE seats SET state='stood-down' WHERE id=?", (ORCH.seat_id,))
        self.conn.commit()
        self.assert_refused('no-orchestrator')

    def stand_down_reviewer(self):
        self.conn.execute("UPDATE seats SET state='stood-down' WHERE id=?", (REVIEWER.seat_id,))
        self.conn.commit()

    def assert_stale_no_reviewer(self, claim, *, pr, target, reviewer):
        key = f'plain-{claim}'
        events_before = len(self.events('apply-stale'))
        self.assertEqual(self.conn.execute(
            'SELECT reviewer_seat_id FROM verification_requests WHERE claim_relay_id=?',
            (claim,)).fetchone(), (reviewer,))
        outcome = merges.operator_go_ahead(
            self.conn, claim, self.repository, pr, self.head, target, 'operator',
            self.clock, surface='page', apply_key=key)
        self.assertEqual((outcome.status, outcome.stale_pin), ('stale', 'no_reviewer'))
        events = self.events('apply-stale')
        self.assertEqual(len(events), events_before + 1)
        self.assertEqual((events[-1].payload['apply_key'], events[-1].payload['stale_pin']),
                         (key, 'no_reviewer'))
        self.assertEqual(self.conn.execute(
            'SELECT status, stale_pin, receipt_id FROM apply_outcomes WHERE apply_key=?',
            (key,)).fetchall(), [('stale', 'no_reviewer', outcome.receipt_id)])
        self.assertEqual(self.conn.execute(
            'SELECT reviewer_seat_id FROM verification_requests WHERE claim_relay_id=?',
            (claim,)).fetchone(), (reviewer,))
        self.assertIsNone(self.conn.execute(
            'SELECT slip_id FROM merge_intents WHERE claim_id=?', (claim,)).fetchone())
        self.assertIsNone(self.conn.execute(
            'SELECT id FROM slips WHERE issued_in=?', (claim,)).fetchone())
        self.assertIn(claim, [item.claim_id for item in self.pending()])

    def assert_operator_waiver_lands(self, claim):
        outcome = merges.operator_go_ahead_without_review(
            self.conn, claim, self.repository, self.pr, self.head, self.target_branch,
            'pending', (), 'operator accepts the check', 'operator',
            self.clock, surface='page', apply_key=f'waive-{claim}')
        self.assertEqual(outcome.status, 'applied')
        slip_id, = self.live_merge_slips()
        answer = self.merge_effect_answer(target=self.target_branch)
        self.assertEqual((answer.outcome, answer.slip_id), ('allow', slip_id))

    def test_no_reviewer_claim_goes_to_operator(self):
        self.stand_down_reviewer()
        claim = self.merge_claim()
        relay = self.relay(claim)
        self.assertEqual((relay['kind'], relay['needs'], relay['sender_special']),
                         ('SITREP', 'none', 'system'))
        self.assertEqual(self.conn.execute(
            "SELECT seat_id FROM recipients WHERE relay_id=? AND role='to'", (claim,)
        ).fetchall(), [(ORCH.seat_id,)])
        self.assertEqual(self.conn.execute(
            'SELECT reviewer_seat_id,request_relay_id FROM verification_requests '
            'WHERE claim_relay_id=?', (claim,)).fetchone(), (None, None))
        self.assert_operator_pending(self.request_merge(claim))
        self.assertEqual(self.request_count(claim), 1)
        self.assertIsNone(self.conn.execute(
            'SELECT slip_id FROM merge_intents WHERE claim_id=?', (claim,)).fetchone())
        self.assertEqual(self.live_merge_slips(), ())
        self.assertEqual([row.claim_id for row in self.pending()], [claim])
        self.assert_operator_waiver_lands(claim)

    def test_no_reviewer_plain_go_ahead_refused(self):
        self.stand_down_reviewer()
        claim = self.merge_claim()
        self.assert_operator_pending(self.request_merge(claim))
        self.assert_stale_no_reviewer(claim, pr=self.pr, target=self.target_branch, reviewer=None)
        self.assert_operator_waiver_lands(claim)

    def test_stood_down_reviewer_plain_go_ahead_refused(self):
        # Keep a non-null reviewer on both requests. Only the seat or team state changes.
        target = merges.RELEASE_BRANCH
        claims.assign_reviewer(self.conn, PLANNER.team_instance_id, SECOND.seat_id,
                               'operator', self.clock, surface='page')
        first = self.merge_claim(target=target)
        second = self.merge_claim(target=target, pr=self.pr + 1)
        for claim in (first, second):
            self.assert_operator_pending(self.request_merge(claim))
            self.assertIsNone(self.conn.execute(
                'SELECT slip_id FROM merge_intents WHERE claim_id=?', (claim,)).fetchone())
        self.conn.execute("UPDATE seats SET state='stood-down' WHERE id=?", (SECOND.seat_id,))
        self.conn.commit()
        with self.subTest(cause='stood-down seat'):
            self.assert_stale_no_reviewer(first, pr=self.pr, target=target, reviewer=SECOND.seat_id)
        self.conn.execute("UPDATE seats SET state='occupied' WHERE id=?", (SECOND.seat_id,))
        self.conn.execute('UPDATE team_instances SET closed_at=? WHERE id=?',
                          (self.clock, SECOND.team_instance_id))
        self.conn.commit()
        with self.subTest(cause='closed team'):
            self.assert_stale_no_reviewer(second, pr=self.pr + 1, target=target,
                                          reviewer=SECOND.seat_id)

    def test_new_head_closes_old_claim_first(self):
        old = self.merge_claim()
        relays_before = self.counts()['relays']
        new_head = 'b' * 40
        record = approvals.record
        fault = OSError('stop before recording the new claim')

        def record_until_new_claim(conn, project_id, kind, payload, **kwargs):
            if kind == 'claim-recorded':
                raise fault
            return record(conn, project_id, kind, payload, **kwargs)

        with mock.patch.object(approvals, 'record', side_effect=record_until_new_claim):
            with self.assertRaises(Exception) as stopped:
                self.merge_claim(head=new_head)
        cause = stopped.exception
        while cause is not None and cause is not fault:
            cause = cause.__cause__
        self.assertIs(cause, fault)
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.counts()['relays'], relays_before)
        self.assertEqual(self.conn.execute(
            'SELECT id, head, state, close_reason FROM merge_claims').fetchall(),
            [(old, self.head, 'closed', 'head-moved')])
        new = self.merge_claim(head=new_head)
        self.assertNotEqual(new, old)
        self.assertEqual(self.conn.execute(
            'SELECT head, state FROM merge_claims WHERE id = ?', (new,)).fetchone(),
            (new_head, 'open'))

    def test_filer_refusal_preserves_committed_head_moved_close(self):
        old = self.merge_claim()
        before = self.counts()['relays']
        fault = errors.error_for('E-SYSTEM-REVIEW-REFUSED', reason='fixture refuses new filing')
        with mock.patch.object(submit, 'file_system_review_request', side_effect=fault):
            with self.assertRaises(errors.EngineError) as refused:
                self.merge_claim(head='b' * 40)
        self.assertEqual(refused.exception.code, 'E-SYSTEM-REVIEW-REFUSED')
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.counts()['relays'], before)
        self.assertEqual(self.conn.execute(
            'SELECT id, state, close_reason FROM merge_claims').fetchall(),
            [(old, 'closed', 'head-moved')])
        self.assertEqual(self.conn.execute(
            "SELECT claim_relay_id FROM verification_requests WHERE kind = 'merge'").fetchall(),
            [(old,)])
        self.assertEqual([event.payload['claim_relay_id'] for event in self.events('claim-recorded')
                          if event.payload['kind'] == 'merge'], [old])

    def test_pr_closed_ends(self):
        from relay_engine import merges
        claim_id = self.merge_claim()
        before = self.conn.total_changes
        with self.assertRaises(ValueError):
            merges.pr_closed(self.conn, PLANNER.seat_id, claim_id, self.clock)
        self.assertEqual(self.conn.total_changes, before)
        merges.pr_closed(self.conn, ORCH.seat_id, claim_id, self.clock)
        self.assertEqual(self.conn.execute(
            'SELECT state, close_reason, closed_at FROM merge_claims WHERE id = ?',
            (claim_id,)).fetchone(), ('closed', 'pr-closed', self.clock))
        event, = self.events('merge-claim-closed')
        self.assertEqual(event.payload['claim_id'], claim_id)
        self.assertEqual(event.payload['reason'], 'pr-closed')

    def request_merge(self, claim, seat=ORCH):
        return merges.merge_request(self.conn, seat.seat_id, claim, self.clock)

    def pending(self):
        return merges.operator_pending(self.conn, PROJECT)

    def request_count(self, claim):
        return self.conn.execute(
            'SELECT count(*) FROM merge_requests WHERE claim_id = ?', (claim,)).fetchone()[0]

    def live_merge_slips(self):
        return tuple(row.slip_id for row in slips.standing(self.conn, ORCH.seat_id, self.clock).slips
                     if row.kind == 'merge')

    def assert_operator_pending(self, answer):
        self.assertEqual((answer.outcome, answer.code, answer.unblocker, answer.slip_id),
                         ('held', 'authority.operator-pending', 'operator', None))
        self.assertEqual(answer.reason, errors.error_for('E-AUTHORITY-OPERATOR-PENDING').cause)

    def restore(self):
        restore_cancel.cancel_all(self.conn, PROJECT, 'task5-restore', self.clock)

    def release_restore(self):
        restore_cancel.release(self.conn, PROJECT, 'operator', self.clock, surface='page')

    def test_orchestrator_request_issues_for_v3(self):
        claim = self.merge_claim()
        answer = self.request_merge(claim)
        event, = self.events('merge-requested')
        self.assertEqual(approvals.event_subject(event.kind, event.payload), claim)
        sid, = self.live_merge_slips()
        self.assertEqual(self.conn.execute(
            'SELECT issued_in, seat_id, issuer_seat_id FROM slips WHERE id = ?', (sid,)).fetchone(),
            (claim, ORCH.seat_id, ORCH.seat_id))
        self.assertEqual(self.conn.execute(
            'SELECT source, waive, slip_id FROM merge_intents WHERE claim_id = ?', (claim,)).fetchone(),
            ('orchestrator', 0, sid))
        effect = slips.Effect('pr-merge', self.repository, pr=self.pr, head=self.head,
                              target=self.target_branch)
        self.assertEqual(answer, slips.act(self.conn, ORCH.seat_id, effect, self.clock, digest=None))
        before = self.conn.total_changes
        self.assertEqual(self.request_merge(claim), answer)
        self.assertEqual(self.conn.total_changes, before)
        release = self.merge_claim(pr=self.pr + 1, target='main')
        self.assert_operator_pending(self.request_merge(release))
        self.assertEqual(self.request_count(release), 1)
        self.assertEqual(self.live_merge_slips(), (sid,))

    def test_merge_request_only_orchestrator(self):
        claim = self.merge_claim()
        before = self.conn.total_changes
        for seat in (PLANNER, IMPL):
            with self.subTest(seat=seat):
                answer = self.request_merge(claim, seat)
                self.assertEqual((answer.outcome, answer.code), ('deny', 'authority.not-issuer'))
                self.assertEqual(answer.reason, strings.render('authority-not-issuer'))
                self.assertEqual(self.conn.total_changes, before)

    def test_merge_request_closed_without_request(self):
        claim = self.merge_claim()
        merges.pr_closed(self.conn, ORCH.seat_id, claim, self.clock)
        before = self.conn.total_changes
        answer = self.request_merge(claim)
        self.assertEqual((answer.outcome, answer.code), ('deny', 'authority.slip-missing'))
        self.assertEqual(answer.reason, strings.render('authority-state', state='closed'))
        self.assertEqual(self.conn.total_changes, before)

    def test_merge_request_during_restore_hold(self):
        cut = self.merge_claim()
        self.restore()
        held = self.merge_claim(pr=self.pr + 1)
        self.assert_operator_pending(self.request_merge(held))
        self.assertEqual([row.claim_id for row in self.pending()], [held])
        self.assertIsNone(self.conn.execute(
            'SELECT id FROM slips WHERE issued_in = ?', (held,)).fetchone())
        self.release_restore()
        new = self.merge_claim(pr=self.pr + 2)
        self.request_merge(new)
        sid, = self.live_merge_slips()
        self.assert_operator_pending(self.request_merge(cut))
        self.assertEqual(self.request_count(cut), 1)
        self.assertEqual(self.live_merge_slips(), (sid,))
        self.assertEqual({row.claim_id for row in self.pending()}, {held, cut})

    def test_operator_pending_lists_and_clears(self):
        old = self.merge_claim(target='refs/heads/main')
        answer = self.request_merge(old)
        self.assert_operator_pending(answer)
        before = self.conn.total_changes
        self.assertEqual(self.request_merge(old), answer)
        self.assertEqual(self.conn.total_changes, before)
        self.assertEqual(self.pending(), [
            merges.OperatorPendingItem(old, self.repository, self.pr, self.head,
                                       'refs/heads/main', self.clock)])
        moved = self.merge_claim(head='b' * 40, target='main')
        self.assertEqual(self.pending(), [])
        self.assert_operator_pending(self.request_merge(moved))
        self.assertEqual([item.claim_id for item in self.pending()], [moved])
        merges.pr_closed(self.conn, ORCH.seat_id, moved, self.clock)
        self.assertEqual(self.pending(), [])

    def record_operator_go_ahead(self, claim, *, waive=False, shown=()):
        with self.conn:
            self.conn.execute('BEGIN IMMEDIATE').close()
            sid = merges._record_go_ahead(
                self.conn, claim, waive=waive, shown_findings=shown,
                words='fixture operator waiver' if waive else None,
                surface='page', apply_key=f'fixture-{claim}', arguments_sha256='1' * 64,
                now_ms=self.clock)
            self.assertTrue(self.conn.in_transaction)
            approvals.commit(self.conn)
        return sid

    def merge_effect_answer(self, *, target='v3', head=None, seat=ORCH):
        effect = slips.Effect('pr-merge', self.repository, pr=self.pr,
                              head=self.head if head is None else head, target=target)
        return slips.act(self.conn, seat.seat_id, effect, self.clock, digest=None)

    def report_slip(self, *, pr=None, target=None):
        claim = self.merge_claim(pr=pr, target=target)
        answer = self.request_merge(claim)
        self.assertIsNotNone(answer.slip_id)
        return claim, answer.slip_id

    def report_landed(self, sid, base, *, commit='c' * 40, seat=ORCH):
        return merges.merged(self.conn, seat.seat_id, sid, commit, base, self.clock)

    def report_state(self, sid):
        return self.conn.execute(
            'SELECT state, end_reason, ended_at, revision FROM slips WHERE id=?', (sid,)).fetchone()

    def assert_report_consumed(self, claim, sid):
        self.assertEqual(self.report_state(sid), ('consumed', 'merged', self.clock, 2))
        self.assertEqual(self.conn.execute(
            'SELECT state, close_reason, closed_at FROM merge_claims WHERE id=?', (claim,)).fetchone(),
            ('closed', 'merged', self.clock))
        self.assertEqual(self.conn.execute(
            'SELECT event, at, by_seat_id, detail FROM slip_events WHERE slip_id=? AND revision=2',
            (sid,)).fetchall(), [('consume', self.clock, ORCH.seat_id, 'merged')])
        closed, = [entry for entry in self.events('merge-claim-closed')
                   if entry.payload['claim_id'] == claim]
        self.assertEqual((closed.payload['reason'], closed.payload['by_principal']),
                         ('merged', ORCH.seat_id))
        return closed

    def report_alarm_rows(self, sid):
        rows = self.conn.execute(
            'SELECT project_id, pr, merge_commit, target, measured_base, recorded_at'
            ' FROM merge_alarms WHERE slip_id=?', (sid,)).fetchall()
        outbox = self.conn.execute(
            'SELECT project_id, subkind, seat_id, pr, merge_commit, allowed_target, landed_target,'
            ' committed_at_ms FROM lifecycle_outbox WHERE slip_id=?', (sid,)).fetchall()
        return rows, outbox

    def assert_report_rang(self, sid, pr):
        event, = [entry for entry in self.events('merge-target-changed')
                  if entry.payload['slip_id'] == sid]
        self.assertEqual(event.payload, dict(slip_id=sid, pr=pr, merge_commit='c' * 40,
                                             target='v3', measured_base='main', recorded_at=self.clock))
        rows, outbox = self.report_alarm_rows(sid)
        self.assertEqual(rows, [(PROJECT, pr, 'c' * 40, 'v3', 'main', self.clock)])
        self.assertEqual(outbox, [(PROJECT, 'merge_target_changed', ORCH.seat_id, pr,
                                  'c' * 40, 'v3', 'main', self.clock)])
        return event

    def test_merged_consumes(self):
        self.assign_merge_reviewer()
        claim, sid = self.report_slip()
        self.verify_merge_claim(claim)
        self.verify_merge_claim(self.merge_report())
        self.assertEqual(self.merge_effect_answer().outcome, 'allow')
        before = self.conn.total_changes
        with self.assertRaises(ValueError):
            self.report_landed(sid, 'v3', seat=PLANNER)
        self.assertEqual(self.conn.total_changes, before)
        self.assertEqual(self.report_landed(sid, 'v3'), 'consumed-on-target')
        self.assert_report_consumed(claim, sid)
        denied = self.merge_effect_answer()
        self.assertEqual((denied.outcome, denied.code, denied.slip_id),
                         ('deny', 'authority.slip-invalid', sid))

    def test_merged_on_other_base_rings(self):
        claim, sid = self.report_slip()
        self.assertEqual(self.report_landed(sid, 'main'), 'consumed-target-changed')
        closed = self.assert_report_consumed(claim, sid)
        alarm = self.assert_report_rang(sid, self.pr)
        self.assertEqual(alarm.number, closed.number + 1)

    def test_merged_on_slip_target_consumes_quietly(self):
        claim, sid = self.report_slip()
        self.assertEqual(self.report_landed(sid, 'v3'), 'consumed-on-target')
        self.assert_report_consumed(claim, sid)
        self.assertEqual(self.events('merge-target-changed'), [])
        self.assertEqual(self.report_alarm_rows(sid), ([], []))

    def test_merge_report_compares_target_exactly(self):
        for offset, (base, changed) in enumerate((
            ('v3', False), ('refs/heads/v3', False), ('heads/v3', True),
        )):
            with self.subTest(base=base):
                pr = self.pr + offset
                claim, sid = self.report_slip(pr=pr)
                self.assertEqual(self.report_landed(sid, base),
                                 'consumed-target-changed' if changed else 'consumed-on-target')
                self.assert_report_consumed(claim, sid)
                rows, outbox = self.report_alarm_rows(sid)
                self.assertEqual(rows, [(PROJECT, pr, 'c' * 40, 'v3', base, self.clock)]
                                 if changed else [])
                self.assertEqual(outbox, [(PROJECT, 'merge_target_changed', ORCH.seat_id,
                                          pr, 'c' * 40, 'v3', base, self.clock)] if changed else [])

    def test_second_report_writes_nothing(self):
        for pr, (first, second, outcome) in enumerate(
            (('v3', 'main', 'consumed-on-target'), ('main', 'v3', 'consumed-target-changed')),
            start=self.pr,
        ):
            with self.subTest(first=first):
                claim, sid = self.report_slip(pr=pr)
                self.assertEqual(self.report_landed(sid, first), outcome)
                self.assert_report_consumed(claim, sid)
                original = self.report_alarm_rows(sid)
                before = self.conn.total_changes
                self.assertEqual(self.report_landed(sid, second, commit='d' * 40), 'already-reported')
                self.assertEqual(self.conn.total_changes, before)
                self.assertEqual(self.report_alarm_rows(sid), original)

    def test_report_after_end_rings_without_permission(self):
        old_claim, ended = self.report_slip()
        self.assertNotEqual(self.merge_claim(head='b' * 40), old_claim)
        _, revoked = self.report_slip(pr=self.pr + 1)
        self.restore()
        for sid, pr, state in ((ended, self.pr, 'ended'), (revoked, self.pr + 1, 'revoked')):
            with self.subTest(state=state):
                original = self.report_state(sid)
                self.assertEqual(original[0], state)
                count = self.conn.total_changes
                closed = self.events('merge-claim-closed')
                self.assertEqual(self.report_landed(sid, 'v3'), 'nothing-to-record')
                self.assertEqual(self.conn.total_changes, count)
                self.assertEqual(self.report_landed(sid, 'main'), 'alarm-only')
                self.assert_report_rang(sid, pr)
                self.assertEqual(self.report_state(sid), original)
                self.assertEqual(self.events('merge-claim-closed'), closed)
                count = self.conn.total_changes
                self.assertEqual(self.report_landed(sid, 'v3'), 'already-reported')
                self.assertEqual(self.conn.total_changes, count)

    def test_declarations_one_class(self):
        path = Path(self.conn.execute('PRAGMA database_list').fetchone()[2])
        attach_renderer(self, PROJECT, path)
        ended_claim, ended = self.report_slip()
        self.assertNotEqual(self.merge_claim(head='b' * 40), ended_claim)
        live_claim, live = self.report_slip(pr=self.pr + 1)
        chain = approval_seal.current_chain(PROJECT)
        append = lifecycle_outbox.append_merge_alarm_row

        for claim, sid, kinds in (
            (live_claim, live, ('merge-claim-closed', 'merge-target-changed')),
            (ended_claim, ended, ('merge-target-changed',)),
        ):
            with self.subTest(kinds=kinds):
                before = approvals.events_after(self.conn, PROJECT, chain, -1)[-1].number
                original = self.report_state(sid)
                claim_before = self.conn.execute(
                    'SELECT state, close_reason FROM merge_claims WHERE id=?', (claim,)).fetchone()
                reservations = []

                def append_then_stop(conn, **kwargs):
                    append(conn, **kwargs)
                    self.assertTrue(conn.in_transaction)
                    self.assertEqual(len(self.report_alarm_rows(sid)[1]), 1)
                    reservations.extend(approval_seal.reservations_above(PROJECT, chain, before))
                    raise OSError('fixture failed after real alarm outbox append')

                with mock.patch.object(lifecycle_outbox, 'append_merge_alarm_row',
                                       side_effect=append_then_stop):
                    with self.assertRaisesRegex(approvals.RecordsFault, 'authority.change-failed'):
                        self.report_landed(sid, 'main')
                self.assertEqual(tuple(entry.kind for entry in reservations), kinds)
                self.assertEqual(reservations[0].declared_kinds, kinds)
                self.assertEqual({approvals.KINDS[entry.kind] for entry in reservations}, {'removing'})
                self.assertEqual(reservations[-1].subject, sid)
                self.assertEqual(self.report_state(sid), original)
                self.assertEqual(self.conn.execute(
                    'SELECT state, close_reason FROM merge_claims WHERE id=?', (claim,)).fetchone(),
                    claim_before)
                self.assertEqual(self.report_alarm_rows(sid), ([], []))
                self.assertEqual([e.kind for e in approvals.events_after(self.conn, PROJECT, chain, before)],
                                 ['void'] * len(kinds))
                self.assertFalse(self.conn.in_transaction)

    def stop_and_start_report(self, sid, base, stopped_kind, declared, reserved, *, invalid_payload=None, measured_base=None):
        chain = approval_seal.current_chain(PROJECT)
        before = approvals.events_after(self.conn, PROJECT, chain, -1)[-1].number
        write, record = approvals._write_event, approvals.record

        def stop(conn, project, chain_id, number, kind, body):
            if kind == stopped_kind:
                raise SystemExit('fixture stopped after report reservation')
            return write(conn, project, chain_id, number, kind, body)

        def record_payload(conn, project, kind, payload, **kwargs):
            if kind == 'merge-target-changed':
                payload = {**payload, 'recorded_at': self.clock, **(invalid_payload or {})}
                if measured_base is not None:
                    payload['measured_base'] = measured_base
            return record(conn, project, kind, payload, **kwargs)

        with mock.patch.object(approvals, '_write_event', side_effect=stop):
            with mock.patch.object(approvals, 'record', side_effect=(
                record_payload if invalid_payload or measured_base is not None else record
            )):
                with self.assertRaisesRegex(SystemExit, 'fixture stopped after report reservation'):
                    self.report_landed(sid, base)
        self.assertEqual(approvals.events_after(self.conn, PROJECT, chain, before), ())
        self.assertEqual(self.report_alarm_rows(sid), ([], []))
        pending = approval_seal.reservations_above(PROJECT, chain, before)
        self.assertEqual(tuple(entry.kind for entry in pending), reserved)
        self.assertEqual(pending[0].declared_kinds, declared)
        if invalid_payload:
            for key, value in invalid_payload.items():
                self.assertEqual(pending[-1].payload[key], value)

        path = Path(self.conn.execute('PRAGMA database_list').fetchone()[2])
        records_support.crash(self)
        attach_renderer(self, PROJECT, path)
        changes = self.conn.total_changes
        result = records_support.StoreSteps(self).start(PROJECT)
        self.assertEqual(result.numbers, tuple(entry.number for entry in pending))
        if invalid_payload:
            self.assertEqual(self.conn.total_changes, changes)
        return result

    def test_stopped_on_target_report_rolls_forward(self):
        self.assign_merge_reviewer()
        claim, sid = self.report_slip()
        self.verify_merge_claim(claim)
        self.verify_merge_claim(self.merge_report())
        self.assertEqual(self.merge_effect_answer().outcome, 'allow')
        kinds = ('merge-claim-closed',)
        result = self.stop_and_start_report(sid, 'v3', kinds[0], kinds, kinds)
        self.assertEqual(result.outcome, 'rolled-forward')
        self.assert_report_consumed(claim, sid)
        self.assertEqual(self.report_alarm_rows(sid), ([], []))
        denied = self.merge_effect_answer()
        self.assertEqual((denied.outcome, denied.code, denied.slip_id),
                         ('deny', 'authority.slip-invalid', sid))
        changes = self.conn.total_changes
        self.assertEqual(self.report_landed(sid, 'v3'), 'already-reported')
        self.assertEqual(self.conn.total_changes, changes)

    def test_stopped_changed_report_rolls_forward(self):
        claim, sid = self.report_slip()
        kinds = ('merge-claim-closed', 'merge-target-changed')
        result = self.stop_and_start_report(sid, 'main', kinds[1], kinds, kinds)
        self.assertEqual(result.outcome, 'rolled-forward')
        closed = self.assert_report_consumed(claim, sid)
        self.assertEqual(self.assert_report_rang(sid, self.pr).number, closed.number + 1)

    def test_stopped_report_restores_exact_branch_alarm(self):
        claim, sid = self.report_slip()
        kinds = ('merge-claim-closed', 'merge-target-changed')
        # Reserve a measured heads/v3 alarm even if the report path regresses,
        # so this independently exercises the restore-side comparison.
        result = self.stop_and_start_report(sid, 'main', kinds[1], kinds, kinds,
                                            measured_base='heads/v3')
        self.assertEqual(result.outcome, 'rolled-forward')
        closed = self.assert_report_consumed(claim, sid)
        alarm, = [event for event in self.events('merge-target-changed')
                  if event.payload['slip_id'] == sid]
        self.assertEqual((alarm.payload['measured_base'], alarm.number), ('heads/v3', closed.number + 1))
        self.assertEqual(self.report_alarm_rows(sid),
                         ([(PROJECT, self.pr, 'c' * 40, 'v3', 'heads/v3', self.clock)],
                          [(PROJECT, 'merge_target_changed', ORCH.seat_id, self.pr,
                            'c' * 40, 'v3', 'heads/v3', self.clock)]))

    def test_stopped_alarm_after_end_rolls_forward(self):
        claim, sid = self.report_slip()
        self.assertNotEqual(self.merge_claim(head='b' * 40), claim)
        state = self.report_state(sid)
        self.assertEqual(state[:2], ('ended', 'head-moved'))
        kinds = ('merge-target-changed',)
        result = self.stop_and_start_report(sid, 'main', kinds[0], kinds, kinds)
        self.assertEqual(result.outcome, 'rolled-forward')
        self.assertEqual(self.report_state(sid), state)
        self.assert_report_rang(sid, self.pr)

    def assert_report_still_open(self, claim, sid, state):
        self.assertEqual(self.conn.execute(
            'SELECT state, close_reason, closed_at FROM merge_claims WHERE id=?', (claim,)).fetchone(),
            ('open', None, None))
        self.assertEqual(self.report_state(sid), state)
        self.assertEqual(self.report_alarm_rows(sid), ([], []))
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM slip_events WHERE slip_id=? AND event='consume'", (sid,)
        ).fetchone(), (0,))

    def test_stopped_partial_changed_report_voids(self):
        claim, sid = self.report_slip()
        state = self.report_state(sid)
        kinds = ('merge-claim-closed', 'merge-target-changed')
        result = self.stop_and_start_report(sid, 'main', kinds[0], kinds, kinds[:1])
        self.assertEqual(result.outcome, 'voided')
        self.assert_report_still_open(claim, sid, state)

    def test_stopped_invalid_alarm_asks(self):
        kinds = ('merge-claim-closed', 'merge-target-changed')
        for offset, (case, payload) in enumerate((
            ('short-oid', {'merge_commit': 'not-hex'}),
            ('non-hex-oid', {'merge_commit': 'z' * 40}),
            ('same-branch', {'target': 'main', 'measured_base': 'refs/heads/main'}),
        )):
            with self.subTest(case=case), ExitStack() as cleanup:
                claim, sid = self.report_slip(pr=self.pr + offset)
                state = self.report_state(sid)
                result = self.stop_and_start_report(sid, 'main', kinds[1], kinds, kinds,
                                                    invalid_payload=payload)
                if result.outcome == 'question':
                    def resolve():
                        self.assertEqual(
                            records_support.StoreSteps(self).resolve_no(PROJECT).outcome, 'voided',
                        )
                    cleanup.callback(resolve)
                self.assertEqual(result.outcome, 'question')
                self.assert_report_still_open(claim, sid, state)

    def test_report_ref_forms_match(self):
        for offset, (target, landed) in enumerate((
            ('v3', 'refs/heads/v3'), ('refs/heads/v3', 'v3'),
        )):
            with self.subTest(target=target, landed=landed):
                claim, sid = self.report_slip(pr=self.pr + offset, target=target)
                self.assertEqual(self.report_landed(sid, landed), 'consumed-on-target')
                self.assert_report_consumed(claim, sid)
                self.assertEqual(self.report_alarm_rows(sid), ([], []))
        claim, sid = self.report_slip(pr=self.pr + 2)
        self.assertEqual(self.report_landed(sid, 'main'), 'consumed-target-changed')
        self.assert_report_consumed(claim, sid)
        self.assert_report_rang(sid, self.pr + 2)

    def test_merged_refuses_bad_input(self):
        claim, sid = self.report_slip()
        implement, = self.conn.execute(
            "SELECT id FROM slips WHERE issued_in=? AND kind='implement'", (self.merge_grant,)
        ).fetchone()
        state = self.report_state(sid)
        good = dict(slip_id=sid, merge_commit='c' * 40, measured_base='v3', now_ms=self.clock)
        for invalid in (dict(merge_commit='wrong'), dict(measured_base=''),
                        dict(measured_base='v3\n'), dict(now_ms=-1),
                        dict(slip_id='unknown'), dict(slip_id=implement, seat_id=IMPL.seat_id)):
            with self.subTest(invalid=invalid):
                changes = self.conn.total_changes
                params = dict(good, seat_id=ORCH.seat_id)
                params.update(invalid)
                with self.assertRaises(ValueError):
                    merges.merged(self.conn, **params)
                self.assertEqual(self.conn.total_changes, changes)
                self.assert_report_still_open(claim, sid, state)

    def test_merge_target_unmeasured_denied(self):
        self.request_merge(self.merge_claim())
        effect = slips.Effect('pr-merge', self.repository, pr=self.pr, head=self.head)
        result = slips.act(self.conn, ORCH.seat_id, effect, self.clock, digest=None)
        self.assertEqual((result.outcome, result.code, result.unblocker),
                         ('deny', 'authority.merge-target-unmeasured', 'operator'))

    def test_go_ahead_clears_pending(self):
        claim = self.merge_claim(target='main')
        self.assert_operator_pending(self.request_merge(claim))
        self.assertEqual([item.claim_id for item in self.pending()], [claim])
        slip = self.record_operator_go_ahead(claim)
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.live_merge_slips(), (slip,))
        self.assertEqual(self.merge_effect_answer(target='main').code,
                         'authority.verification-pending')

    def test_restore_cancel_ends_merge_go_aheads(self):
        main = self.merge_claim(target='main')
        self.assert_operator_pending(self.request_merge(main))
        waived = self.record_operator_go_ahead(main, waive=True)
        _, v3 = self.report_slip(pr=self.pr + 1, target='v3')
        _, alarm = self.report_slip(pr=self.pr + 2, target='v3')
        self.assertEqual(self.report_landed(alarm, 'main'), 'consumed-target-changed')

        def alarm_rows():
            return self.conn.execute('SELECT * FROM merge_alarms ORDER BY slip_id').fetchall()

        before = alarm_rows()
        self.assertEqual(len(before), 1)
        self.assertEqual(set(self.live_merge_slips()), {waived, v3})
        self.assertEqual(self.merge_effect_answer(target='main').outcome, 'allow')
        restore_cancel.cancel_all(self.conn, PROJECT, 'task8-restore', self.clock)

        for pr, target, sid in ((self.pr, 'main', waived), (self.pr + 1, 'v3', v3)):
            with self.subTest(pr=pr, target=target):
                effect = slips.Effect('pr-merge', self.repository, pr=pr, head=self.head, target=target)
                answer = slips.act(self.conn, ORCH.seat_id, effect, self.clock, digest=None)
                self.assertEqual((answer.outcome, answer.code, answer.slip_id),
                                 ('deny', 'authority.slip-invalid', sid))
                self.assertEqual(self.report_state(sid)[0], 'revoked')
        self.assertEqual(self.live_merge_slips(), ())
        self.assertEqual(alarm_rows(), before)

    def test_request_answers_from_own_claim_slip(self):
        first = self.merge_claim(target='main')
        self.assert_operator_pending(self.request_merge(first))
        first_slip = self.record_operator_go_ahead(first, waive=True)
        self.assertEqual(self.merge_effect_answer(target='main').outcome, 'allow')
        self.restore()
        second = self.merge_claim(target='main')
        self.assertNotEqual(first, second)
        self.assert_operator_pending(self.request_merge(second))
        second_slip = self.record_operator_go_ahead(second, waive=True)
        before = self.conn.total_changes
        denied = self.request_merge(first)
        allowed = self.request_merge(second)
        self.assertEqual(self.conn.total_changes, before)
        self.assertEqual((denied.outcome, denied.code, denied.slip_id),
                         ('deny', 'authority.slip-invalid', first_slip))
        self.assertEqual((allowed.outcome, allowed.slip_id), ('allow', second_slip))

    def test_withdrawn_close_revokes_live_slip(self):
        first = self.merge_claim()
        self.restore()
        self.assert_operator_pending(self.request_merge(first))
        sid = self.record_operator_go_ahead(first, waive=True)
        self.assertEqual(self.merge_effect_answer().outcome, 'allow')
        second = self.merge_claim()
        self.assertNotEqual(first, second)
        self.assertEqual(self.conn.execute(
            'SELECT state, close_reason FROM merge_claims WHERE id = ?', (first,)).fetchone(),
            ('closed', 'withdrawn'))
        self.assertEqual(self.conn.execute(
            'SELECT state FROM slips WHERE id = ?', (sid,)).fetchone(), ('revoked',))
        event, = [event for event in self.events('slip-revoked') if event.payload['slip_id'] == sid]
        self.assertEqual(event.payload['reason'], 'withdrawn')
        denied = self.merge_effect_answer()
        self.assertEqual((denied.outcome, denied.code, denied.slip_id),
                         ('deny', 'authority.slip-invalid', sid))

    def assign_merge_reviewer(self):
        claims.assign_reviewer(self.conn, PLANNER.team_instance_id, SECOND.seat_id,
                               'operator', self.clock, surface='page')

    def verify_merge_claim(self, claim, verdict='approve', **kwargs):
        request, seat = self.conn.execute(
            'SELECT request_relay_id,reviewer_seat_id FROM verification_requests WHERE claim_relay_id=?',
            (claim,)).fetchone()
        self.assertEqual(seat, SECOND.seat_id)
        return self.submit(draft(kind='REVIEW', parent=request, verdict=verdict, to=PLANNER.address,
                                 merge_claim=self.approval_line(claim, verdict), **kwargs), SECOND)

    def rule(self, claim, line=None, verdict='approve'):
        try:
            return self.submit(draft(kind='REVIEW', parent=claim, verdict=verdict,
                                     merge_claim=line), REVIEWER)
        except errors.EngineError as error:
            self.fail(error.as_dict())

    def ruling_state(self, claim):
        return claims.verification_state(self.conn, claim)

    def test_merge_ruling_accepts_the_named_claim(self):
        claim = self.merge_claim()
        reply = self.rule(claim, merge_line(claim))
        self.assertEqual(self.relay(reply.relay_id)['parent_id'], claim)
        self.assertEqual(self.ruling_state(claim), 'approved')

    def test_merge_ruling_names_each_difference(self):
        for pr, (fields, changes) in enumerate(MERGE_DIFFERENCES, 31):
            with self.subTest(fields=fields):
                claim = self.merge_claim(pr=pr)
                line = merge_line(**({'claim': claim, 'pr': pr} | changes))
                data = draft(kind='REVIEW', parent=claim, verdict='approve', merge_claim=line)
                error = self.refused('E-MERGE-CLAIM-MISMATCH', data, REVIEWER, line=5)
                self.assertEqual(error.params, {'line': 5, 'fields': fields})
                self.assertEqual(error.as_dict(), {
                    'code': 'E-MERGE-CLAIM-MISMATCH', 'cls': 'integrity',
                    'cause': 'line 5: MERGE_CLAIM differs from the claim of the PARENT in: ' + fields,
                    'remedy': 'check PARENT first, then compare the reviewed work with the merge claim',
                })

    def refusal_before_writes(self, claim, kind, line, code, number):
        data = draft(kind=kind, parent=claim, verdict='approve', merge_claim=line)
        hook = mock.Mock()
        ctx = replace(self.ctx(REVIEWER), after_admit=hook)
        trace = []
        self.conn.set_trace_callback(trace.append)
        try:
            with self.assertRaises(errors.EngineError, msg='approval admitted') as caught:
                submit.submit(self.conn, ctx, data)
        finally:
            self.conn.set_trace_callback(None)
        self.assertEqual(caught.exception.code, code)
        if line is None:
            self.assertEqual(caught.exception.params, {'line': number, 'value': claim})
        writes = [sql for sql in trace if re.match(r'(?i)^\s*(INSERT|UPDATE|DELETE|REPLACE)\b', sql)]
        self.assertEqual(len(writes), 1, writes)
        self.assertRegex(writes[0], r'(?i)^\s*INSERT\s+INTO\s+refusals\b')
        hook.assert_not_called()
        self.assertEqual(self.conn.execute(
            'SELECT code,line FROM refusals ORDER BY id DESC LIMIT 1').fetchone(), (code, number))
        self.assertEqual(self.ruling_state(claim), 'pending')

    def test_merge_ruling_refuses_before_any_write(self):
        for pr, (fields, changes) in enumerate(MERGE_DIFFERENCES, 31):
            with self.subTest(fields=fields):
                claim = self.merge_claim(pr=pr)
                line = merge_line(**({'claim': claim, 'pr': pr} | changes))
                self.refusal_before_writes(claim, 'REVIEW', line, 'E-MERGE-CLAIM-MISMATCH', 5)

    def test_merge_ruling_requires_the_line(self):
        for pr, kind in enumerate(('REVIEW', 'DESIGN-REVIEW', 'PLAN-REVIEW'), 31):
            with self.subTest(kind=kind):
                self.refusal_before_writes(self.merge_claim(pr=pr), kind, None,
                                           'E-MERGE-CLAIM-REQUIRED', 3)

    def test_merge_ruling_mismatch_keeps_earlier_ruling(self):
        for pr, verdict in enumerate(('approve', 'must-revise'), 31):
            with self.subTest(verdict=verdict):
                claim = self.merge_claim(pr=pr)
                line = merge_line(claim, pr=pr) if verdict == 'approve' else None
                reply = self.rule(claim, line, verdict)

                def answers():
                    return (self.conn.execute('SELECT * FROM verification_answers ORDER BY event_number').fetchall(),
                            self.conn.execute('SELECT answered_by FROM recipients WHERE relay_id=? AND seat_id=?',
                                              (claim, REVIEWER.seat_id)).fetchone(), self.ruling_state(claim))

                before = answers()
                self.assertEqual(before[1:], ((reply.relay_id,), 'approved' if line else 'objected'))
                self.refused('E-MERGE-CLAIM-MISMATCH', draft(kind='REVIEW', parent=claim,
                             verdict='approve', merge_claim=merge_line(claim, pr=99)), REVIEWER, line=5)
                self.assertEqual(answers(), before)

    def test_merge_ruling_wrong_request(self):
        first = self.merge_claim()
        for pr, line, code in ((25, merge_line(first), 'E-MERGE-CLAIM-MISMATCH'),
                               (26, None, 'E-MERGE-CLAIM-REQUIRED')):
            with self.subTest(code=code):
                other = self.merge_claim(pr=pr)
                self.refused(code, draft(kind='REVIEW', verdict='approve', parent=other,
                                         merge_claim=line), REVIEWER, line=5 if line else 3)
                self.assertEqual(self.ruling_state(other), 'pending')

    def test_merge_claim_line_needs_a_merge_request(self):
        line = merge_line(self.merge_claim())
        self.merge_report()
        requests = dict(self.conn.execute(
            "SELECT kind,request_relay_id FROM verification_requests WHERE kind!='merge'"))
        self.assertEqual(set(requests), {'design', 'plan', 'implementation'})
        self.stand_down_reviewer()
        notice = self.merge_claim(pr=25)
        cases = [(kind, parent, REVIEWER) for kind, parent in requests.items()]
        cases += [('bundle', None, PLANNER), ('notice', notice, ORCH)]
        for kind, parent, sender in cases:
            with self.subTest(kind=kind):
                data = draft(kind='REVIEW', verdict='approve', parent=parent, merge_claim=line,
                             bundle='fresh-review')
                error = self.refused('E-MERGE-CLAIM-PARENT', data, sender, line=5)
                self.assertIn('a merge claim that a reviewer answers', error.cause)

    def test_merge_objection_needs_no_line(self):
        for pr, verdict in enumerate(('must-revise', 'reject-narrow', 'human-decision-required'), 31):
            with self.subTest(verdict=verdict):
                claim = self.merge_claim(pr=pr)
                self.rule(claim, verdict=verdict)
                self.assertEqual(self.ruling_state(claim), 'objected')

    def test_merge_ruling_order(self):
        claim = self.merge_claim()
        for verdict, expected in [('approve', 'approved'), ('must-revise', 'objected'), ('approve', 'approved')]:
            self.rule(claim, merge_line(claim) if verdict == 'approve' else None, verdict)
            self.assertEqual(self.ruling_state(claim), expected)

    def test_merge_ruling_target_names(self):
        for pr, (stored, given) in enumerate((('v3', 'refs/heads/v3'), ('refs/heads/v3', 'v3')), 31):
            with self.subTest(target=stored):
                claim = self.merge_claim(pr=pr, target=stored)
                self.rule(claim, merge_line(claim, pr=pr, target=given))
                self.assertEqual(self.ruling_state(claim), 'approved')
        claim = self.merge_claim()
        self.refused('E-MERGE-CLAIM-MISMATCH', draft(kind='REVIEW', parent=claim, verdict='approve',
                     merge_claim=merge_line(claim, target='v3x')), REVIEWER, line=5)

    def test_merge_ruling_after_head_moved(self):
        old = self.merge_claim()
        new = self.merge_claim(head='b' * 40)
        self.refused('E-MERGE-CLAIM-MISMATCH', draft(kind='REVIEW', parent=old, verdict='approve',
                     merge_claim=merge_line(old, head='b' * 40)), REVIEWER, line=5)
        self.rule(old, merge_line(old))
        self.assertEqual((self.ruling_state(old), self.ruling_state(new)), ('approved', 'pending'))

    def test_merge_ruling_and_new_claim_in_each_order(self):
        ledger = self.conn.execute('PRAGMA database_list').fetchone()[2]
        with closing(sqlite3.connect(ledger)) as second:
            second.execute('PRAGMA foreign_keys = ON')
            for pr, first in enumerate((True, False), 31):
                with self.subTest(approval_first=first):
                    old = self.merge_claim(pr=pr)
                    if first:
                        self.rule(old, merge_line(old, pr=pr))
                    with mock.patch.object(self, 'conn', second):
                        new = self.merge_claim(pr=pr, head='b' * 40)
                    if not first:
                        self.rule(old, merge_line(old, pr=pr))
                    self.assertEqual((self.ruling_state(old), self.ruling_state(new)), ('approved', 'pending'))

    def merge_report(self):
        return self.submit(draft(kind='IMPL', needs='review', parent=self.merge_grant), IMPL).relay_id

    def test_pr_merge_answers(self):
        self.assign_merge_reviewer()
        claim = self.merge_claim()
        self.assertEqual(self.merge_effect_answer().code, 'authority.slip-missing')
        effect = slips.Effect('pr-merge', self.repository, pr=self.pr, target='v3')
        self.assertEqual(slips.act(self.conn, ORCH.seat_id, effect, self.clock, digest=None).code,
                         'authority.merge-head-unpinned')
        with self.assertRaises(ValueError):
            slips.Effect('api-ref-write', self.repository, target='v3')
        requested = self.request_merge(claim)
        self.assertEqual(requested.code, 'authority.verification-pending')
        self.assertEqual(requested.unblocker, SECOND.address)
        self.assertIsNotNone(requested.slip_id)
        forbidden = self.merge_effect_answer(seat=PLANNER)
        self.assertEqual((forbidden.outcome, forbidden.code), ('deny', 'authority.slip-missing'))
        # The seat check must precede even head validation, not just slip lookup.
        forbidden_unpinned = slips.act(self.conn, PLANNER.seat_id, effect, self.clock, digest=None)
        self.assertEqual((forbidden_unpinned.outcome, forbidden_unpinned.code),
                         ('deny', 'authority.slip-missing'))
        moved = self.merge_effect_answer(head='b' * 40)
        self.assertEqual((moved.code, moved.unblocker), ('authority.head-moved', PLANNER.address))
        self.verify_merge_claim(claim, 'must-revise')
        revision = self.merge_effect_answer()
        self.assertEqual((revision.code, revision.unblocker),
                         ('authority.verification-objected', PLANNER.address))
        self.verify_merge_claim(claim, 'human-decision-required')
        objection = self.merge_effect_answer()
        self.assertEqual((objection.code, objection.unblocker),
                         ('authority.verification-objected', 'operator'))
        self.verify_merge_claim(claim)
        self.assertIn('implementation', self.merge_effect_answer().reason)
        self.verify_merge_claim(self.merge_report())
        allowed = self.merge_effect_answer()
        self.assertEqual((allowed.outcome, allowed.slip_id), ('allow', requested.slip_id))
        other = self.merge_claim(pr=self.pr + 1)
        self.verify_merge_claim(other, 'must-revise', refs=('file:' + str(self.plan),),
                                findings=('blocking 1 unwaived finding',))
        finding, = queries.blocking_findings(self.conn, self.bundle_id)
        self.assertIsNotNone(finding.id)
        self.assertIsNone(self.conn.execute('SELECT 1 FROM waivers WHERE claim_relay_id=?',
                                            (claim,)).fetchone())
        blocked = self.merge_effect_answer()
        self.assertEqual((blocked.outcome, blocked.code, blocked.unblocker, blocked.slip_id),
                         ('held', 'authority.findings-open', PLANNER.address, requested.slip_id))

    def test_go_ahead_for_one_head_never_merges_another(self):
        first = self.merge_claim(target='main')
        self.request_merge(first)
        first_slip = self.record_operator_go_ahead(first, waive=True)
        moved_head = 'b' * 40
        held = self.merge_effect_answer(target='main', head=moved_head)
        self.assertEqual((held.outcome, held.code, held.unblocker),
                         ('held', 'authority.head-moved', PLANNER.address))
        self.assertNotEqual(first, self.merge_claim(target='main', head=moved_head))
        self.assert_merge_slip_ended(first_slip, 'head-moved')
        self.assertEqual(self.merge_effect_answer(target='main', head=moved_head).code,
                         'authority.slip-invalid')

    def test_target_measured_at_act(self):
        claim = self.merge_claim()
        self.request_merge(claim)
        release = self.merge_effect_answer(target='main')
        self.assertEqual((release.outcome, release.code, release.unblocker),
                         ('deny', 'authority.release-needs-operator', 'operator'))
        self.assertEqual(self.merge_effect_answer(target='other').code, 'authority.target-moved')
        self.assertEqual(self.merge_effect_answer(target='refs/heads/main').code,
                         'authority.release-needs-operator')
        merges.pr_closed(self.conn, ORCH.seat_id, claim, self.clock)
        operator_claim = self.merge_claim(target='main')
        self.request_merge(operator_claim)
        self.record_operator_go_ahead(operator_claim, waive=True)
        measured = self.merge_effect_answer()
        self.assertEqual((measured.outcome, measured.code, measured.unblocker),
                         ('held', 'authority.target-moved', PLANNER.address))

    def test_target_branch_compares_exactly(self):
        self.assign_merge_reviewer()
        requested = self.request_merge(self.merge_claim())
        self.assertEqual(requested.code, 'authority.verification-pending')
        for target in ('v3', 'refs/heads/v3'):
            with self.subTest(target=target):
                self.assertEqual(self.merge_effect_answer(target=target), requested)
        for target in ('heads/v3', 'tags/main'):
            with self.subTest(target=target):
                held = self.merge_effect_answer(target=target)
                self.assertEqual((held.outcome, held.code, held.slip_id),
                                 ('held', 'authority.target-moved', requested.slip_id))
        for target in ('main', 'refs/heads/main', 'heads/main'):
            with self.subTest(target=target):
                gate = self.merge_effect_answer(target=target)
                self.assertEqual((gate.code, gate.unblocker),
                                 ('authority.release-needs-operator', 'operator'))

        with self.subTest(target='main', claimed_target='refs/tags/main'):
            # A test-local operator slip reaches equality without the release gate.
            self.restore()
            tag_claim = self.merge_claim(target='refs/tags/main')
            self.assert_operator_pending(self.request_merge(tag_claim))
            self.release_restore()
            slip_id = self.record_operator_go_ahead(tag_claim)
            matching = self.merge_effect_answer(target='refs/tags/main')
            self.assertEqual((matching.code, matching.slip_id),
                             ('authority.verification-pending', slip_id))
            mismatch = self.merge_effect_answer(target='main')
            self.assertEqual((mismatch.outcome, mismatch.code, mismatch.slip_id),
                             ('held', 'authority.target-moved', slip_id))

    def test_merge_request_keeps_release_branch_gate(self):
        release_targets = ('main', 'refs/heads/main', 'heads/main')
        for pr, target in enumerate((*release_targets, 'v3', 'tags/main'), self.pr):
            with self.subTest(target=target):
                answer = self.request_merge(self.merge_claim(pr=pr, target=target))
                if target in release_targets:
                    self.assert_operator_pending(answer)
                else:
                    self.assertIsNotNone(answer.slip_id)

    def test_go_ahead_waits_for_verification(self):
        self.assign_merge_reviewer()
        claim = self.merge_claim(target='main')
        self.request_merge(claim)
        self.verify_merge_claim(self.merge_report())
        sid = self.record_operator_go_ahead(claim)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM waivers WHERE claim_relay_id=?',
                                           (claim,)).fetchone(), (0,))
        blocked = self.merge_effect_answer(target='main')
        self.assertEqual((blocked.code, blocked.slip_id), ('authority.verification-pending', sid))
        self.assertIn('merge', blocked.reason)
        self.verify_merge_claim(claim)
        self.assertEqual(self.merge_effect_answer(target='main').outcome, 'allow')

    def test_go_ahead_needs_implementation_report(self):
        self.assign_merge_reviewer()
        claim = self.merge_claim(target='main')
        self.request_merge(claim)
        self.verify_merge_claim(claim)
        self.record_operator_go_ahead(claim)
        held = self.merge_effect_answer(target='main')
        self.assertEqual(held.code, 'authority.verification-pending')
        self.assertIn('implementation', held.reason)
        report = self.merge_report()
        self.assertEqual(self.merge_effect_answer(target='main').code,
                         'authority.verification-pending')
        waived = self.merge_claim(target='main', pr=self.pr + 1)
        self.verify_merge_claim(waived)
        self.assert_operator_pending(self.request_merge(waived))
        waived_sid = self.record_operator_go_ahead(waived, waive=True)
        self.assertEqual(claims.verification_state(self.conn, report), 'pending')
        allowed_waived = self.request_merge(waived)
        self.assertEqual((allowed_waived.outcome, allowed_waived.slip_id), ('allow', waived_sid))
        self.verify_merge_claim(report)
        self.assertEqual(self.merge_effect_answer(target='main').outcome, 'allow')

    def test_newer_report_holds_again(self):
        self.assign_merge_reviewer()
        claim = self.merge_claim()
        self.verify_merge_claim(claim)
        self.verify_merge_claim(self.merge_report())
        self.assertEqual(self.request_merge(claim).outcome, 'allow')
        report = self.merge_report()
        held = self.merge_effect_answer()
        self.assertEqual(held.code, 'authority.verification-pending')
        self.assertIn('implementation', held.reason)
        self.verify_merge_claim(report)
        self.assertEqual(self.merge_effect_answer().outcome, 'allow')

    def test_newest_merge_slip_by_issue(self):
        old = self.merge_claim(target='main')
        self.request_merge(old)
        old_slip = self.record_operator_go_ahead(old, waive=True)
        current = self.merge_claim(target='main', head='b' * 40)
        self.request_merge(current)
        sid = self.record_operator_go_ahead(current, waive=True)
        self.assertNotEqual(sid, old_slip)
        self.assert_merge_slip_ended(old_slip, 'head-moved')
        result = self.merge_effect_answer(target='main', head='b' * 40)
        self.assertEqual((result.outcome, result.slip_id), ('allow', sid))

    def test_without_review_issues_at_once(self):
        self.assign_merge_reviewer()
        other = self.merge_claim(pr=self.pr + 1, target='main')
        self.verify_merge_claim(other, 'must-revise', refs=('file:' + str(self.plan),),
                                findings=('blocking 1 shown finding',))
        finding, = queries.blocking_findings(self.conn, self.bundle_id)
        claim = self.merge_claim(target='main')
        self.assert_operator_pending(self.request_merge(claim))
        self.assertEqual(claims.verification_state(self.conn, claim), 'pending')
        sid = self.record_operator_go_ahead(claim, waive=True, shown=(finding.id,))
        self.assertEqual(claims.verification_state(self.conn, claim), 'waived')
        self.assertEqual(self.conn.execute('SELECT kind,words FROM waivers WHERE claim_relay_id=?',
                                           (claim,)).fetchall(), [('merge', 'fixture operator waiver')])
        self.assertEqual(set(self.conn.execute(
            'SELECT finding_id,finding_set FROM waiver_findings WHERE claim_relay_id=?', (claim,))),
            {(finding.id, 'shown'), (finding.id, 'unresolved-at-apply')})
        result = self.merge_effect_answer(target='main')
        self.assertEqual((result.outcome, result.slip_id), ('allow', sid))

    def test_finding_after_waiver_holds(self):
        self.assign_merge_reviewer()
        claim = self.merge_claim(target='main')
        self.request_merge(claim)
        self.record_operator_go_ahead(claim, waive=True)
        self.assertEqual(self.merge_effect_answer(target='main').outcome, 'allow')
        self.verify_merge_claim(claim, 'must-revise', refs=('file:' + str(self.plan),),
                                findings=('blocking 1 not shown before waiver',))
        result = self.merge_effect_answer(target='main')
        self.assertEqual((result.outcome, result.code, result.unblocker),
                         ('held', 'authority.findings-open', PLANNER.address))

    def test_waiver_outranks_later_verdict(self):
        self.assign_merge_reviewer()
        claim = self.merge_claim(target='main')
        self.request_merge(claim)
        self.record_operator_go_ahead(claim, waive=True)
        before = self.merge_effect_answer(target='main')
        self.assertEqual(before.outcome, 'allow')
        self.verify_merge_claim(claim, 'must-revise')
        self.assertEqual(claims.verification_state(self.conn, claim), 'waived')
        self.assertEqual(self.merge_effect_answer(target='main'), before)

    def test_api_ref_write_unchanged(self):
        effect = slips.Effect('api-ref-write', self.repository, ref='main')
        answer = slips.act(self.conn, ORCH.seat_id, effect, self.clock, digest=None)
        self.assertEqual((answer.code, answer.reason),
                         ('authority.slip-missing', strings.render('authority-no-merge')))

    def test_go_ahead_issues_during_restore_hold(self):
        self.assign_merge_reviewer()
        self.restore()
        claim = self.merge_claim()
        self.verify_merge_claim(claim)
        self.verify_merge_claim(self.merge_report())
        self.assert_operator_pending(self.request_merge(claim))
        self.assertEqual([row.claim_id for row in self.pending()], [claim])
        sid = self.record_operator_go_ahead(claim)
        allowed = self.merge_effect_answer()
        self.assertEqual((allowed.outcome, allowed.slip_id), ('allow', sid))
        before = self.conn.total_changes
        self.assertEqual(self.request_merge(claim), allowed)
        self.assertEqual(self.conn.total_changes, before)

    def test_go_ahead_on_cut_claim_holds(self):
        self.assign_merge_reviewer()
        a, b, c = (self.merge_claim(pr=self.pr + n, target='main') for n in range(3))
        self.assertEqual(len({a, b, c}), 3)
        self.verify_merge_claim(a)
        for claim in (a, b, c):
            self.request_merge(claim)
        old_sid = self.record_operator_go_ahead(c, waive=True)
        self.restore()
        report = self.merge_report()
        self.verify_merge_claim(report)
        self.assertEqual(claims.verification_state(self.conn, report), 'approved')
        self.record_operator_go_ahead(a)
        before_b = self.conn.execute('SELECT count(*) FROM waivers WHERE claim_relay_id=?',
                                     (b,)).fetchone()[0]
        self.assertEqual(before_b, 0)
        live_b = self.record_operator_go_ahead(b, waive=True)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM waivers WHERE claim_relay_id=?',
                                           (b,)).fetchone()[0], before_b + 1)
        for released in (False, True):
            if released:
                self.release_restore()
            with self.subTest(released=released):
                held = self.request_merge(a)
                self.assertEqual((held.outcome, held.code), ('held', 'authority.verification-pending'))
                self.assertIn('merge', held.reason)
            allowed = self.request_merge(b)
            self.assertEqual((allowed.outcome, allowed.slip_id), ('allow', live_b))
            self.assertEqual(claims.verification_state(self.conn, c), 'waived')
            blocked = self.request_merge(c)
            self.assertEqual((blocked.code, blocked.slip_id), ('authority.slip-invalid', old_sid))
            self.assertNotIn(old_sid, self.live_merge_slips())

    def test_withdrawn_close_stopped_after_reservations(self):
        partial = self.merge_claim(pr=self.pr)
        full = self.merge_claim(pr=self.pr + 1)
        self.restore()
        for stopped_kind, claim, pr in (('merge-claim-closed', partial, self.pr),
                                        ('slip-revoked', full, self.pr + 1)):
            with self.subTest(stopped_kind=stopped_kind):
                self.request_merge(claim)
                sid = self.record_operator_go_ahead(claim, waive=True)
                chain = approval_seal.current_chain(PROJECT)
                before = approvals.events_after(self.conn, PROJECT, chain, -1)[-1].number
                write = approvals._write_event

                def stop(conn, project, chain_id, number, kind, body):
                    if kind == stopped_kind:
                        raise SystemExit('fixture stopped after reservation')
                    return write(conn, project, chain_id, number, kind, body)

                with mock.patch.object(approvals, '_write_event', side_effect=stop):
                    with self.assertRaisesRegex(SystemExit, 'fixture stopped after reservation'):
                        self.merge_claim(pr=pr)
                pending = approval_seal.reservations_above(PROJECT, chain, before)
                declared = ('merge-claim-closed', 'slip-revoked')
                self.assertEqual(pending[0].declared_kinds, declared)
                complete = stopped_kind == 'slip-revoked'
                self.assertEqual(tuple(reservation.kind for reservation in pending),
                                 declared if complete else declared[:1])
                path = Path(self.conn.execute('PRAGMA database_list').fetchone()[2])
                records_support.crash(self)
                attach_renderer(self, PROJECT, path)
                result = records_support.StoreSteps(self).start(PROJECT)
                self.assertEqual((result.outcome, result.numbers),
                                 ('rolled-forward' if complete else 'voided',
                                  tuple(reservation.number for reservation in pending)))
                if not complete:
                    self.assertEqual(self.conn.execute(
                        'SELECT state,close_reason FROM merge_claims WHERE id=?', (claim,)).fetchone(),
                        ('open', None))
                    # Standing hides all scopes during a hold, including valid operator go-aheads.
                    self.assertEqual(self.conn.execute(
                        'SELECT state FROM slips WHERE id=?', (sid,)).fetchone(), ('live',))
                    self.assertEqual(self.request_merge(claim).slip_id, sid)
                    self.assertEqual(self.request_merge(claim).outcome, 'allow')
                    self.assertNotEqual(claim, self.merge_claim(pr=pr))
                self.assertEqual(self.conn.execute(
                    'SELECT state,close_reason FROM merge_claims WHERE id=?', (claim,)).fetchone(),
                    ('closed', 'withdrawn'))
                self.assertEqual(self.conn.execute(
                    'SELECT state FROM slips WHERE id=?', (sid,)).fetchone(), ('revoked',))
                denied = self.request_merge(claim)
                self.assertEqual((denied.code, denied.slip_id), ('authority.slip-invalid', sid))
                event, = [event for event in self.events('slip-revoked')
                          if event.payload['slip_id'] == sid]
                self.assertEqual((event.payload['reason'], event.payload['by_principal']),
                                 ('withdrawn', PLANNER.seat_id))

    def test_merge_slip_not_superseded(self):
        first = self.merge_claim()
        self.request_merge(first)
        first_id, = self.live_merge_slips()
        old_impl, = self.conn.execute(
            "SELECT id FROM slips WHERE kind = 'implement' AND state = 'live'").fetchone()
        _, _, grant = self.build(bundle='merge-work')
        new_impl = self.issued(grant)
        self.assertNotEqual(new_impl, old_impl)
        self.assertEqual(self.conn.execute(
            "SELECT bundle_id, repository_id, state FROM slips WHERE id = ?", (new_impl,)).fetchone(),
            (self.bundle_id, self.repository, 'live'))
        # Only an implementer can receive an implement slip, but the merge holder is the orchestrator.
        self.assertEqual(self.live_merge_slips(), (first_id,))
        second = self.merge_claim(pr=self.pr + 1)
        self.request_merge(second)
        self.assertEqual(len(self.live_merge_slips()), 2)
        self.assertIn(first_id, self.live_merge_slips())

    def test_cut_claim_succeeded_at_same_head(self):
        during = self.merge_claim()
        released = self.merge_claim(pr=self.pr + 1, target='main')
        self.restore()
        self.assert_operator_pending(self.request_merge(during))
        for old, pr, release in ((during, self.pr, False), (released, self.pr + 1, True)):
            with self.subTest(after_release=release):
                if release:
                    self.release_restore()
                target = 'main' if release else 'v3'
                new = self.merge_claim(pr=pr, target=target)
                self.assertNotEqual(new, old)
                self.assertEqual(self.conn.execute(
                    'SELECT state, close_reason FROM merge_claims WHERE id = ?', (old,)).fetchone(),
                    ('closed', 'withdrawn'))
                events = [event for event in self.events('merge-claim-closed')
                          if event.payload['claim_id'] == old]
                self.assertEqual([event.payload['reason'] for event in events], ['withdrawn'])
                self.assertEqual(self.conn.execute(
                    'SELECT count(*) FROM verification_requests WHERE kind = ? AND claim_relay_id = ?',
                    ('merge', new)).fetchone()[0], 1)
                before = self.conn.total_changes
                self.assertEqual(self.merge_claim(pr=pr), new)
                self.assertEqual(self.conn.total_changes, before)
                self.assertTrue({old, new}.isdisjoint(row.claim_id for row in self.pending()))
                self.assert_operator_pending(self.request_merge(new))
                self.assertIn(new, [row.claim_id for row in self.pending()])

    def events(self, kind):
        chain = approval_seal.current_chain(PROJECT)
        return [event for event in approvals.events_after(self.conn, PROJECT, chain, -1)
                if event.kind == kind]

    def assert_close_fault_voids_promptly(self, close):
        claim_id = self.merge_claim()
        path = Path(self.conn.execute('PRAGMA database_list').fetchone()[2])
        attach_renderer(self, PROJECT, path)
        chain = approval_seal.current_chain(PROJECT)
        before = approvals.events_after(self.conn, PROJECT, chain, -1)[-1].number
        relay_count = self.counts()['relays']
        execute = approvals._execute
        attempted = []

        def refuse_commit_once(conn, sql, arguments=()):
            if conn is self.conn and sql == 'COMMIT' and not attempted:
                event, = approval_seal.reservations_above(PROJECT, chain, before)
                self.assertEqual((event.kind, event.subject), ('merge-claim-closed', claim_id))
                attempted.append(event.number)
                raise sqlite3.OperationalError('fixture COMMIT did not store')
            return execute(conn, sql, arguments)

        def rows(conn):
            return conn.execute('SELECT id, state, close_reason FROM merge_claims').fetchall()

        with mock.patch.object(approvals, '_execute', side_effect=refuse_commit_once):
            with self.assertRaisesRegex(approvals.RecordsFault, 'authority.change-failed'):
                close(claim_id)
        number, = attempted
        with closing(sqlite3.connect(path)) as reader:
            events = approvals.events_after(reader, PROJECT, chain, before)
            self.assertEqual([(e.number, e.kind) for e in events], [(number, 'void')])
            self.assertEqual(rows(reader), [(claim_id, 'open', None)])
        self.assertEqual(self.counts()['relays'], relay_count)

        records_support.crash(self)
        attach_renderer(self, PROJECT, path)
        settlement = records_support.StoreSteps(self).start(PROJECT)
        self.assertEqual(settlement.outcome, 'nothing-open')
        self.assertEqual(rows(self.conn), [(claim_id, 'open', None)])
        self.assertEqual(self.counts()['relays'], relay_count)

    def test_pr_closed_commit_fault_voids_promptly(self):
        from relay_engine import merges

        self.assert_close_fault_voids_promptly(
            lambda claim: merges.pr_closed(self.conn, ORCH.seat_id, claim, self.clock),
        )

    def test_head_moved_close_commit_fault_voids_promptly(self):
        self.assert_close_fault_voids_promptly(lambda _claim: self.merge_claim(head='b' * 40))

    def assert_merge_slip_ended(self, slip, reason):
        self.assertEqual(self.conn.execute(
            'SELECT state, end_reason, revision FROM slips WHERE id = ?', (slip,)).fetchone(),
            ('ended', reason, 2))
        self.assertEqual(self.conn.execute(
            'SELECT event FROM slip_events WHERE slip_id = ? ORDER BY revision', (slip,)).fetchall(),
            [('issue',), ('end',)])

    def test_close_ends_live_slip(self):
        claim = self.merge_claim()
        self.request_merge(claim)
        slip, = self.live_merge_slips()
        moved = self.merge_claim(head='b' * 40)
        self.assert_merge_slip_ended(slip, 'head-moved')
        self.request_merge(moved)
        moved_slip, = self.live_merge_slips()
        merges.pr_closed(self.conn, ORCH.seat_id, moved, self.clock)
        self.assert_merge_slip_ended(moved_slip, 'pr-closed')

    def test_stopped_close_rolls_forward(self):
        from relay_engine import merges
        claim_id = self.merge_claim()
        self.request_merge(claim_id)
        slip, = self.live_merge_slips()
        write = approvals._write_event
        reserved = []

        def stop_after_reservation(conn, project, chain, number, kind, payload):
            if kind == 'merge-claim-closed':
                reserved.append(number)
                raise SystemExit('stop after close reservation')
            return write(conn, project, chain, number, kind, payload)

        self.conn.execute('BEGIN IMMEDIATE').close()
        try:
            with mock.patch.object(approvals, '_write_event', side_effect=stop_after_reservation):
                with self.assertRaisesRegex(SystemExit, 'stop after close reservation'):
                    merges._close_claim(self.conn, claim_id, 'pr-closed', self.clock)
        finally:
            if self.conn.in_transaction:
                self.conn.rollback()
        number, = reserved
        self.assertEqual(self.events('merge-claim-closed'), [])
        self.assertEqual(self.conn.execute(
            'SELECT state FROM merge_claims WHERE id = ?', (claim_id,)).fetchone(), ('open',))

        path = Path(self.conn.execute('PRAGMA database_list').fetchone()[2])
        records_support.crash(self)
        attach_renderer(self, PROJECT, path)
        result = records_support.StoreSteps(self).start(PROJECT)
        self.assertEqual((result.outcome, result.numbers), ('rolled-forward', (number,)))
        event, = self.events('merge-claim-closed')
        self.assertEqual((event.number, event.payload['claim_id'], event.payload['reason']),
                         (number, claim_id, 'pr-closed'))
        self.assertEqual(self.conn.execute(
            'SELECT state, close_reason FROM merge_claims WHERE id = ?', (claim_id,)).fetchone(),
            ('closed', 'pr-closed'))
        self.assert_merge_slip_ended(slip, 'pr-closed')

    def test_stopped_close_with_no_claim_row_asks(self):
        missing = '00000000-0000-4000-8000-000000000001'
        self.conn.execute('BEGIN IMMEDIATE').close()
        try:
            number = approvals.record(self.conn, PROJECT, 'merge-claim-closed',
                                      {'claim_id': missing, 'reason': 'pr-closed',
                                       'closed_at': self.clock})
        finally:
            self.conn.rollback()
        records_support.crash(self)
        result = records_support.StoreSteps(self).start(PROJECT)
        self.assertEqual((result.outcome, result.numbers), ('question', (number,)))
        self.assertEqual(self.events('merge-claim-closed'), [])


class TestClaimTeam(MergeStore):
    """Actual bundle openers, operator grants and branch bindings in the slip fixture."""

    head = 'a' * 40
    target_branch = 'v3'
    operator = submit.SeatRef('operator', 'operator', 'operator', None, PROJECT)
    merge_claim = TestMergeClaims.merge_claim
    assert_refused = TestMergeClaims.assert_refused
    request_merge = TestMergeClaims.request_merge
    merge_effect_answer = TestMergeClaims.merge_effect_answer

    def setUp(self):
        super().setUp()
        self.pr = 100
        with self.conn:
            self.conn.execute("UPDATE team_instances SET level='orchestrator' WHERE id='t3'")
            self.conn.execute("UPDATE team_instances SET parent_instance_id='t3' WHERE id IN ('tm','t2')")
        self.domain = self.add_team('domain', 'domain-planner')
        self.near = self.add_team('orchestrator', 'orchestrator-reviewer')

    def add_team(self, level, role):
        name = 'v3-' + level
        seat = submit.SeatRef('seat-' + level, name + '.' + role, role, level, PROJECT)
        with self.conn:
            self.conn.execute("INSERT INTO team_instances (id,project_id,name,level,opened_at,opened_by)"
                              " VALUES (?,?,?,?,1,'operator')", (level, PROJECT, name, level))
            self.conn.execute("INSERT INTO seats VALUES (?,?,?,'occupied')", (seat.seat_id, level, role))
            self.conn.execute("INSERT INTO seat_occupants (id,seat_id,key_id,key_verifier,issued_at)"
                              " VALUES (?,?,?,'v',1)", ('o-' + level, seat.seat_id, 'k-' + level))
        resolve = self.directory.resolve
        self.directory.resolve = lambda address, sender: seat if address == seat.address else resolve(address, sender)
        return seat

    def grant(self, holder=IMPL, repo='bivpak', bundle=None):
        from relay_engine.tests.test_slips import with_repo
        grant = self.submit(with_repo(draft(kind='IMPL', needs='act', to=holder.address,
                                            bundle=bundle or self.head_branch), repo), self.operator)
        self.issued(grant)
        return grant

    def bind(self, branch, holder=IMPL):
        answer = self.act(seat=holder, branch=branch)
        self.assertEqual(answer.outcome, 'allow', answer)
        row = self.conn.execute('SELECT bundle_id,seat_id FROM branch_bindings WHERE repository_id=? AND branch=?',
                                (self.repository, branch)).fetchone()
        self.assertEqual(row, (self.bundle_id, holder.seat_id))

    def open_work(self, opener=ORCH, holder=IMPL):
        self.pr += 1
        self.clock += 1
        self.head_branch = 'team-' + str(self.pr)
        self.start = self.submit(draft(to=holder.address, bundle=self.head_branch), opener).relay_id
        self.bundle_id = self.relay(self.start)['bundle_id']
        self.assertEqual(self.conn.execute('SELECT team_instance_id FROM bundles WHERE id=?',
                                          (self.bundle_id,)).fetchone(), (opener.team_instance_id,))
        self.dispatch = self.grant(holder)
        self.bind(self.head_branch, holder)

    def claim_ok(self, **kwargs):
        try:
            return self.merge_claim(**kwargs)
        except merges.MergeClaimRefused as exc:
            self.fail(f'expected claim, got {exc.code}')

    def assert_route(self, claim, planner, reviewer):
        row = self.conn.execute(
            "SELECT c.bundle_id,c.claimer_seat_id,v.reviewer_seat_id,r.seat_id FROM merge_claims c"
            " JOIN verification_requests v ON v.claim_relay_id=c.id"
            " JOIN recipients r ON r.relay_id=v.request_relay_id AND r.role='to' WHERE c.id=?",
            (claim,)).fetchall()
        self.assertEqual(row, [(self.bundle_id, planner.seat_id, reviewer.seat_id, reviewer.seat_id)])

    def withdraw(self):
        answer = slips.revoke(self.conn, self.issued(self.dispatch), 'operator', 'stop', self.clock, surface='page')
        self.assertEqual(answer.outcome, 'allow')

    def test_root_opened_bundle_claim(self):
        from relay_engine.tests.test_slips import MASTER
        for opener in (ORCH, MASTER, self.domain):
            with self.subTest(opener=opener.role):
                self.open_work(opener)
                self.assert_route(self.claim_ok(), PLANNER, REVIEWER)

    def test_operator_opened_bundle_claim(self):
        with self.subTest(opener='operator'):
            self.open_work(self.operator)
            self.assert_route(self.claim_ok(), PLANNER, REVIEWER)

    def test_root_opened_wrong_team(self):
        self.open_work()
        for sender in (OTHER, IMPL, ORCH):
            with self.subTest(sender=sender.address):
                self.assert_refused('not-planner', sender=sender)

    def test_root_opened_withdrawn_assignment(self):
        self.open_work()
        self.withdraw()
        self.assert_refused('not-planner')
        with self.subTest(retry=True):
            self.open_work()
            claim = self.claim_ok()
            self.withdraw()
            self.assert_refused('not-planner')
            self.assertEqual(self.conn.execute("SELECT state FROM merge_claims WHERE id=?", (claim,)).fetchone(),
                             ('open',))

    def test_root_opened_other_slip(self):
        self.open_work()
        self.withdraw()
        self.submit(draft(bundle='another', to=IMPL.address), ORCH)
        self.grant(bundle='another')
        self.grant(repo='other')
        self.grant(SECOND)
        self.assert_refused('not-planner')
        with self.subTest(superseded=True):
            first = self.grant()
            self.grant()
            self.assertEqual(self.conn.execute('SELECT end_reason FROM slips WHERE id=?',
                                              (self.issued(first),)).fetchone(), ('superseded',))
            self.assert_route(self.claim_ok(), PLANNER, REVIEWER)

    def test_root_opened_stale_binding(self):
        self.open_work()
        with self.conn:
            self.conn.execute("UPDATE seats SET state='stood-down' WHERE id=?", (IMPL.seat_id,))
        self.assert_refused('not-planner')
        with self.conn:
            self.conn.execute("UPDATE seats SET state='occupied' WHERE id=?", (IMPL.seat_id,))
            self.conn.execute("UPDATE team_instances SET closed_at=5 WHERE id='t1'")
        self.assert_refused('not-planner')
        with self.conn:
            self.conn.execute("UPDATE team_instances SET closed_at=NULL WHERE id='t1'")
            self.conn.execute("UPDATE bundles SET closed_at=? WHERE id=?", (self.clock, self.bundle_id))
        self.assert_refused('head-branch-unbound')

    def test_pair_opened_cross_team_holder(self):
        self.open_work(PLANNER, SECOND)
        self.assert_refused('not-planner', sender=OTHER)
        self.assert_route(self.claim_ok(), PLANNER, REVIEWER)

    def test_pair_opened_no_fallback(self):
        self.open_work(PLANNER, SECOND)
        with self.conn:
            self.conn.execute("UPDATE seats SET state='stood-down' WHERE id=?", (PLANNER.seat_id,))
        self.assert_refused('not-planner', sender=OTHER)
        with self.conn:
            self.conn.execute("UPDATE seats SET state='occupied' WHERE id=?", (PLANNER.seat_id,))
            self.conn.execute("UPDATE team_instances SET closed_at=5 WHERE id='t1'")
        self.assert_refused('not-planner', sender=OTHER)

    def test_pair_opened_slip_unchanged(self):
        self.open_work(PLANNER)
        self.withdraw()
        self.assert_route(self.claim_ok(), PLANNER, REVIEWER)

    def test_root_opened_act_remedies(self):
        for opener in (ORCH, self.operator):
            with self.subTest(opener=opener.role):
                self.open_work(opener)
                answer = self.request_merge(self.claim_ok())
                self.assertEqual(answer.code, 'authority.verification-pending')
                for effect in (dict(head='b' * 40), dict(target='different')):
                    held = self.merge_effect_answer(**effect)
                    self.assertEqual(held.unblocker, PLANNER.address)
                    self.assertIn(held.code, ('authority.head-moved', 'authority.target-moved'))

    def test_claim_review_uses_claim_team(self):
        with self.conn:
            self.conn.execute("UPDATE team_instances SET parent_instance_id=? WHERE id='t2'",
                              (self.near.team_instance_id,))
        for assigned in (False, True):
            if assigned:
                for team, reviewer in (('t1', self.near), ('t2', REVIEWER)):
                    claims.assign_reviewer(self.conn, team, reviewer.seat_id, 'operator', self.clock, surface='page')
            for opener, planner in ((ORCH, OTHER), (PLANNER, PLANNER)):
                with self.subTest(opener=opener.role, assigned=assigned):
                    self.open_work(opener, SECOND)
                    reviewer = self.near if (planner == OTHER) != assigned else REVIEWER
                    self.assert_route(self.claim_ok(sender=planner), planner, reviewer)

    def owner_retry(self, opener, planner, same_bundle, state):
        self.open_work(opener)
        wrong = 'wrong-' + self.head_branch
        holder = SECOND if same_bundle or planner == OTHER else IMPL
        if same_bundle:
            self.grant(holder)
            self.bind(wrong, holder)
        else:
            self.submit(draft(bundle=wrong, to=holder.address), planner)
            self.grant(holder, bundle=wrong)
            self.assertEqual(self.act(branch=wrong, seat=holder).outcome, 'allow')
        claim = self.claim_ok()
        sid = self.request_merge(claim).slip_id
        self.assertIsNotNone(sid)
        if state == 'cut':
            restore_cancel.cancel_all(self.conn, PROJECT, 'cut-' + self.head_branch, self.clock)
            restore_cancel.release(self.conn, PROJECT, 'operator', self.clock, surface='page')
            if opener == ORCH:
                self.grant()
                self.grant(holder)

        def snapshot():
            return self.conn.execute(
                'SELECT c.*,v.*,i.*,s.* FROM merge_claims c JOIN verification_requests v ON v.claim_relay_id=c.id'
                ' JOIN merge_intents i ON i.claim_id=c.id JOIN slips s ON s.id=i.slip_id'
                ' WHERE c.id=? AND s.id=?', (claim, sid)).fetchall()

        before = snapshot()
        self.assertEqual(len(before), 1)
        self.assert_refused('not-planner', sender=planner, branch=wrong,
                            head='b' * 40 if state == 'moved' else self.head)
        self.assertEqual(snapshot(), before)
        if state == 'cut':
            self.assertNotEqual(self.claim_ok(), claim)
        else:
            self.assertEqual(self.claim_ok(), claim)

    def test_existing_claim_other_claimer(self):
        for same in (False, True):
            for state in ('unchanged', 'moved', 'cut'):
                with self.subTest(same_bundle=same, state=state):
                    self.owner_retry(ORCH if same else PLANNER, OTHER, same, state)

    def test_existing_claim_other_bundle_or_holder(self):
        for same in (False, True):
            for state in ('unchanged', 'moved', 'cut'):
                with self.subTest(same_bundle=same, state=state):
                    self.owner_retry(PLANNER, PLANNER, same, state)

    def commits(self):
        from relay_engine.tests.test_refs import Repo, clean_git_environment, git
        clean_git_environment(self)
        repo = Repo({'one': 'one', 'two': 'two'}, {'one': 'changed'})
        self.addCleanup(repo.close)
        self.directory.checkouts.update(bivpak=repo.path, other=repo.path)
        self.head = git(repo.path, 'rev-parse', 'main')
        self.other_head = git(repo.path, 'rev-parse', 'fix@v2')
        self.here = f'bivpak@{self.head}:one'
        self.there = f'bivpak@{self.other_head}:one'

    def approve(self, claim, **kwargs):
        request, reviewer = self.conn.execute(
            'SELECT request_relay_id,reviewer_seat_id FROM verification_requests WHERE claim_relay_id=?',
            (claim,)).fetchone()
        self.assertEqual(reviewer, REVIEWER.seat_id)
        self.submit(draft(kind='REVIEW', parent=request, verdict='approve',
                          merge_claim=self.approval_line(claim, 'approve'), **kwargs), REVIEWER)

    def report(self, *refs, holder=IMPL, grant=None, approved=False):
        self.clock += 1
        data = draft(kind='IMPL', needs='review', parent=(grant or self.dispatch).relay_id, refs=refs)
        claim = self.submit(data, holder).relay_id
        if approved:
            self.approve(claim)
        return claim

    def reviewed(self, **kwargs):
        claim = self.claim_ok(**kwargs)
        self.approve(claim)
        return claim

    def waiver(self, expected, *, check_pins=False, pending=None):
        pr = self.pr + 1000
        claim = self.reviewed(pr=pr, target='main')
        self.assertEqual(self.request_merge(claim).code, 'authority.operator-pending')

        def waive(key, **changes):
            args = dict(claim_id=claim, repository_id=self.repository, pr=pr, head=self.head,
                        target_branch='main', shown_state='approved', shown_findings=(),
                        words='Proceed without review', by_principal='operator', now_ms=self.clock,
                        surface='page', apply_key=f'{claim}-{key}')
            return merges.operator_go_ahead_without_review(self.conn, **(args | changes))

        if check_pins:
            for pin, changes in [('head_moved', dict(head=self.other_head)),
                                 ('target_changed', dict(target_branch='v3')),
                                 ('verification_changed', dict(shown_state='pending'))]:
                self.assertEqual(waive(pin, **changes).stale_pin, pin)
        if pending is not None:
            self.submit(draft(kind='REVIEW', parent=pending, verdict='must-revise',
                              refs=('file:' + str(self.plan),), findings=('blocking 1 check the target',)), REVIEWER)
            self.assertEqual(waive('findings').stale_pin, 'findings_changed')
            shown = tuple(f.id for f in queries.blocking_findings(self.conn, self.bundle_id))
            self.assertEqual(len(shown), 1)
        else:
            shown = ()
        result = waive('final', shown_findings=shown)
        self.assertEqual((result.status, result.stale_pin), expected)
        if result.status == 'applied':
            effect = slips.Effect('pr-merge', self.repository, pr=pr, head=self.head, target='main')
            self.assertEqual(slips.act(self.conn, ORCH.seat_id, effect, self.clock, digest=None).outcome, 'allow')
        else:
            plain = merges.operator_go_ahead(self.conn, claim, self.repository, pr, self.head,
                                            'main', 'operator', self.clock, surface='page', apply_key=claim)
            self.assertEqual(plain.status, 'applied')

    def test_report_of_branch_holder(self):
        self.commits()
        for opener in (ORCH, PLANNER):
            for case in ('other-approved', 'other-pending', 'unbound', 'other-repository'):
                with self.subTest(opener=opener.role, case=case):
                    self.open_work(opener)
                    claim = self.reviewed()
                    own_pending = case in ('other-approved', 'other-repository')
                    # A single matching binding must suffice even without a commit reference.
                    refs = () if case in ('other-pending', 'other-repository') else (self.here,)
                    own = self.report(*refs, approved=not own_pending)
                    if case == 'other-repository':
                        other = self.grant(repo='other')
                        branch = 'other-' + self.head_branch
                        bound = self.act(seat=IMPL, repo='repo-2', branch=branch)
                        self.assertEqual(bound.outcome, 'allow', bound)
                        row = self.conn.execute(
                            'SELECT bundle_id,seat_id FROM branch_bindings WHERE repository_id=? AND branch=?',
                            ('repo-2', branch),
                        ).fetchone()
                        self.assertEqual(row, (self.bundle_id, IMPL.seat_id))
                        self.report(f'other@{self.head}:one', grant=other, approved=True)
                    else:
                        other = self.grant(SECOND)
                        if case != 'unbound':
                            self.bind('other-' + self.head_branch, SECOND)
                        self.report(self.there, holder=SECOND, grant=other, approved=own_pending)
                    answer = self.request_merge(claim)
                    if own_pending:
                        self.assertEqual(answer.code, 'authority.verification-pending')
                        self.waiver(('applied', None))
                        self.approve(own)
                        self.assertEqual(self.merge_effect_answer().outcome, 'allow')
                    else:
                        self.assertEqual(answer.outcome, 'allow')
                        self.waiver(('stale', 'verification_changed'))

    def unclear(self, answer):
        from relay_engine import api_act
        wire = api_act.act_answer_wire(answer)
        self.assertEqual(wire['code'], 'authority.verification-pending')
        self.assertEqual(wire['unblocker'], PLANNER.address)
        self.assertIn(f'REF: bivpak@{self.head}:<path>', wire['reason'])
        self.assertIn('Then its recorded reviewer verifies it', wire['reason'])
        self.assertEqual(wire['remedy'], errors.authority_remedy('authority.verification-pending'))
        self.assertIn('ask the recorded reviewer to verify', wire['remedy'])

    def test_report_of_holder_with_two_branches(self):
        self.commits()
        for opener in (ORCH, PLANNER):
            for case in ('other-pending', 'other-approved', 'missing', 'mixed', 'no-head', 'moved'):
                with self.subTest(opener=opener.role, case=case):
                    self.open_work(opener)
                    second = 'second-' + self.head_branch
                    self.bind(second)
                    pending = self.claim_ok(branch=second, pr=self.pr + 2000, head=self.other_head)
                    claim = self.reviewed()
                    if case != 'no-head':
                        self.report(self.here, f'bivpak@{self.head}:two',
                                    f'other@{self.other_head}:one', approved=True)
                        self.assertEqual(self.request_merge(claim).outcome, 'allow')
                    if case == 'other-pending':
                        self.report(self.there)
                        self.assertEqual(self.merge_effect_answer().outcome, 'allow')
                        self.waiver(('stale', 'verification_changed'))
                        self.report(self.here)
                        self.assertEqual(self.merge_effect_answer().code, 'authority.verification-pending')
                    elif case == 'other-approved':
                        self.report(self.here)
                        self.report(self.there, approved=True)
                        self.assertEqual(self.merge_effect_answer().code, 'authority.verification-pending')
                    elif case == 'moved':
                        previous = self.head
                        try:
                            self.head = self.other_head
                            self.unclear(self.request_merge(self.reviewed()))
                        finally:
                            self.head = previous
                    else:
                        refs = {'missing': (), 'mixed': (self.here, self.there), 'no-head': (self.there,)}
                        self.report(*refs[case], approved=True)
                        self.unclear(self.request_merge(claim))
                        self.waiver(('applied', None), check_pins=True, pending=pending)

    def test_second_branch_after_claim(self):
        self.commits()
        # Leave two branches in the first bundle before testing the report without a commit.
        for exact in (True, False):
            with self.subTest(exact=exact):
                self.open_work(PLANNER)
                claim = self.reviewed()
                self.report(*([self.here] if exact else []), approved=True)
                self.assertEqual(self.request_merge(claim).outcome, 'allow')
                self.bind('second-' + self.head_branch)
                if not exact:
                    self.unclear(self.merge_effect_answer())
                    report = self.report(self.here)
                    self.assertEqual(self.merge_effect_answer().code, 'authority.verification-pending')
                    self.approve(report)
                self.assertEqual(self.merge_effect_answer().outcome, 'allow')


class TestGoAheadNoticeRules(unittest.TestCase):
    def fixture(self):
        case = TestMergeClaims()
        self.addCleanup(case.doCleanups)
        case.setUp()
        return case

    def waiting(self, case):
        claim = case.merge_claim(target='main')
        case.assert_operator_pending(case.request_merge(claim))
        return claim

    def check_notice(self, case, claim, holder):
        before = case.conn.execute('SELECT max(handle) FROM relays').fetchone()[0]
        sid = case.record_operator_go_ahead(claim, waive=True)
        self.assertIsNotNone(sid)
        self.assertEqual(case.conn.execute(
            'SELECT r.sender_special, r.kind, r.team_instance_id, c.seat_id, c.role, c.opened_at'
            ' FROM relays r JOIN recipients c ON c.relay_id=r.id WHERE r.handle>?',
            (before,)).fetchall(), [('system', 'SITREP', holder.team_instance_id,
                                     holder.seat_id, 'to', None)])
        answer = case.request_merge(claim, seat=holder)
        self.assertEqual((answer.outcome, answer.slip_id), ('allow', sid))
        return sid

    def test_notice_skips_other_requester(self):
        case = self.fixture()
        claim = self.waiting(case)
        holder = replace(ORCH, seat_id='other-orch', team_instance_id='other-team',
                         address='v3-second.orchestrator-planner')
        with case.conn:
            case.conn.execute(
                'INSERT INTO team_instances (id, project_id, name, level, opened_at, opened_by)'
                " VALUES (?, ?, 'v3-second', 'orchestrator', ?, 'operator')",
                (holder.team_instance_id, PROJECT, case.clock))
            case.conn.execute(
                "INSERT INTO seats (id, team_instance_id, role, state) VALUES (?, ?, ?, 'occupied')",
                (holder.seat_id, holder.team_instance_id, holder.role))
            case.conn.execute(
                'INSERT INTO seat_occupants (id, seat_id, key_id, key_verifier, issued_at)'
                " VALUES ('o-second', ?, 'k-second', 'v', ?)", (holder.seat_id, case.clock))
        sid = self.check_notice(case, claim, holder)
        refused = case.request_merge(claim)
        self.assertEqual((refused.outcome, refused.code), ('deny', 'authority.slip-missing'))
        self.assertEqual(case.conn.execute(
            "SELECT id, seat_id FROM slips WHERE kind='merge'").fetchall(), [(sid, holder.seat_id)])

    def test_notice_allows_nothing(self):
        case = self.fixture()
        case.assign_merge_reviewer()
        claim = self.waiting(case)
        sid = case.record_operator_go_ahead(claim)

        def held(code, **pins):
            answer = case.merge_effect_answer(**({'target': 'main'} | pins))
            self.assertEqual((answer.outcome, answer.code, answer.slip_id),
                             ('held', 'authority.' + code, sid))
            return answer.reason

        held('head-moved', head='b' * 40)
        held('target-moved', target='other')
        self.assertIn('merge', held('verification-pending'))
        case.verify_merge_claim(claim)
        self.assertIn('implementation', held('verification-pending'))
        case.verify_merge_claim(case.merge_report())
        self.assertEqual(case.merge_effect_answer(target='main').outcome, 'allow')

        case.doCleanups()
        waived = self.fixture()
        waived.assign_merge_reviewer()
        claim = self.waiting(waived)
        waived.record_operator_go_ahead(claim, waive=True)
        waived.verify_merge_claim(claim, 'must-revise', refs=('file:' + str(waived.plan),),
                                  findings=('blocking 1 not shown before waiver',))
        answer = waived.merge_effect_answer(target='main')
        self.assertEqual((answer.outcome, answer.code, answer.unblocker),
                         ('held', 'authority.findings-open', PLANNER.address))

    def test_notice_reaches_closed_and_replaced_seat(self):
        from relay_engine import api_provisioning_service

        for replaced in (False, True):
            case = self.fixture()
            claim = self.waiting(case)
            session = queries.record_session(case.conn, 'window', 'codex', ORCH.seat_id, case.clock)
            if replaced:
                old, = case.conn.execute(
                    'SELECT occupant_id FROM seat_sessions WHERE id=?', (session,)).fetchone()
                with case.conn:
                    self.assertNotEqual(old, 'o-next')
                    self.assertEqual(api_provisioning_service._end_occupant(
                        case.conn, old, case.clock), (session,))
                    case.conn.execute(
                        'INSERT INTO seat_occupants (id, seat_id, key_id, key_verifier, issued_at)'
                        " VALUES ('o-next', ?, 'k-next', 'v', ?)", (ORCH.seat_id, case.clock))
                self.assertEqual(case.conn.execute(
                    'SELECT id FROM seat_occupants WHERE seat_id=? AND ended_at IS NULL',
                    (ORCH.seat_id,)).fetchall(), [('o-next',)])
            else:
                queries.end_session(case.conn, session, case.clock)
            self.assertEqual(case.conn.execute(
                'SELECT count(*) FROM seat_sessions WHERE seat_id=? AND ended_at IS NULL',
                (ORCH.seat_id,)).fetchone(), (0,))
            self.check_notice(case, claim, ORCH)
            case.doCleanups()


class TestLiveSlipAfterLanding(MergeStore):
    head = 'a' * 40
    head_branch = 'work'
    target_branch = 'main'
    pr = 24

    merge_claim = TestMergeClaims.merge_claim
    request_merge = TestMergeClaims.request_merge
    record_operator_go_ahead = TestMergeClaims.record_operator_go_ahead

    def setUp(self):
        super().setUp()
        start = self.submit(draft(kind='SITREP', to=ORCH.address, bundle='merge-work'), PLANNER)
        self.build(bundle='merge-work', prefix=start.relay_id)
        self.assertEqual(self.act(branch=self.head_branch).outcome, 'allow')
        self.commit_effect = slips.Effect('commit', self.repository, ref=self.head_branch)
        self.commit_before_slip = self.answer(self.commit_effect)
        self.assertEqual(self.commit_before_slip.outcome, 'allow')
        self.assertIsNone(self.commit_before_slip.slip_id)
        claim = self.merge_claim()
        self.request_merge(claim)
        self.slip_id = self.record_operator_go_ahead(claim, waive=True)
        self.assertIsNotNone(self.slip_id)
        self.assertEqual(self.conn.execute(
            'SELECT source, slip_id FROM merge_intents WHERE claim_id = ?', (claim,)
        ).fetchone(), ('operator', self.slip_id))
        # No landing report, PR close or revoke reaches the engine in this state.
        self.landing = slips.Effect('pr-merge', self.repository, pr=self.pr, head=self.head,
                                    target=self.target_branch)
        self.assert_live()

    def answer(self, effect, seat=ORCH):
        return slips.act(self.conn, seat.seat_id, effect, self.clock, digest=None)

    def assert_live(self):
        self.assertEqual(self.conn.execute('SELECT state FROM slips WHERE id = ?',
                                           (self.slip_id,)).fetchone(), ('live',))

    def answer_without_writes(self, effect, seat=ORCH):
        # This also counts any writes the call subsequently rolls back.
        changes = self.conn.total_changes
        answer = self.answer(effect, seat)
        self.assertEqual(self.conn.total_changes, changes)
        self.assert_live()
        return answer

    def assert_landing_refused(self, outcome, code, seat=ORCH, **fields):
        answer = self.answer_without_writes(replace(self.landing, **fields), seat)
        self.assertEqual((answer.outcome, answer.code), (outcome, 'authority.' + code))

    def test_same_landing_allowed(self):
        answer = self.answer(self.landing)
        self.assertEqual((answer.outcome, answer.slip_id), ('allow', self.slip_id))
        self.assert_live()

    def test_other_seat_refused(self):
        self.assert_landing_refused('deny', 'slip-missing', seat=PLANNER)

    def test_other_repository_refused(self):
        self.assert_landing_refused('deny', 'slip-missing', repository_id='repo-2')

    def test_other_pr_refused(self):
        self.assert_landing_refused('deny', 'slip-missing', pr=self.pr + 1)

    def test_other_head_refused(self):
        self.assert_landing_refused('held', 'head-moved', head='b' * 40)

    def test_other_target_refused(self):
        for target in ('other', 'refs/tags/main', 'refs/remotes/origin/main'):
            with self.subTest(target=target):
                self.assert_landing_refused('held', 'target-moved', target=target)

    def test_other_act_refused(self):
        with self.subTest(kind='api-ref-write'):
            answer = self.answer_without_writes(slips.Effect('api-ref-write', self.repository, ref='main'))
            self.assertEqual((answer.outcome, answer.code), ('deny', 'authority.slip-missing'))
        with self.subTest(kind='commit'):
            answer = self.answer_without_writes(self.commit_effect)
            self.assertIsNone(answer.slip_id)
            self.assertEqual(answer, self.commit_before_slip)

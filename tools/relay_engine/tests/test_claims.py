"""Claim verifications through real admission; only identity rows are fixtures."""
from dataclasses import replace
import hashlib
from pathlib import Path
import sqlite3
import tempfile
from unittest import mock

from relay_engine import approvals, claims, errors, header, queries, restore_cancel, slips, submit
from relay_engine.tests import records_seal
from relay_engine.tests.test_submit import Store, PLANNER, IMPL, ORCH, OTHER, SEATS, draft
from relay_engine.tests.test_refs import Repo, clean_git_environment, git
from relay_engine.tests.test_submit import PROJECT, PROJECT_Q

REVIEWER = submit.SeatRef('seat-reviewer', 'v3.orchestrator-reviewer',
                          'orchestrator-reviewer', 't3', PROJECT)
SECOND = submit.SeatRef('seat-reviewer-2', 'v3-other.implementer', 'implementer', 't2', PROJECT)


class CommitFault:
    """Keep real writes and guards, but fail the writer's final COMMIT."""
    def __init__(self, conn):
        self.conn = conn

    @property
    def in_transaction(self):
        return self.conn.in_transaction

    def set_authorizer(self, callback):
        self.conn.set_authorizer(callback)

    def set_trace_callback(self, callback):
        self.conn.set_trace_callback(callback)

    def execute(self, sql, parameters=()):
        if sql == 'COMMIT':
            raise sqlite3.DatabaseError('injected commit fault after writes')
        return self.conn.execute(sql, parameters)


class BodyReader:
    """Pass every statement through, first trying a read of `bodies` and noting
    whether the active guard denied it; the reading variant for the no-body rule."""
    def __init__(self, conn, attempts):
        self.conn = conn
        self.attempts = attempts

    @property
    def in_transaction(self):
        return self.conn.in_transaction

    def set_authorizer(self, callback):
        self.conn.set_authorizer(callback)

    def execute(self, sql, parameters=()):
        try:
            self.conn.execute('SELECT body FROM bodies LIMIT 1').fetchall()
            self.attempts.append('read')
        except sqlite3.DatabaseError:
            self.attempts.append('denied')
        return self.conn.execute(sql, parameters)


class ClaimStore(Store):
    """Hand-built identity rows with claim/verification writes through admission.

    setUp has open pair teams in p/q, occupied p seats and p's reviewer; no
    assignments, waivers or NULL-reviewer claims until a test explicitly adds them.
    Tests add closed/stood-down reviewers, missing defaults, alternate chains,
    same-project/foreign assignments and operator waivers. q has no default reviewer.
    No real TableDirectory, live keys/key rotation, authenticated sender/session
    replacement, provider state or Platform lifecycle API is built here.
    """
    def setUp(self):
        records_seal.retire(self)
        super().setUp()
        for seat in (REVIEWER, SECOND):
            self.conn.execute("INSERT INTO seats (id, team_instance_id, role, state)"
                              " VALUES (?, ?, ?, 'occupied')",
                              (seat.seat_id, seat.team_instance_id, seat.role))
            self.conn.execute("INSERT INTO seat_occupants (id, seat_id, key_id, key_verifier,"
                              " issued_at) VALUES (?, ?, ?, 'v', 1)",
                              ('o-' + seat.seat_id, seat.seat_id, 'k-' + seat.seat_id))
        self.conn.commit()
        original = self.directory.resolve
        self.directory.resolve = lambda address, sender: {
            REVIEWER.address: REVIEWER, SECOND.address: SECOND
        }.get(address) or original(address, sender)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.plan = Path(self.temp.name).resolve() / 'plan.md'
        self.design = self.plan.with_name('design.md')
        self.plan.write_bytes(b'plan X\n')
        self.design.write_bytes(b'design X\n')
        self.conn = records_seal.bind_real_seal(self, self.conn)

    def ctx(self, sender=PLANNER, **kwargs):
        return replace(super().ctx(sender, **kwargs), after_admit=claims.on_admitted_claims,
                       after_admit_writes=claims.CLAIM_WRITES, after_rollback=slips.after_rollback)

    def claim(self, kind='plan', paths=None, bundle='b1', parent=None, verdict='approve'):
        paths = (self.plan if kind == 'plan' else self.design,) if paths is None else paths
        refs = tuple('file:' + str(p) for p in paths)
        request = self.submit(draft(kind=kind.upper(), needs='review', to=IMPL.address,
                                    refs=refs, bundle=bundle, parent=parent))
        reply = self.submit(draft(kind=kind.upper() + '-REVIEW', verdict=verdict,
                                  to=PLANNER.address, parent=request.relay_id, refs=refs), IMPL)
        return request, reply

    def request(self, claim):
        return self.conn.execute('SELECT DISTINCT request_relay_id, reviewer_seat_id'
                                 ' FROM verification_requests WHERE claim_relay_id = ?',
                                 (claim.relay_id,)).fetchone()

    def verify(self, claim, verdict='approve', sender=REVIEWER):
        request = self.request(claim)
        return self.submit(draft(kind='REVIEW', parent=request[0], verdict=verdict,
                                 to=PLANNER.address), sender)

    def state(self, claim):
        with submit.read_guard(self.conn):
            return claims.verification_state(self.conn, claim.relay_id)


class TestClaims(ClaimStore):
    def test_triggers(self):
        claims.assign_reviewer(self.conn, 't1', SECOND.seat_id, 'operator', self.clock, surface='page')
        observed = []
        original = claims.on_admitted_claims
        def record(conn, admitted, data, ctx):
            original(conn, admitted, data, ctx)
            observed.append((data.kind, data.verdict, conn.in_transaction,
                             self.request(admitted)))
        original_ctx = self.ctx
        self.ctx = lambda *args, **kwargs: replace(original_ctx(*args, **kwargs), after_admit=record)
        for kind in ('plan', 'design'):
            reviews = self.conn.execute("SELECT count(*) FROM relays WHERE kind = 'REVIEW'").fetchone()[0]
            _, reply = self.claim(kind)
            rows = self.conn.execute('SELECT DISTINCT request_relay_id, reviewer_seat_id, kind'
                                     ' FROM verification_requests WHERE claim_relay_id = ?',
                                     (reply.relay_id,)).fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][1:], (SECOND.seat_id, kind))
            self.assertIn((kind.upper() + '-REVIEW', 'approve', True, rows[0][:2]), observed)
            self.assertEqual(self.conn.execute('SELECT kind, needs FROM relays WHERE id = ?',
                                               (rows[0][0],)).fetchone(), ('REVIEW', 'review'))
            self.assertEqual(self.conn.execute("SELECT count(*) FROM relays WHERE kind = 'REVIEW'").fetchone()[0],
                             reviews + 1)
        before = self.conn.execute('SELECT count(*) FROM verification_requests').fetchone()[0]
        self.submit(draft())
        self.claim('design', verdict='must-revise')
        self.assertIn(('DESIGN-REVIEW', 'must-revise', True, None), observed)
        self.claim(paths=())
        self.assertEqual(self.conn.execute('SELECT count(*) FROM verification_requests').fetchone()[0], before)

    def test_implementation_report_files_request(self):
        seen = []
        read_request = self.request
        original_hook = claims.on_admitted_claims

        def observe(conn, admitted, data, ctx):
            original_hook(conn, admitted, data, ctx)
            if data.kind == 'IMPL':
                seen.append((conn.in_transaction, read_request(admitted)))

        ctx = self.ctx
        self.ctx = lambda *args, **kwargs: replace(ctx(*args, **kwargs), after_admit=observe)
        act = draft(kind='IMPL', needs='act', to=IMPL.address).replace(
            b'\n\n', b'\nREPO: bivpak\n\n', 1)
        grant = self.submit(act, PLANNER)
        report = self.submit(draft(kind='IMPL', needs='review', parent=grant.relay_id), IMPL)
        rows = self.conn.execute(
            'SELECT artifact, kind, snapshot_handle, snapshot_request_relay_id,'
            ' content_sha256, request_relay_id, reviewer_seat_id'
            ' FROM verification_requests WHERE claim_relay_id = ?', (report.relay_id,)
        ).fetchall()
        self.assertEqual(len(rows), 1)
        artifact, kind, handle, snapshot_request, digest, request, reviewer = rows[0]
        self.assertEqual((artifact, kind, handle, snapshot_request, digest),
                         ('implementation', 'implementation', None, None, None))
        self.assertIsNotNone(request)
        self.assertEqual(reviewer, REVIEWER.seat_id)
        self.assertIsNone(self.request(grant))
        planner_review = self.submit(draft(kind='IMPL', needs='review', to=IMPL.address), PLANNER)
        self.assertIsNone(self.request(planner_review))
        self.assertEqual(seen, [(True, None), (True, (request, reviewer)), (True, None)])
        body = self.conn.execute('SELECT body FROM bodies WHERE relay_id = ?',
                                 (request,)).fetchone()[0].decode()
        self.assertIn("the named tests ran at the reported head (their logs and head match),"
                      " and one claim spot-checked by the reviewer's own probe", body)

    def test_records_waive_refuses_merge_kinds(self):
        self.assertEqual(claims.WAIVABLE_KINDS, ('design', 'plan'))
        act = draft(kind='IMPL', needs='act', to=IMPL.address).replace(
            b'\n\n', b'\nREPO: bivpak\n\n', 1)
        grant = self.submit(act, PLANNER)
        report = self.submit(draft(kind='IMPL', needs='review', parent=grant.relay_id), IMPL)
        self.assertIsNotNone(self.request(report))
        for kind in ('merge', 'implementation'):
            with self.subTest(kind=kind):
                before = self.conn.total_changes
                with self.assertRaisesRegex(ValueError, 'only the operator waives a supported claim'):
                    claims.waive(self.conn, report.relay_id, kind, 'operator', 'skip',
                                 self.clock, surface='page')
                self.assertEqual(self.conn.total_changes, before)
        self.assertEqual(claims.pending_verifications(self.conn, PROJECT), [])

    def test_pending_verifications_lists_current_request(self):
        _, approved = self.claim('design')
        request_id, reviewer = self.request(approved)
        self.assertIsNotNone(request_id)
        expected = claims.PendingVerification(approved.relay_id, 'design', request_id,
                                              reviewer, REVIEWER.address, self.clock)
        self.assertEqual(claims.pending_verifications(self.conn, PROJECT), [expected])
        self.verify(approved)
        self.assertEqual(claims.pending_verifications(self.conn, PROJECT), [])

        self.clock += 5
        _, waived = self.claim('plan')
        self.assertEqual([item.claim_relay_id for item in
                          claims.pending_verifications(self.conn, PROJECT)], [waived.relay_id])
        claims.waive(self.conn, waived.relay_id, 'plan', 'operator', 'skip',
                    self.clock, surface='page')
        self.assertEqual(claims.pending_verifications(self.conn, PROJECT), [])

        self.conn.execute("UPDATE seats SET state = 'stood-down' WHERE id = ?",
                          (REVIEWER.seat_id,))
        self.conn.commit()
        self.clock += 5
        _, unassigned = self.claim('design')
        self.assertEqual(self.request(unassigned), (None, None))
        pending = claims.PendingVerification(unassigned.relay_id, 'design', None,
                                             None, None, self.clock)
        self.clock += 10**9
        self.assertEqual(claims.pending_verifications(self.conn, PROJECT), [pending])
        claims.assign_reviewer(self.conn, 't1', SECOND.seat_id, 'operator',
                               self.clock, surface='page')
        self.assertEqual(claims.pending_verifications(self.conn, PROJECT), [pending])

    def test_request_names_checks(self):
        _, reply = self.claim()
        request = self.request(reply)[0]
        refs = queries.points_to(self.conn, request)
        self.assertIn(reply.relay_id, [edge.target_relay_id for edge in refs])
        self.assertIn(str(self.plan), [edge.target_path for edge in refs])
        body = self.conn.execute('SELECT body FROM bodies WHERE relay_id = ?', (request,)).fetchone()[0].decode()
        for check in claims.CLAIM_CHECKS['plan']:
            self.assertIn(check, body)
        self.assertIn('independent', body)

    def test_claim_records_lock_identity(self):
        self.claim()
        self.plan.write_bytes(b'plan Y\n')
        request, reply = self.claim()
        with submit.read_guard(self.conn):
            locks = claims.claim_locks(self.conn, reply.relay_id)
        self.assertEqual(len(locks), 1)
        lock = locks[0]
        self.assertEqual((lock.artifact, lock.request_relay_id, lock.content_sha256),
                         (str(self.plan), request.relay_id, hashlib.sha256(b'plan Y\n').hexdigest()))
        snapshot = self.conn.execute('SELECT handle FROM snapshots WHERE locked_by = ?',
                                     (reply.relay_id,)).fetchone()[0]
        self.assertEqual(lock.snapshot_handle, snapshot)

    def test_multi_artifact_claim(self):
        other = self.plan.with_name('second.md')
        other.write_bytes(b'second plan\n')
        _, claim = self.claim(paths=(self.plan, other))
        rows = self.conn.execute('SELECT request_relay_id FROM verification_requests WHERE claim_relay_id = ?',
                                  (claim.relay_id,)).fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual(len(set(rows)), 1)
        refs = queries.points_to(self.conn, rows[0][0])
        self.assertEqual({edge.target_path for edge in refs if edge.target_type == 'path'},
                         {str(self.plan), str(other)})
        for verdict, state in ((None, 'pending'), ('must-revise', 'objected'), ('approve', 'approved')):
            if verdict:
                self.verify(claim, verdict)
            self.assertEqual(self.state(claim), state)
        request = self.submit(draft(kind='PLAN', needs='review', to=IMPL.address,
                                   refs=('file:' + str(self.plan), 'file:' + str(other))))
        data = draft(kind='PLAN-REVIEW', verdict='approve', parent=request.relay_id,
                     refs=('file:' + str(self.plan), 'file:' + str(other)))
        ctx = self.ctx(IMPL)
        admitted = submit.submit(self.conn, ctx, data)
        before = self.conn.total_changes
        self.assertEqual(submit.submit(self.conn, ctx, data), admitted)
        self.assertEqual(self.conn.total_changes, before)
        before = self.counts()
        original = claims.on_admitted_claims
        def fault(conn, admitted, draft, ctx):
            original(conn, admitted, draft, ctx)
            raise RuntimeError('after filing')
        with self.assertRaises(errors.EngineError):
            submit.submit(self.conn, replace(self.ctx(IMPL), after_admit=fault), data)
        after = self.counts()
        after.pop('refusals'); before.pop('refusals')
        self.assertEqual(after, before)

    def test_states(self):
        _, claim = self.claim()
        with self.assertRaises(errors.EngineError) as refused:
            self.verify(claim, sender=OTHER)
        self.assertEqual(refused.exception.code, 'E-PARENT-NOT-MEMBER')
        self.assertEqual(self.request(claim)[1], REVIEWER.seat_id)
        self.assertEqual(self.state(claim), 'pending')
        # Engine admits no reply from a seat other than the recorded reviewer, since the
        # request's only member is that reviewer (121938); one CC recipient row makes OTHER
        # a member, so its approve is filed through admission and must still not count.
        # A second claim's request makes OTHER a member through real engine admission.
        # Keep the writer's real transaction, guards and recipient resolution.
        file_system = submit.file_system_relay
        def with_member(conn, ctx, data):
            return file_system(conn, ctx, data.replace(b'NEEDS: review\n',
                               ('CC: ' + OTHER.address + '\nNEEDS: review\n').encode()))
        with mock.patch.object(submit, 'file_system_relay', side_effect=with_member):
            _, claim = self.claim()
        self.verify(claim, sender=OTHER)
        self.assertEqual(self.state(claim), 'pending')
        self.verify(claim)
        self.assertEqual(self.state(claim), 'approved')
        self.verify(claim, 'must-revise')
        self.assertEqual(self.state(claim), 'objected')
        claims.waive(self.conn, claim.relay_id, 'plan', 'operator', 'skip verification', self.clock, surface='page')
        self.assertEqual(self.state(claim), 'waived')

    def test_reassignment_keeps_pending(self):
        _, claim = self.claim()
        claims.assign_reviewer(self.conn, 't1', SECOND.seat_id, 'operator', self.clock, surface='page')
        self.assertEqual(self.request(claim)[1], REVIEWER.seat_id)
        self.assertEqual(self.state(claim), 'pending')
        with self.assertRaises(errors.EngineError) as refused:
            self.verify(claim, sender=SECOND)
        self.assertEqual(refused.exception.code, 'E-PARENT-NOT-MEMBER')
        self.assertEqual(self.request(claim)[1], REVIEWER.seat_id)
        self.assertEqual(self.state(claim), 'pending')
        self.verify(claim)
        self.assertEqual(self.state(claim), 'approved')

    def test_default_reviewer(self):
        with submit.read_guard(self.conn):
            self.assertEqual(claims.reviewer_for(self.conn, 't1'), REVIEWER.seat_id)

    def test_reassign_routes_next(self):
        claims.assign_reviewer(self.conn, 't1', SECOND.seat_id, 'operator', self.clock, surface='page')
        _, claim = self.claim()
        self.assertEqual(self.request(claim)[1], SECOND.seat_id)
        self.verify(claim, sender=SECOND)
        self.assertEqual(self.state(claim), 'approved')

    def test_waive_and_assign_operator_only(self):
        _, claim = self.claim()
        for call in (lambda: claims.waive(self.conn, claim.relay_id, 'plan', PLANNER.seat_id, 'skip', self.clock),
                     lambda: claims.assign_reviewer(self.conn, 't1', SECOND.seat_id, PLANNER.seat_id, self.clock)):
            before = self.conn.total_changes
            with self.assertRaises(ValueError):
                call()
            self.assertEqual(self.conn.total_changes, before)
        claims.assign_reviewer(self.conn, 't1', SECOND.seat_id, 'operator', self.clock, surface='page')
        claims.waive(self.conn, claim.relay_id, 'plan', 'operator', 'skip', self.clock, surface='page')
        self.assertEqual(self.state(claim), 'waived')

    def test_claim_filing_is_atomic(self):
        other = self.plan.with_name('second.md')
        other.write_bytes(b'second plan\n')
        request = self.submit(draft(kind='PLAN', needs='review', to=IMPL.address,
                                    refs=('file:' + str(self.plan), 'file:' + str(other))))
        reached = []
        self.conn.create_function('saw_first_claim_row', 0, lambda: reached.append(
            self.conn.execute('SELECT count(*) FROM verification_requests').fetchone()[0]))
        artifact = str(other).replace("'", "''")
        self.conn.execute("CREATE TEMP TRIGGER fail_second_claim BEFORE INSERT ON verification_requests "
                          "WHEN NEW.artifact = '" + artifact + "' BEGIN "
                          "SELECT saw_first_claim_row(); SELECT RAISE(ABORT, 'second claim insert'); END")
        self.conn.commit()
        tables = ('relays', 'bodies', 'recipients', 'edges', 'snapshots', 'verification_requests')
        before = {t: self.conn.execute('SELECT count(*) FROM ' + t).fetchone()[0] for t in tables}
        failure = None
        try:
            self.submit(draft(kind='PLAN-REVIEW', verdict='approve', parent=request.relay_id,
                              refs=('file:' + str(self.plan), 'file:' + str(other))), IMPL)
        except errors.EngineError as error:
            failure = error
        self.assertIsNotNone(failure, 'a second-lock insert failure must refuse the whole reply')
        self.assertEqual(failure.code, 'E-ADMISSION-HOOK')
        self.assertEqual(reached, [1], 'failure was injected after the first lock row')
        after = {t: self.conn.execute('SELECT count(*) FROM ' + t).fetchone()[0] for t in tables}
        self.assertEqual(after, before)

    def test_assign_reviewer_project_scope(self):
        # GC-16: removing the seat-project predicate must accept this wrong seat.
        foreign = 'foreign-reviewer'
        self.conn.execute("INSERT INTO seats (id, team_instance_id, role, state)"
                          " VALUES (?, 't9', 'orchestrator-reviewer', 'occupied')", (foreign,))
        self.conn.commit()
        with self.assertRaises(ValueError):
            claims.assign_reviewer(self.conn, 't1', foreign, 'operator', self.clock, surface='page')
        self.assertEqual(self.conn.execute('SELECT count(*) FROM reviewer_assignments').fetchone()[0], 0)

    def test_assign_reviewer_refuses_seat_that_cannot_answer(self):
        # T5-M5: refusing at the call must leave the existing assignment intact.
        claims.assign_reviewer(self.conn, 't1', SECOND.seat_id, 'operator', self.clock, surface='page')
        before = self.conn.execute('SELECT * FROM reviewer_assignments').fetchall()
        self.conn.execute("UPDATE seats SET state = 'stood-down' WHERE id = ?", (REVIEWER.seat_id,))
        self.conn.commit()
        with self.assertRaises(ValueError):
            claims.assign_reviewer(self.conn, 't1', REVIEWER.seat_id, 'operator', self.clock, surface='page')
        self.assertEqual(self.conn.execute('SELECT * FROM reviewer_assignments').fetchall(), before)
        self.conn.execute("UPDATE seats SET state = 'occupied' WHERE id = ?", (REVIEWER.seat_id,))
        self.conn.execute("UPDATE team_instances SET closed_at = 2 WHERE id = ?", (REVIEWER.team_instance_id,))
        self.conn.commit()
        with self.assertRaises(ValueError):
            claims.assign_reviewer(self.conn, 't1', REVIEWER.seat_id, 'operator', self.clock, surface='page')
        self.assertEqual(self.conn.execute('SELECT * FROM reviewer_assignments').fetchall(), before)
        claims.assign_reviewer(self.conn, 't1', IMPL.seat_id, 'operator', self.clock, surface='page')
        self.assertEqual(self.conn.execute('SELECT seat_id FROM reviewer_assignments WHERE team_instance_id = ?',
                                           ('t1',)).fetchone()[0], IMPL.seat_id)

    def test_reviewer_for_scope(self):
        # GC-17: all candidates are off-chain; only the project's open one counts.
        self.conn.execute("INSERT INTO team_instances (id, project_id, name, level, opened_at,"
                          " opened_by, closed_at)"
                          f" VALUES ('closed-p', '{PROJECT}', 'closed', 'orchestrator', 3, 'operator', 4)")
        for sid, tid in (('closed-reviewer', 'closed-p'), ('foreign-reviewer', 't9')):
            self.conn.execute("INSERT INTO seats (id, team_instance_id, role, state)"
                              " VALUES (?, ?, 'orchestrator-reviewer', 'occupied')", (sid, tid))
        self.conn.execute("UPDATE team_instances SET opened_at = 5 WHERE id = 't9'")
        self.conn.commit()
        self.assertEqual(claims.reviewer_for(self.conn, 't1'), REVIEWER.seat_id)

    def test_request_reaches_recorded_reviewer(self):
        # RR-M2: an assigned closed seat must never route to a reopened namesake.
        claims.assign_reviewer(self.conn, 't1', REVIEWER.seat_id, 'operator', self.clock, surface='page')
        self.conn.execute("UPDATE team_instances SET closed_at = 2 WHERE id = 't3'")
        self.conn.execute("INSERT INTO team_instances (id, project_id, name, level, opened_at, opened_by)"
                          f" VALUES ('reopened', '{PROJECT}', 'v3', 'orchestrator', 3, 'operator')")
        new = submit.SeatRef('reopened-reviewer', REVIEWER.address, REVIEWER.role, 'reopened', PROJECT)
        self.conn.execute("INSERT INTO seats (id, team_instance_id, role, state)"
                          " VALUES (?, ?, ?, 'occupied')", (new.seat_id, new.team_instance_id, new.role))
        self.conn.commit()
        resolve = self.directory.resolve
        self.directory.resolve = lambda address, sender: new if address == REVIEWER.address else resolve(address, sender)
        _, claim = self.claim()
        self.assertEqual(self.request(claim), (None, None),
                         'closed assignment must record no request, not reach a reopened seat')
        self.assertEqual(self.state(claim), 'pending')
        self.assertIsNone(claims.reviewer_for(self.conn, 't1'),
                          'a closed team assignment must select no reviewer')
        claims.assign_reviewer(self.conn, 't1', new.seat_id, 'operator', self.clock, surface='page')
        self.conn.execute("UPDATE seats SET state = 'stood-down' WHERE id = ?", (new.seat_id,))
        self.conn.commit()
        self.assertIsNone(claims.reviewer_for(self.conn, 't1'),
                          'a stood-down assignment in an open team must select no reviewer')

    def test_default_reviewer_is_the_claim_teams(self):
        # RR-M3: newest project reviewer must not override the nearest ancestor.
        self.conn.execute("UPDATE team_instances SET parent_instance_id = 't3' WHERE id = 't1'")
        self.conn.execute("INSERT INTO team_instances (id, project_id, name, level, opened_at, opened_by)"
                          f" VALUES ('other-orch', '{PROJECT}', 'other-orch', 'orchestrator', 5, 'operator')")
        self.conn.execute("INSERT INTO seats (id, team_instance_id, role, state)"
                          " VALUES ('other-orch-reviewer', 'other-orch', 'orchestrator-reviewer', 'occupied')")
        self.conn.commit()
        self.assertEqual(claims.reviewer_for(self.conn, 't1'), REVIEWER.seat_id)
        self.conn.execute("UPDATE team_instances SET parent_instance_id = NULL WHERE id = 't1'")
        self.conn.commit()
        self.assertIsNone(claims.reviewer_for(self.conn, 't1'), 'two off-chain reviewers give no default')
        self.conn.execute("UPDATE seats SET state = 'stood-down' WHERE id = ?", (REVIEWER.seat_id,))
        self.conn.commit()
        self.assertEqual(claims.reviewer_for(self.conn, 't1'), 'other-orch-reviewer')
        self.conn.execute("UPDATE seats SET state = 'occupied' WHERE id = ?", (REVIEWER.seat_id,))
        self.conn.commit()
        claims.assign_reviewer(self.conn, 't1', REVIEWER.seat_id, 'operator', self.clock, surface='page')
        self.conn.execute("UPDATE seats SET state = 'stood-down' WHERE id = ?", (REVIEWER.seat_id,))
        self.conn.commit()
        self.assertIsNone(claims.reviewer_for(self.conn, 't1'), 'a stood-down assignment is no reviewer')

    def test_request_names_locked_bytes(self):
        # SF-M1: copying main instead of the resolved commit makes a stale request.
        clean_git_environment(self)
        repo = Repo({'plan.md': 'git plan X\n'})
        self.addCleanup(repo.close)
        self.directory.checkouts['bivpak'] = repo.path
        locked_commit = git(repo.path, 'rev-parse', 'HEAD')
        _, claim = self.claim(paths=(), bundle='unused')
        request = self.submit(draft(kind='PLAN', needs='review', to=IMPL.address,
                                    refs=('bivpak@main:plan.md',)))
        claim = self.submit(draft(kind='PLAN-REVIEW', verdict='approve', parent=request.relay_id,
                                  refs=('bivpak@main:plan.md',)), IMPL)
        verification = self.request(claim)[0]
        git_edges = [edge for edge in queries.points_to(self.conn, verification)
                     if edge.target_type == 'git']
        body = self.conn.execute('SELECT body FROM bodies WHERE relay_id = ?', (verification,)).fetchone()[0].decode()
        self.assertEqual([edge.spelling for edge in git_edges],
                         ['bivpak@' + locked_commit + ':plan.md'],
                         'verification Git REF must name the locked commit, not main')
        for lock in claims.claim_locks(self.conn, claim.relay_id):
            self.assertIn(lock.content_sha256, body)
        repo.commit_files({'plan.md': 'git plan Y\n'})
        self.assertNotEqual(git(repo.path, 'rev-parse', 'HEAD'), locked_commit)
        self.assertEqual(git_edges[0].target_commit, locked_commit)
        self.assertEqual(git(repo.path, 'show', git_edges[0].target_rev + ':plan.md'), 'git plan X')

    def test_claims_read_no_bodies(self):
        _, claim = self.claim()
        self.assertEqual(self.state(claim), 'pending')
        self.verify(claim)
        attempts = []
        reader = BodyReader(self.conn, attempts)
        self.assertEqual(claims.verification_state(reader, claim.relay_id), 'approved')
        self.assertEqual(len(claims.claim_locks(reader, claim.relay_id)), 1)
        self.assertEqual(claims.reviewer_for(reader, 't1'), REVIEWER.seat_id)
        self.assertTrue(attempts)
        self.assertEqual(set(attempts), {'denied'})
        # Control: the same reading outside the readers' guard reaches the bodies.
        reader.execute('SELECT 1')
        self.assertEqual(attempts[-1], 'read')

    def test_own_filing_refusal_is_a_hook_fault(self):
        req = self.submit(draft(kind='PLAN', needs='review', to=IMPL.address,
                                refs=('file:' + str(self.plan),)))
        data = draft(kind='PLAN-REVIEW', verdict='approve', parent=req.relay_id,
                     refs=('file:' + str(self.plan),))
        before = self.counts()
        with mock.patch.object(submit, 'file_system_relay', side_effect=
                               errors.error_for('E-SNAPSHOT-NO-BYTES', handle=991, reason='no evidence store was configured when the request was submitted')):
            with self.assertRaises(errors.EngineError) as caught:
                self.submit(data, IMPL)
        self.assertEqual(caught.exception.code, 'E-ADMISSION-HOOK')
        self.assertEqual(caught.exception.params['kind'], 'AuthorityFilingFault')
        self.assertNotIn('handle', caught.exception.params)
        self.assertNotIn('reason', caught.exception.params)
        self.assertNotIn('no evidence store was configured', str(caught.exception.params))
        self.assertNotIn('991', str(caught.exception.params))
        after = self.counts()
        self.assertEqual(after.pop('refusals'), before.pop('refusals') + 1)
        self.assertEqual(after, before)
        self.assertEqual(self.conn.execute('SELECT code FROM refusals ORDER BY id DESC LIMIT 1').fetchone(),
                         ('E-ADMISSION-HOOK',))
        self.assertEqual(self.conn.execute('SELECT count(*) FROM verification_requests').fetchone()[0], 0)
        self.assertIsNotNone(self.submit(data, IMPL))

    def test_writers_own_their_transaction(self):
        from relay_engine.tests.test_records_slips import attach_renderer
        attach_renderer(self, PROJECT, Path(self.conn.execute('PRAGMA database_list').fetchone()[2]))
        _, claim = self.claim()
        calls = (lambda: claims.waive(self.conn, claim.relay_id, 'plan', 'operator', 'skip', self.clock, surface='page'),
                 lambda: claims.assign_reviewer(self.conn, 't1', SECOND.seat_id, 'operator', self.clock, surface='page'))
        for call, table in zip(calls, ('waivers', 'reviewer_assignments')):
            self.conn.execute('BEGIN IMMEDIATE')
            before = self.conn.total_changes
            with self.assertRaises(ValueError):
                call()
            self.assertTrue(self.conn.in_transaction)
            self.assertEqual(self.conn.total_changes, before)
            self.conn.rollback()
            # The proxy keeps the actual transaction and first write intact.
            with self.assertRaises(approvals.OutcomeUnknown):
                if table == 'waivers':
                    claims.waive(CommitFault(self.conn), claim.relay_id, 'plan', 'operator', 'skip', self.clock, surface='page')
                else:
                    claims.assign_reviewer(CommitFault(self.conn), 't1', SECOND.seat_id, 'operator', self.clock, surface='page')
            self.assertFalse(self.conn.in_transaction)
            self.assertEqual(self.conn.execute('SELECT count(*) FROM ' + table).fetchone()[0], 0)
            call()
            self.assertFalse(self.conn.in_transaction)
            self.assertEqual(self.conn.execute('SELECT count(*) FROM ' + table).fetchone()[0], 1)


class TestRuleHClaims(ClaimStore):
    """Waiver frontier and two-query H reads, with real claim admissions."""

    def test_waive_frontier_reads_own_project(self):
        # W-PROJ: another project's higher handles do not set this frontier.
        from relay_engine.tests.test_submit import FOREIGN
        _, claim = self.claim()
        for _ in range(12):
            self.submit(draft(to=FOREIGN.address), FOREIGN)
        highest = {project: value for project, value in self.conn.execute(
            'SELECT project_id, max(handle) FROM relays GROUP BY project_id')}
        self.assertGreater(highest[PROJECT_Q], highest[PROJECT])
        claims.waive(self.conn, claim.relay_id, 'plan', 'operator', 'own frontier', self.clock, surface='page')
        recorded = self.conn.execute('SELECT after_handle FROM waivers WHERE claim_relay_id = ?',
                                     (claim.relay_id,)).fetchone()[0]
        self.assertEqual(recorded, highest[PROJECT])

    def test_standing_objection_statement_count_many_claims(self):
        # H-PER-CLAIM: one lookup pair, even with several matching claims.
        admitted = [self.claim()[1] for _ in range(3)]
        claims.waive(self.conn, admitted[0].relay_id, 'plan', 'operator', 'waive one', self.clock, surface='page')
        statements = []
        self.conn.set_trace_callback(statements.append)
        try:
            claims.standing_objection(self.conn, PROJECT, str(self.plan),
                                      hashlib.sha256(self.plan.read_bytes()).hexdigest())
        finally:
            self.conn.set_trace_callback(None)
        self.assertEqual(len(statements), 3, statements)

    def test_standing_objection_executes_the_constants(self):
        # SQL-INLINE: explain and execute must refer to the same statement text.
        statements = []
        class RecordingConnection:
            def __init__(self, conn):
                self.conn = conn
            @property
            def in_transaction(self):
                return self.conn.in_transaction
            def set_authorizer(self, callback):
                self.conn.set_authorizer(callback)
            def execute(self, sql, parameters=()):
                statements.append(sql)
                return self.conn.execute(sql, parameters)
        claims.standing_objection(RecordingConnection(self.conn), PROJECT, str(self.plan),
                                  hashlib.sha256(self.plan.read_bytes()).hexdigest())
        self.assertEqual(statements, [claims.STANDING_VERDICTS_SQL, claims.STANDING_WAIVERS_SQL, restore_cancel.CUT_SQL])

    def test_rule_h_statements_use_bytes_index(self):
        # IDX-DROP: both actual statements have the artifact/content access path.
        for statement in (claims.STANDING_VERDICTS_SQL, claims.STANDING_WAIVERS_SQL):
            with self.subTest(statement=statement):
                plan = self.conn.execute('EXPLAIN QUERY PLAN ' + statement,
                                         (PROJECT, 'a', 's')).fetchall()
                import re
                self.assertEqual(len(plan), 3, plan)
                rows = []
                for row in plan:
                    self.assertTrue(row[3].startswith('SEARCH '), plan)
                    found = re.match(r'^(?:SEARCH|SCAN) (?:TABLE )?(\w+) .*?INDEX (\w+)', row[3])
                    self.assertIsNotNone(found, plan)
                    rows.append(found.groups())
                self.assertEqual(rows[0], ('v', 'verification_requests_bytes'), plan)
                if statement == claims.STANDING_VERDICTS_SQL:
                    self.assertEqual([alias for alias, _ in rows], ['v', 'c', 'r'], plan)
                    self.assertEqual(rows[2], ('r', 'relays_parent'), plan)

    def test_waive_records_after_handle(self):
        # An older wall-clock value must not replace the relay frontier.
        _, claim = self.claim()
        self.submit(draft(kind='SITREP', to=IMPL.address))
        highest = self.conn.execute('SELECT max(handle) FROM relays WHERE project_id = ?',
                                    (PROJECT,)).fetchone()[0]
        claims.waive(self.conn, claim.relay_id, 'plan', 'operator', 'waive', self.clock, surface='page')
        recorded = self.conn.execute('SELECT after_handle FROM waivers WHERE claim_relay_id = ?',
                                     (claim.relay_id,)).fetchone()[0]
        self.assertEqual(recorded, highest)

    def test_standing_objection_statement_count(self):
        # Count both H queries and ensure the frontier read is in the write TX.
        _, claim = self.claim()
        trace = []
        self.conn.set_trace_callback(trace.append)
        try:
            claims.standing_objection(self.conn, PROJECT, str(self.plan),
                                      hashlib.sha256(self.plan.read_bytes()).hexdigest())
        finally:
            self.conn.set_trace_callback(None)
        self.assertEqual(len(trace), 3, trace)
        self.assertIn('verification_requests', trace[0])
        self.assertIn('waivers', trace[1])
        trace = []
        conn = self.conn

        class TracedWriter:
            def __getattr__(self, name):
                return getattr(conn, name)

            def set_trace_callback(self, observer):
                def both(statement):
                    trace.append(statement)
                    if observer is not None:
                        observer(statement)
                conn.set_trace_callback(both)

        writer = TracedWriter()
        writer.set_trace_callback(None)
        try:
            claims.waive(writer, claim.relay_id, 'plan', 'operator', 'waive', self.clock, surface='page')
        finally:
            conn.set_trace_callback(None)
        begin = trace.index('BEGIN IMMEDIATE')
        end = trace.index('COMMIT')
        reads = [i for i, statement in enumerate(trace) if 'max(handle)' in statement.lower()]
        self.assertEqual(len(reads), 1, trace)
        self.assertLess(begin, reads[0], trace)
        self.assertLess(reads[0], end, trace)


class TestStandingObjection(ClaimStore):
    """Characterize the singular result over claims for the same locked bytes."""

    def standing(self, project=PROJECT):
        return claims.standing_objection(self.conn, project, str(self.plan),
                                         hashlib.sha256(self.plan.read_bytes()).hexdigest())

    def waive(self, claim):
        return claims.waive(self.conn, claim.relay_id, 'plan', submit.OPERATOR_SEAT_ID,
                            'waive this claim', self.clock, surface='page')

    def object_to(self, claim):
        self.assertEqual(self.request(claim)[1], REVIEWER.seat_id)
        review = self.verify(claim, 'must-revise')
        return review, claims.StandingObjection(review.relay_id, claim.relay_id, 'must-revise')

    def test_cut_preserves_objection(self):
        _, claim = self.claim()
        review, expected = self.object_to(claim)
        cut = restore_cancel.cancel_all(self.conn, PROJECT, 'cut-objection', self.clock)
        self.assertLessEqual(review.handle, cut.cut_handle)

        trace = []
        digest = hashlib.sha256(self.plan.read_bytes()).hexdigest()
        self.conn.set_trace_callback(trace.append)
        try:
            actual = claims.standing_objection(self.conn, PROJECT, str(self.plan), digest)
        finally:
            self.conn.set_trace_callback(None)
        self.assertEqual(actual, expected)
        self.assertEqual(len(trace), 4, trace)
        # SQLite expands bound values in its trace. Match the three fixed reads in order.
        reads = (claims.STANDING_VERDICTS_SQL, claims.STANDING_WAIVERS_SQL, restore_cancel.CUT_SQL)
        for statement, sql in zip(trace[:3], reads):
            self.assertTrue(statement.startswith(sql.partition('?')[0]), statement)
        self.assertIn('FROM imported_relays i WHERE i.relay_id = r.id', trace[3])
        self.assertIn('FROM relays r WHERE r.id IN (', trace[3])
        self.assertIn(claim.relay_id, trace[3])
        self.assertIn(review.relay_id, trace[3])

    def test_cut_approval_does_not_replace_objection(self):
        _, first = self.claim()
        review, expected = self.object_to(first)
        _, second = self.claim()
        self.assertEqual(self.request(second)[1], REVIEWER.seat_id)
        approval = self.verify(second)
        self.assertLess(review.handle, approval.handle)
        cut = restore_cancel.cancel_all(self.conn, PROJECT, 'cut-approval', self.clock)
        self.assertLessEqual(second.handle, cut.cut_handle)
        self.assertEqual(self.standing(), expected)

    def test_newest_approval_replaces_own_objection(self):
        _, first = self.claim()
        review, expected = self.object_to(first)
        self.assertEqual(self.standing(), expected)
        _, second = self.claim()
        self.assertEqual(self.request(second)[1], REVIEWER.seat_id)
        approval = self.verify(second)
        self.assertLess(review.handle, approval.handle)
        self.assertIsNone(self.standing())

    def test_waived_claim_excludes_later_objection(self):
        _, claim = self.claim()
        waiver = self.waive(claim)
        review, _ = self.object_to(claim)
        self.assertGreater(review.handle, waiver.after_handle)
        self.assertIsNone(self.standing())

    def test_sibling_at_frontier_does_not_stand(self):
        _, first = self.claim()
        _, sibling = self.claim()
        self.assertNotEqual(first.relay_id, sibling.relay_id)
        review, expected = self.object_to(sibling)
        self.assertEqual(self.standing(), expected)
        waiver = self.waive(first)
        self.assertEqual(review.handle, waiver.after_handle)
        self.assertIsNone(self.standing())

    def test_sibling_above_frontier_stands(self):
        _, first = self.claim()
        waiver = self.waive(first)
        _, sibling = self.claim()
        review, expected = self.object_to(sibling)
        self.assertGreater(review.handle, waiver.after_handle)
        self.assertEqual(self.standing(), expected)

    def test_waived_approval_cannot_mask_sibling(self):
        _, first = self.claim()
        waiver = self.waive(first)
        _, sibling = self.claim()
        review, expected = self.object_to(sibling)
        self.assertGreater(review.handle, waiver.after_handle)
        self.assertEqual(self.standing(), expected)
        self.assertEqual(self.request(first)[1], REVIEWER.seat_id)
        approval = self.verify(first)
        self.assertGreater(approval.handle, review.handle)
        self.assertEqual(self.standing(), expected)

    def test_other_project_excludes_objection(self):
        _, claim = self.claim()
        _, expected = self.object_to(claim)
        self.assertEqual(self.standing(), expected)
        self.assertIsNone(self.standing(PROJECT_Q))


class TestStandingObjections(ClaimStore):
    """Read all standing reviews for one artifact and digest."""

    def second_claim(self):
        claims.assign_reviewer(self.conn, IMPL.team_instance_id, SECOND.seat_id,
                               submit.OPERATOR_SEAT_ID, self.clock, surface='page')
        _, claim = self.claim()
        self.assertEqual(self.request(claim)[1], SECOND.seat_id)
        return claim

    def test_plural_keeps_one_objection_per_reviewer(self):
        self.assertTrue(callable(getattr(claims, 'standing_objections', None)))
        digest = hashlib.sha256(self.plan.read_bytes()).hexdigest()
        _, first = self.claim()
        self.verify(first, 'must-revise')
        _, later = self.claim()
        second = self.second_claim()
        other = self.verify(second, 'must-revise', sender=SECOND)
        newest = self.verify(later, 'human-decision-required')
        self.assertGreater(newest.handle, other.handle)

        rows = claims.standing_objections(self.conn, PROJECT, str(self.plan), digest)
        self.assertCountEqual(rows, [
            claims.Objection(newest.handle, newest.relay_id, later.relay_id,
                             'human-decision-required', REVIEWER.seat_id),
            claims.Objection(other.handle, other.relay_id, second.relay_id,
                             'must-revise', SECOND.seat_id),
        ])
        self.assertEqual(claims.standing_objection(self.conn, PROJECT, str(self.plan), digest),
                         claims.StandingObjection(newest.relay_id, later.relay_id,
                                                  'human-decision-required'))

    def test_plural_excludes_replaced_and_other_bytes(self):
        self.assertTrue(callable(getattr(claims, 'standing_objections', None)))
        original = self.plan.read_bytes()
        digest = hashlib.sha256(original).hexdigest()
        _, first = self.claim()
        self.verify(first, 'must-revise')
        second = self.second_claim()
        review = self.verify(second, 'must-revise', sender=SECOND)
        self.verify(first, 'approve')
        self.assertEqual(self.state(first), 'approved')
        expected = claims.Objection(review.handle, review.relay_id, second.relay_id,
                                    'must-revise', SECOND.seat_id)
        self.assertEqual(claims.standing_objections(self.conn, PROJECT, str(self.plan), digest),
                         [expected])

        # Either a path-only or a digest-only match would replace the surviving review.
        self.plan.write_bytes(original + b'changed\n')
        _, changed = self.claim()
        self.verify(changed, 'human-decision-required', sender=SECOND)
        other = self.plan.with_name('other.md')
        other.write_bytes(original)
        _, sibling = self.claim(paths=(other,))
        self.verify(sibling, 'human-decision-required', sender=SECOND)
        self.assertEqual(claims.standing_objections(self.conn, PROJECT, str(self.plan), digest),
                         [expected])


class TestWaiverContext(ClaimStore):
    """Read real approvals. Project exceptional records only on the fixture connection."""

    def handle(self, relay_id):
        return self.conn.execute('SELECT handle FROM relays WHERE id=?', (relay_id,)).fetchone()[0]

    def pins(self, claim, kind='plan'):
        return dict(claim_relay_id=claim.relay_id, claim_kind=kind,
                    expected_request_relay_id=self.request(claim)[0])

    def context(self, claim, kind='plan', *, conn=None):
        return claims.waiver_context(conn or self.conn, PROJECT, self.pins(claim, kind))

    def missing(self, context):
        return [(m.field, m.number, m.request_index, m.review_handle) for m in context.missing]

    def locks(self, claim):
        return sorted(claims.claim_locks(self.conn, claim.relay_id), key=lambda x: x.snapshot_handle)

    def edge(self, lock):
        return self.conn.execute('SELECT edge_id FROM snapshots WHERE handle=?',
                                 (lock.snapshot_handle,)).fetchone()[0]

    def unassigned(self):
        self.conn.execute("UPDATE seats SET state='stood-down' WHERE id=?", (REVIEWER.seat_id,))
        self.conn.commit()
        request, claim = self.claim()
        self.assertEqual(self.request(claim), (None, None))
        return request, claim

    def stamped(self):
        from types import SimpleNamespace
        from relay_engine.tests.test_authority_stamp import StampFixture

        request = StampFixture.make_request(self, 'PLAN', self.plan)
        stamp = StampFixture.stamp_request(self, request)
        notice = stamp.notice_relay_id
        self.assertEqual(self.conn.execute('SELECT sender_special FROM relays WHERE id=?',
                                           (notice,)).fetchone(), (submit.SYSTEM,))
        return request, SimpleNamespace(relay_id=notice, handle=self.handle(notice)), stamp

    def git_claim(self):
        clean_git_environment(self)
        repo = Repo({'docs/plan.md': 'git plan\n'})
        self.addCleanup(repo.close)
        self.directory.checkouts['bivpak'] = repo.path
        refs = ('bivpak@main:docs/plan.md',)
        request = self.submit(draft(kind='PLAN', needs='review', to=IMPL.address, refs=refs))
        claim = self.submit(draft(kind='PLAN-REVIEW', verdict='approve',
                                  parent=request.relay_id, refs=refs), IMPL)
        return request, claim

    def projection(self, table, key, value, **changes):
        """Shadow one row, or omit it if changes is empty. All values are fixture data."""
        from contextlib import contextmanager

        def literal(v):
            return self.conn.execute('SELECT quote(?)', (v,)).fetchone()[0]

        @contextmanager
        def scoped():
            columns = [row[1] for row in self.conn.execute(f'PRAGMA main.table_info({table})')]
            self.assertIn(key, columns)
            self.assertTrue(set(changes) <= set(columns))
            select = f'SELECT * FROM main.{table} WHERE {key}=?'
            original, = self.conn.execute(select, (value,)).fetchall()
            expected = tuple(changes.get(k, v) for k, v in zip(columns, original))
            condition = f'{key}={literal(value)}'
            fields = [f'CASE WHEN {condition} THEN {literal(changes[k])} ELSE {k} END AS {k}'
                      if k in changes else k for k in columns]
            where = '' if changes else f' WHERE NOT ({condition})'
            self.conn.execute('SAVEPOINT projected')
            try:
                if table == 'verification_requests':
                    fields.append('rowid AS rowid')
                self.conn.execute(f'CREATE TEMP VIEW {table} AS SELECT '
                                  f'{", ".join(fields)} FROM main.{table}{where}')
                rows = self.conn.execute(f'SELECT {", ".join(columns)} FROM {table} WHERE {key}=?',
                                         (value,)).fetchall()
                # Do not print the rows. A relay row can contain a subject.
                self.assertTrue(rows == ([expected] if changes else []))
                self.assertTrue(self.conn.execute(select, (value,)).fetchone() == original)
                yield
                self.assertTrue(self.conn.in_transaction)
            finally:
                self.conn.execute('ROLLBACK TO projected')
                self.conn.execute('RELEASE projected')
                self.assertIsNone(self.conn.execute(
                    "SELECT 1 FROM sqlite_temp_master WHERE type='view' AND name=?", (table,)
                ).fetchone())
                self.assertTrue(self.conn.execute(select, (value,)).fetchone() == original)
                self.assertEqual(self.conn.execute('PRAGMA foreign_key_check').fetchall(), [])

        return scoped()

    def objected(self, *, subject='s'):
        refs = ('file:' + str(self.plan),)
        request = self.submit(draft(kind='PLAN', needs='review', to=IMPL.address, refs=refs))
        claim = self.submit(draft(kind='PLAN-REVIEW', verdict='approve', parent=request.relay_id,
                                  refs=refs, subject=subject), IMPL, submission_key='context-approval')
        review = self.verify(claim, 'must-revise')
        return claim, review

    def identities(self, claim, review, address, *, reviewer=REVIEWER.address):
        context = self.context(claim)
        self.assertEqual(context.claim.handle, claim.handle)
        self.assertEqual(context.claim.approver_address, address)
        self.assertEqual(context.objections_total, 1)
        row, = context.objections
        self.assertEqual((row.review_handle, row.claim_handle), (review.handle, claim.handle))
        self.assertEqual(row.claim_approver_address, address)
        self.assertEqual(row.reviewer_address, reviewer)
        fields = [(m.field, m.review_handle) for m in context.missing
                  if m.field in ('claim_approver_address', 'objection_claim_approver_address')]
        self.assertCountEqual(fields, [] if address is not None else [
            ('claim_approver_address', None), ('objection_claim_approver_address', review.handle)])
        return context

    def sender_view(self, claim, review, special):
        normal = self.identities(claim, review, IMPL.address)
        self.assertEqual(normal.claim.origin, 'review')
        self.assertFalse(normal.missing)
        self.assertIsNone(self.conn.execute(
            'SELECT 1 FROM relays WHERE sender_special=? AND submission_key=?',
            (special, 'context-approval')).fetchone())
        self.assertEqual(self.conn.execute(
            'SELECT sender_seat_id, sender_special, kind, submission_key FROM main.relays WHERE id=?',
            (claim.relay_id,)).fetchone(), (IMPL.seat_id, None, 'PLAN-REVIEW', 'context-approval'))
        self.assertIsNone(self.conn.execute(
            'SELECT 1 FROM approvals WHERE notice_relay_id=?', (claim.relay_id,)).fetchone())
        self.assertEqual(self.conn.execute('SELECT locked_by FROM snapshots WHERE handle=?',
                                           (normal.files[0].lock_ref,)).fetchone(), (claim.relay_id,))
        return self.projection('relays', 'id', claim.relay_id, sender_seat_id=None,
                               sender_special=special)

    def test_number_equal_and_withheld_labels(self):
        self.assertTrue(callable(getattr(claims, 'waiver_context', None)))
        original = self.plan.read_bytes()
        paths = []
        for folder, name in [('a', 'same.md'), ('b', 'same.md'),
                             ('c', 'hide\\one.md'), ('d', 'hide\\two.md')]:
            path = self.plan.parent / folder / name
            path.parent.mkdir()
            path.write_bytes(original)
            paths.append(path)
        refs = tuple('file:' + str(p) for p in paths)
        request = self.submit(draft(kind='PLAN', needs='review', to=IMPL.address, refs=refs))
        claim = self.submit(draft(kind='PLAN-REVIEW', verdict='approve', parent=request.relay_id,
                                  refs=refs[::-1]), IMPL)
        first = self.verify(claim, 'must-revise')
        claims.assign_reviewer(self.conn, IMPL.team_instance_id, SECOND.seat_id,
                               submit.OPERATOR_SEAT_ID, self.clock, surface='page')
        _, other = self.claim(paths=(paths[1], paths[3]))
        last = self.verify(other, 'must-revise', sender=SECOND)
        locks = self.locks(claim)
        self.assertEqual([lock.artifact for lock in locks], list(map(str, paths)))
        context = self.context(claim)
        self.assertEqual([(f.number, f.lock_ref) for f in context.files],
                         [(i, lock.snapshot_handle) for i, lock in enumerate(locks, 1)])
        self.assertEqual([f.label for f in context.files], ['same.md', 'same.md', None, None])
        self.assertEqual([f.label_state for f in context.files], ['shown'] * 2 + ['withheld'] * 2)
        self.assertEqual({f.digest for f in context.files}, {hashlib.sha256(original).hexdigest()})
        self.assertEqual([(r.review_handle, list(r.files)) for r in context.objections],
                         [(last.handle, [2, 4]), (first.handle, [1, 2, 3, 4])])
        self.assertFalse(context.missing)

    def test_stamp_uses_snapshot_request(self):
        self.assertTrue(callable(getattr(claims, 'waiver_context', None)))
        request, claim, stamp = self.stamped()
        context = self.context(claim)
        self.assertEqual((context.claim.origin, context.claim.handle), ('stamp', claim.handle))
        self.assertEqual([r.handle for r in context.requests], [request.handle])
        self.assertEqual([f.lock_ref for f in context.files], list(stamp.locked_handles))
        self.assertEqual(context.files[0].request_index, context.requests[0].index)
        self.assertEqual(context.review_request.handle, self.handle(self.request(claim)[0]))
        self.assertNotEqual(request.handle, context.review_request.handle)

    def test_unassigned_keeps_snapshot_request(self):
        self.assertTrue(callable(getattr(claims, 'waiver_context', None)))
        request, claim = self.unassigned()
        claims.assign_reviewer(self.conn, IMPL.team_instance_id, SECOND.seat_id,
                               submit.OPERATOR_SEAT_ID, self.clock, surface='page')
        context = self.context(claim)
        self.assertIsNone(context.review_request)
        self.assertIsNone(context.reviewer)
        self.assertEqual([r.handle for r in context.requests], [request.handle])
        self.assertEqual(context.files[0].request_index, context.requests[0].index)
        self.assertFalse(context.missing)

    def test_distinct_requests_and_indexes(self):
        self.assertTrue(callable(getattr(claims, 'waiver_context', None)))
        paths = (self.plan, self.design, self.plan.with_name('third.md'))
        paths[2].write_bytes(b'third\n')
        request, claim = self.claim('design', paths=paths)
        self.verify(claim)
        other, _ = self.claim('design', paths=(paths[2],))
        locks = self.locks(claim)
        context = self.context(claim, 'design')
        self.assertEqual((context.claim.kind, context.state), ('design', 'approved'))
        self.assertEqual(tuple(context.checks), tuple(claims.CLAIM_CHECKS['design']))
        self.assertEqual(context.review_request.handle, self.handle(self.request(claim)[0]))
        self.assertNotIn(context.review_request.handle, (request.handle, other.handle))
        self.assertEqual({lock.request_relay_id for lock in locks}, {request.relay_id})
        self.assertEqual([r.handle for r in context.requests], [request.handle])
        self.assertEqual([f.request_index for f in context.files], [context.requests[0].index] * 3)
        # Admission locks only the parent request. Both request IDs below are real.
        with self.projection('verification_requests', 'snapshot_handle', locks[2].snapshot_handle,
                             snapshot_request_relay_id=other.relay_id):
            mixed = self.context(claim, 'design')
            self.assertFalse(mixed.missing)
            self.assertEqual([r.handle for r in mixed.requests], [request.handle, other.handle])
            left, right = (r.index for r in mixed.requests)
            self.assertNotEqual(left, right)
            self.assertEqual([f.request_index for f in mixed.files], [left, left, right])
            self.assertEqual(mixed.review_request.handle, context.review_request.handle)

    def test_reviewer_answerability(self):
        self.assertTrue(callable(getattr(claims, 'waiver_context', None)))
        _, claim = self.claim()
        self.assertIs(self.context(claim).reviewer.can_answer, True)
        cases = [("UPDATE seats SET state='stood-down' WHERE id=?", REVIEWER.seat_id),
                 ('UPDATE team_instances SET closed_at=2 WHERE id=?', REVIEWER.team_instance_id)]
        for sql, key in cases:
            self.conn.execute('SAVEPOINT inactive')
            try:
                self.assertEqual(self.conn.execute(sql, (key,)).rowcount, 1)
                context = self.context(claim)
                self.assertIs(context.reviewer.can_answer, False)
                self.assertEqual(context.reviewer.address, REVIEWER.address)
                self.assertFalse(context.missing)
            finally:
                self.conn.execute('ROLLBACK TO inactive')
                self.conn.execute('RELEASE inactive')

    def test_unreadable_reviewer_address(self):
        self.assertTrue(callable(getattr(claims, 'waiver_context', None)))
        _, claim = self.claim()
        normal = self.context(claim)
        self.assertEqual(normal.reviewer.address, REVIEWER.address)
        self.assertIs(normal.reviewer.can_answer, True)
        self.assertFalse(normal.missing)
        with self.bad_team():
            context = self.context(claim)
            self.assertIsNone(context.reviewer.address)
            self.assertIs(context.reviewer.can_answer, True)
            self.assertEqual(self.missing(context), [('reviewer_address', None, None, None)])
        for table, key in [('seats', REVIEWER.seat_id), ('team_instances', REVIEWER.team_instance_id)]:
            with self.projection(table, 'id', key), mock.patch.object(
                    claims, 'reviewer_can_answer', wraps=claims.reviewer_can_answer) as check:
                context = self.context(claim)
                check.assert_not_called()
                self.assertIsNone(context.reviewer.address)
                self.assertIsNone(context.reviewer.can_answer)
                self.assertCountEqual(self.missing(context), [
                    ('reviewer_address', None, None, None), ('can_answer', None, None, None)])

    def test_merge_objections_by_review(self):
        self.assertTrue(callable(getattr(claims, 'waiver_context', None)))
        _, claim = self.claim(paths=(self.plan, self.design))
        self.verify(claim, 'must-revise')
        own = self.verify(claim, 'human-decision-required')
        claims.assign_reviewer(self.conn, IMPL.team_instance_id, SECOND.seat_id,
                               submit.OPERATOR_SEAT_ID, self.clock, surface='page')
        _, sibling = self.claim(paths=(self.design,))
        latest = self.verify(sibling, 'must-revise', sender=SECOND)
        self.plan.write_bytes(b'new bytes\n')
        _, changed = self.claim()
        self.verify(changed, 'must-revise', sender=SECOND)
        context = self.context(claim)
        self.assertEqual(context.objections_total, 2)
        self.assertEqual([(r.review_handle, r.claim_handle, r.verdict, list(r.files))
                          for r in context.objections], [
            (latest.handle, sibling.handle, 'must-revise', [2]),
            (own.handle, claim.handle, 'human-decision-required', [1, 2])])

    def test_list_newest_64_of_70(self):
        self.assertTrue(callable(getattr(claims, 'waiver_context', None)))
        paths = [self.plan.with_name(str(i)) for i in range(70)]
        for path in paths:
            path.write_bytes(b'shared\n')
        _, claim = self.claim(paths=paths)
        numbers = {lock.artifact: i for i, lock in enumerate(self.locks(claim), 1)}
        expected = []
        for path in paths:
            _, sibling = self.claim(paths=(path,))
            review = self.verify(sibling, 'must-revise')
            expected.append((review.handle, sibling.handle, [numbers[str(path)]]))
        context = self.context(claim)
        self.assertEqual(context.objections_total, 70)
        self.assertEqual([(r.review_handle, r.claim_handle, list(r.files)) for r in context.objections],
                         expected[::-1][:64])

    def test_missing_optional_facts(self):
        self.assertTrue(callable(getattr(claims, 'waiver_context', None)))
        request, claim = self.git_claim()
        lock, = self.locks(claim)
        initial = self.context(claim)
        self.assertFalse(initial.missing)
        self.assertTrue(initial.claim.subject is not None and initial.requests[0].subject is not None)
        index = initial.requests[0].index
        with self.projection('relays', 'id', claim.relay_id, subject=None):
            context = self.context(claim)
            self.assertTrue(context.claim.subject is None)
            self.assertEqual(self.missing(context), [('claim_subject', None, None, None)])
        with self.projection('relays', 'id', request.relay_id, subject=None):
            context = self.context(claim)
            self.assertTrue(context.requests[0].subject is None)
            self.assertEqual(self.missing(context), [('request_subject', None, index, None)])
        self.assertEqual(initial.files[0].label, 'docs/plan.md')
        with self.projection('edges', 'id', self.edge(lock), target_path=None):
            self.check_missing_label(claim)
        repo, = self.conn.execute('SELECT id FROM repositories WHERE project_id=? AND name=?',
                                  (PROJECT, 'bivpak')).fetchone()
        self.assertEqual(initial.files[0].repository, 'bivpak')
        with self.projection('repositories', 'id', repo):
            context = self.context(claim)
            self.assertIsNone(context.files[0].repository)
            self.assertEqual(self.missing(context), [('file_repository', 1, None, None)])
        with self.projection('seats', 'id', REVIEWER.seat_id):
            context = self.context(claim)
            self.assertIsNone(context.reviewer.can_answer)
            self.assertIsNone(context.reviewer.address)
            self.assertCountEqual(self.missing(context), [
                ('reviewer_address', None, None, None), ('can_answer', None, None, None)])

    def check_missing_label(self, claim):
        context = self.context(claim)
        self.assertIsNone(context.files[0].label)
        self.assertEqual(context.files[0].label_state, 'shown')
        self.assertEqual(self.missing(context), [('file_label', 1, None, None)])

    def test_legitimate_nulls_are_not_missing(self):
        self.assertTrue(callable(getattr(claims, 'waiver_context', None)))
        _, claim = self.unassigned()
        self.assertEqual(self.context(claim).files[0].label, self.plan.name)
        with self.projection('edges', 'id', self.edge(self.locks(claim)[0]), target_path=''):
            context = self.context(claim)
            self.assertIsNone(context.review_request)
            self.assertIsNone(context.reviewer)
            self.assertIsNone(context.files[0].repository)
            self.assertIsNone(context.files[0].label)
            self.assertEqual(context.files[0].label_state, 'withheld')
            self.assertFalse(context.missing)

    def test_labels_hide_private_coordinates(self):
        self.assertTrue(callable(getattr(claims, 'waiver_context', None)))
        _, claim = self.claim()
        lock, = self.locks(claim)
        context = self.context(claim)
        self.assertEqual(context.files[0].label, self.plan.name)
        self.assertIsNone(context.files[0].repository)
        self.assertTrue(str(self.plan.parent) not in repr(context))
        for path in ('', '/private/a\x1fb', '/private/left\\right'):
            with self.projection('edges', 'id', self.edge(lock), target_path=path):
                result = self.context(claim)
                self.assertEqual(result.files[0].label_state, 'withheld')
                self.assertIsNone(result.files[0].label)
                self.assertFalse(result.missing)
        _, git_claim = self.git_claim()
        git_lock, = self.locks(git_claim)
        git_context = self.context(git_claim)
        row, = git_context.files
        self.assertEqual((row.repository, row.label, row.label_state),
                         ('bivpak', 'docs/plan.md', 'shown'))
        repository_id = git_lock.artifact.partition(':')[0]
        for private in (repository_id, git_lock.artifact, str(self.directory.checkout('bivpak'))):
            self.assertTrue(private not in repr(git_context))

    def foreign_claim(self, path):
        from relay_engine.tests.test_submit import FOREIGN
        from relay_engine.tests.test_slips import QIMPL, QREVIEWER

        # Same foreign identities and resolution as SlipStore, on this disposable ledger.
        self.conn.execute('INSERT INTO team_instances'
                          ' (id, project_id, name, level, opened_at, opened_by)'
                          " VALUES (?, ?, 'v3', 'orchestrator', 1, ?)",
                          (QREVIEWER.team_instance_id, PROJECT_Q, submit.OPERATOR_SEAT_ID))
        for seat in (QIMPL, QREVIEWER):
            self.conn.execute("INSERT INTO seats (id, team_instance_id, role, state)"
                              " VALUES (?, ?, ?, 'occupied')",
                              (seat.seat_id, seat.team_instance_id, seat.role))
            self.conn.execute('INSERT INTO seat_occupants (id, seat_id, key_id, key_verifier,'
                              " issued_at) VALUES (?, ?, ?, 'v', 1)",
                              ('o-' + seat.seat_id, seat.seat_id, 'k-' + seat.seat_id))
        self.conn.commit()
        resolve = self.directory.resolve

        def in_project(address, sender):
            if sender.project_id == PROJECT_Q:
                for seat in (FOREIGN, QIMPL, QREVIEWER):
                    if address in (seat.address, seat.address.partition('@')[0]):
                        return seat
            return resolve(address, sender)

        self.directory.resolve = in_project
        refs = ('file:' + str(path),)
        request = self.submit(draft(kind='PLAN', needs='review', to=QIMPL.address, refs=refs), FOREIGN)
        other = self.submit(draft(kind='PLAN-REVIEW', verdict='approve', parent=request.relay_id,
                                  to=FOREIGN.address, refs=refs), QIMPL)
        return request, other

    def test_context_excludes_foreign_objections(self):
        self.assertTrue(callable(getattr(claims, 'waiver_context', None)))
        from relay_engine.tests.test_slips import QREVIEWER

        _, local = self.claim()
        local_top = self.handle(self.request(local)[0])
        _, other = self.foreign_claim(self.plan)
        review = self.verify(other, 'must-revise', sender=QREVIEWER)
        lock, = self.locks(local)
        self.assertGreater(review.handle, local_top)
        self.assertEqual(claims.standing_objection(self.conn, PROJECT_Q, lock.artifact,
                                                   lock.content_sha256),
                         claims.StandingObjection(review.relay_id, other.relay_id, 'must-revise'))
        context = self.context(local)
        self.assertEqual(context.observed_handle, local_top)
        self.assertEqual(context.objections_total, 0)
        self.assertFalse(context.objections)

    def test_context_observes_one_snapshot(self):
        self.assertTrue(callable(getattr(claims, 'waiver_context', None)))
        self.assertEqual(self.conn.execute('PRAGMA journal_mode=WAL').fetchone(), ('wal',))
        _, claim = self.claim()
        pins = self.pins(claim)
        path = self.conn.execute('PRAGMA database_list').fetchone()[2]
        reader = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(reader.close)

        def observe(write):
            # Commit on the sealed writer after the reader's first SELECT has run.
            reads, committed = [], []

            def between(statement):
                if statement.lstrip().upper().startswith(('SELECT', 'WITH')):
                    reads.append(reader.in_transaction)
                    if len(reads) == 2:
                        committed.append(write())

            reader.set_trace_callback(between)
            try:
                result = claims.waiver_context(reader, PROJECT, pins)
            finally:
                reader.set_trace_callback(None)
            self.assertGreaterEqual(len(reads), 2)
            self.assertTrue(all(reads))
            self.assertFalse(reader.in_transaction)
            self.assertEqual(len(committed), 1)
            return result, committed[0]

        top = self.handle(pins['expected_request_relay_id'])
        old, review = observe(lambda: self.verify(claim, 'must-revise'))
        self.assertEqual((old.observed_handle, old.state, old.objections_total), (top, 'pending', 0))
        current = claims.waiver_context(reader, PROJECT, pins)
        self.assertEqual((current.observed_handle, current.state), (review.handle, 'objected'))
        self.assertEqual([r.review_handle for r in current.objections], [review.handle])
        during, waiver = observe(lambda: self.waive(claim))
        self.assertEqual((during.observed_handle, during.state), (review.handle, 'objected'))
        self.assertEqual([r.review_handle for r in during.objections], [review.handle])
        final = claims.waiver_context(reader, PROJECT, pins)
        self.assertEqual((final.observed_handle, final.state, final.objections_total),
                         (waiver.after_handle, 'waived', 0))

    def test_context_respects_transaction_owner(self):
        self.assertTrue(callable(getattr(claims, 'waiver_context', None)))
        _, claim = self.git_claim()
        pins = self.pins(claim)
        wrong = dict(pins, claim_kind='design')
        for caller in (True, False):
            if caller:
                self.conn.execute('BEGIN')
            before = self.conn.total_changes
            try:
                try:
                    result = claims.waiver_context(self.conn, PROJECT, pins)
                except sqlite3.OperationalError as error:
                    if caller and 'within a transaction' in str(error):
                        self.fail('reader tried to begin inside the caller transaction')
                    raise
                self.assertEqual(result.state, 'pending')
                self.assertIs(self.conn.in_transaction, caller)
                self.assert_changed(wrong)
                self.assertIs(self.conn.in_transaction, caller)
                # Deny an optional lookup as well as a required read.
                for table in ('repositories', 'relays'):
                    with submit.read_guard(self.conn, frozenset({'bodies', table})):
                        with self.assertRaises(sqlite3.DatabaseError):
                            claims.waiver_context(self.conn, PROJECT, pins)
                    self.assertIs(self.conn.in_transaction, caller)
                self.assertEqual(self.conn.total_changes, before)
            finally:
                if self.conn.in_transaction:
                    self.conn.rollback()

        # A database with no ledger schema gives a real SQL error without a read denial.
        empty = sqlite3.connect(':memory:')
        self.addCleanup(empty.close)
        for caller in (False, True):
            if caller:
                empty.execute('BEGIN')
            try:
                with self.assertRaises(sqlite3.OperationalError):
                    claims.waiver_context(empty, PROJECT, pins)
                self.assertIs(empty.in_transaction, caller)
            finally:
                if empty.in_transaction:
                    empty.rollback()

    def assert_changed(self, pins, project=PROJECT):
        result = claims.waiver_context(self.conn, project, pins)
        self.assertTrue(isinstance(result, claims.ContextChanged))
        for field in ('claim', 'requests', 'files', 'objections', 'reviewer'):
            self.assertFalse(hasattr(result, field))

    def test_changed_claim_or_kind(self):
        self.assertTrue(callable(getattr(claims, 'waiver_context', None)))
        from uuid import uuid4

        _, claim = self.claim()
        pins = self.pins(claim)
        self.assertEqual(self.context(claim).claim.handle, claim.handle)
        self.assert_changed(dict(pins, claim_kind='design'))
        self.assert_changed(dict(pins, claim_relay_id=str(uuid4())))

    def test_changed_review_request(self):
        self.assertTrue(callable(getattr(claims, 'waiver_context', None)))
        request, claim = self.claim()
        pins = self.pins(claim)
        reviewer_request = pins['expected_request_relay_id']
        normal = self.context(claim)
        self.assertFalse(normal.missing)
        self.assertEqual(normal.review_request.handle, self.handle(reviewer_request))
        for wrong in (None, request.relay_id):
            self.assert_changed(dict(pins, expected_request_relay_id=wrong))
        lock, = self.locks(claim)
        for table, key, value in [('relays', 'id', reviewer_request),
                                  ('relays', 'id', request.relay_id),
                                  ('snapshots', 'handle', lock.snapshot_handle)]:
            with self.projection(table, key, value):
                with self.assertRaises(sqlite3.DatabaseError):
                    claims.waiver_context(self.conn, PROJECT, pins)
        _, unassigned = self.unassigned()
        self.assertIsNone(self.context(unassigned).review_request)
        self.assert_changed(dict(self.pins(unassigned), expected_request_relay_id=reviewer_request))

    def test_foreign_claim(self):
        self.assertTrue(callable(getattr(claims, 'waiver_context', None)))
        _, claim = self.claim()
        self.assertEqual(self.context(claim).claim.handle, claim.handle)
        self.assert_changed(self.pins(claim), PROJECT_Q)

    def test_foreign_linked_request(self):
        self.assertTrue(callable(getattr(claims, 'waiver_context', None)))
        request, claim = self.claim(paths=(self.plan, self.design))
        pins = self.pins(claim)
        review_id = pins['expected_request_relay_id']
        initial = self.context(claim)
        self.assertEqual([r.handle for r in initial.requests], [request.handle])
        self.assertEqual(initial.review_request.handle, self.handle(review_id))
        self.assertEqual(len(initial.files), 2)
        self.assertFalse(initial.missing)
        for relay in (request.relay_id, review_id):
            with self.projection('relays', 'id', relay, project_id=PROJECT_Q):
                self.assert_changed(pins)
        foreign, _ = self.foreign_claim(self.design)
        self.assertEqual(self.conn.execute('SELECT project_id FROM relays WHERE id=?',
                                           (foreign.relay_id,)).fetchone(), (PROJECT_Q,))
        with self.projection('verification_requests', 'snapshot_handle', initial.files[1].lock_ref,
                             snapshot_request_relay_id=foreign.relay_id):
            self.assert_changed(pins)

    def test_review_approver_is_sender(self):
        self.assertTrue(callable(getattr(claims, 'waiver_context', None)))
        claim, review = self.objected()
        result = self.identities(claim, review, IMPL.address)
        self.assertEqual(result.claim.origin, 'review')
        self.assertNotIn(result.claim.approver_address, (REVIEWER.address, PLANNER.address))
        self.assertFalse(result.missing)

    def test_operator_is_recorded(self):
        self.assertTrue(callable(getattr(claims, 'waiver_context', None)))
        from relay_engine.api_principals import OperatorPrincipal

        operator = SEATS[submit.OPERATOR_SEAT_ID]
        refs = ('file:' + str(self.plan),)
        request = self.submit(draft(kind='PLAN', to=operator.address, needs='review', refs=refs))
        ctx = replace(self.ctx(operator), operator=OperatorPrincipal('page'))
        approval = submit.submit(self.conn, ctx, draft(kind='PLAN-REVIEW', verdict='approve',
                                                       parent=request.relay_id, refs=refs))
        actual = self.context(approval)
        self.assertEqual(self.conn.execute(
            'SELECT sender_seat_id, sender_special FROM relays WHERE id=?',
            (approval.relay_id,)).fetchone(), (None, submit.OPERATOR_SEAT_ID))
        self.assertEqual(actual.claim.handle, approval.handle)
        self.assertEqual(actual.claim.approver_address, submit.OPERATOR_SEAT_ID)
        self.assertEqual(actual.claim.origin, 'review')
        self.assertFalse(actual.missing)
        # The operator has no team to route a verification. Project the second position too.
        self.assertIsNone(actual.review_request)
        claim, review = self.objected()
        with self.sender_view(claim, review, submit.OPERATOR_SEAT_ID):
            result = self.identities(claim, review, submit.OPERATOR_SEAT_ID)
            self.assertEqual(result.claim.origin, 'review')
            self.assertFalse(result.missing)

    def test_stamp_uses_approving_seat(self):
        self.assertTrue(callable(getattr(claims, 'waiver_context', None)))
        _, claim, _ = self.stamped()
        review = self.verify(claim, 'must-revise')
        result = self.identities(claim, review, IMPL.address)
        self.assertEqual(result.claim.origin, 'stamp')
        self.assertFalse(result.missing)

    def test_stamp_rejects_foreign_approval(self):
        self.assertTrue(callable(getattr(claims, 'waiver_context', None)))
        _, claim, stamp = self.stamped()
        review = self.verify(claim, 'must-revise')
        self.assertFalse(self.identities(claim, review, IMPL.address).missing)
        self.conn.execute('SAVEPOINT foreign_stamp')
        try:
            changed = self.conn.execute('UPDATE approvals SET project_id=? WHERE project_id=?'
                                        ' AND id=? AND notice_relay_id=?',
                                        (PROJECT_Q, PROJECT, stamp.approval_id, claim.relay_id))
            self.assertEqual(changed.rowcount, 1)
            self.assertEqual(self.conn.execute('PRAGMA foreign_key_check').fetchall(), [])
            context = self.identities(claim, review, None)
            self.assertEqual(context.claim.origin, 'stamp')
            self.assertCountEqual(self.missing(context), self.no_approver(review))
        finally:
            self.conn.execute('ROLLBACK TO foreign_stamp')
            self.conn.execute('RELEASE foreign_stamp')
        self.assertFalse(self.identities(claim, review, IMPL.address).missing)

    def no_approver(self, review):
        return [('claim_approver_address', None, None, None),
                ('objection_claim_approver_address', None, None, review.handle)]

    def test_missing_review_identity(self):
        self.assertTrue(callable(getattr(claims, 'waiver_context', None)))
        claim, review = self.objected()
        with self.sender_view(claim, review, submit.SYSTEM):
            context = self.identities(claim, review, None)
            self.assertEqual(context.claim.origin, 'review')
            self.assertCountEqual(self.missing(context), self.no_approver(review))
        self.assertFalse(self.identities(claim, review, IMPL.address).missing)

    def test_approver_survives_occupant_change(self):
        self.assertTrue(callable(getattr(claims, 'waiver_context', None)))
        claim, review = self.objected(subject=OTHER.address)
        initial = self.identities(claim, review, IMPL.address)
        self.assertTrue(initial.claim.subject == OTHER.address)
        ended = self.conn.execute('UPDATE seat_occupants SET ended_at=?'
                                  ' WHERE seat_id=? AND ended_at IS NULL', (self.clock, IMPL.seat_id))
        self.assertEqual(ended.rowcount, 1)
        self.conn.execute('INSERT INTO seat_occupants (id, seat_id, key_id, key_verifier, issued_at)'
                          " VALUES (?, ?, ?, 'v', ?)",
                          ('next-' + IMPL.seat_id, IMPL.seat_id, 'next-key-' + IMPL.seat_id, self.clock))
        self.conn.commit()
        self.assertFalse(self.identities(claim, review, IMPL.address).missing)

    def test_both_objection_identities_missing(self):
        self.assertTrue(callable(getattr(claims, 'waiver_context', None)))
        claim, review = self.objected()
        reviewer_fields = [('reviewer_address', None, None, None),
                           ('objection_reviewer_address', None, None, review.handle)]
        with self.sender_view(claim, review, submit.SYSTEM):
            self.assertCountEqual(self.missing(self.identities(claim, review, None)),
                                  self.no_approver(review))
        with self.bad_team():
            alone = self.identities(claim, review, IMPL.address, reviewer=None)
            self.assertCountEqual(self.missing(alone), reviewer_fields)
        with self.sender_view(claim, review, submit.SYSTEM), self.bad_team():
            both = self.identities(claim, review, None, reviewer=None)
            self.assertCountEqual(self.missing(both), reviewer_fields + self.no_approver(review))

    def test_missing_review_handle_iff_objection(self):
        self.assertTrue(callable(getattr(claims, 'waiver_context', None)))
        claim, review = self.objected()
        edge = self.edge(self.locks(claim)[0])
        with self.sender_view(claim, review, submit.SYSTEM):
            self.assertCountEqual(self.missing(self.identities(claim, review, None)),
                                  self.no_approver(review))
        with self.projection('edges', 'id', edge, target_path=None):
            self.check_missing_label(claim)
        with self.sender_view(claim, review, submit.SYSTEM), self.projection(
                'edges', 'id', edge, target_path=None):
            result = self.identities(claim, review, None)
            self.assertCountEqual(self.missing(result), self.no_approver(review) + [
                ('file_label', 1, None, None)])
            self.check_handles(result)
        with self.bad_team():
            other = self.identities(claim, review, IMPL.address, reviewer=None)
            self.assertCountEqual(self.missing(other), [
                ('reviewer_address', None, None, None),
                ('objection_reviewer_address', None, None, review.handle)])
            self.check_handles(other)

    def check_handles(self, context):
        handles = {r.review_handle for r in context.objections}
        for row in context.missing:
            if row.field in ('objection_reviewer_address', 'objection_claim_approver_address'):
                self.assertIn(row.review_handle, handles)
            else:
                self.assertIsNone(row.review_handle)

    def bad_team(self):
        from relay_engine import addresses

        self.assertNotEqual(REVIEWER.team_instance_id, IMPL.team_instance_id)
        with self.assertRaises(addresses.AddressRefused):
            addresses.validate_name('team', 'INVALID')
        return self.projection('team_instances', 'id', REVIEWER.team_instance_id, name='INVALID')

    def siblings(self):
        request, first = self.claim()
        claims.assign_reviewer(self.conn, SECOND.team_instance_id, REVIEWER.seat_id,
                               submit.OPERATOR_SEAT_ID, self.clock, surface='page')
        refs = ('file:' + str(self.plan),)
        other = self.submit(draft(kind='PLAN', needs='review', to=SECOND.address, refs=refs))
        second = self.submit(draft(kind='PLAN-REVIEW', verdict='approve', parent=other.relay_id,
                                   refs=refs), SECOND)
        self.assertNotEqual(first.handle, second.handle)
        self.assertNotEqual(request.handle, other.handle)
        self.assertNotEqual(self.request(first)[0], self.request(second)[0])
        self.assertNotEqual(IMPL.address, SECOND.address)
        return (request, first), (other, second)

    def waive(self, claim):
        return claims.waive(self.conn, claim.relay_id, 'plan', submit.OPERATOR_SEAT_ID,
                            'waive only this claim', self.clock, surface='page')

    def check_sibling(self, pair, seat, state):
        request, claim = pair
        context = self.context(claim)
        self.assertEqual(self.state(claim), state)
        self.assertEqual(context.state, state)
        self.assertEqual(context.claim.handle, claim.handle)
        self.assertEqual(context.claim.approver_address, seat.address)
        self.assertEqual(context.review_request.handle, self.handle(self.request(claim)[0]))
        self.assertEqual([r.handle for r in context.requests], [request.handle])
        row, = context.files
        self.assertEqual((row.label, row.digest),
                         (self.plan.name, hashlib.sha256(self.plan.read_bytes()).hexdigest()))
        return context

    def test_pending_sibling_keeps_own_state(self):
        self.assertTrue(callable(getattr(claims, 'waiver_context', None)))
        first, second = self.siblings()
        pins = self.pins(second[1])
        self.check_sibling(first, IMPL, 'pending')
        self.check_sibling(second, SECOND, 'pending')
        self.waive(first[1])
        self.check_sibling(first, IMPL, 'waived')
        self.check_sibling(second, SECOND, 'pending')
        self.assertEqual(self.pins(second[1]), pins)

    def test_objected_sibling_keeps_own_state(self):
        self.assertTrue(callable(getattr(claims, 'waiver_context', None)))
        first, second = self.siblings()
        pins = self.pins(second[1])
        old = self.verify(second[1], 'must-revise')
        self.check_sibling(first, IMPL, 'pending')
        before = self.check_sibling(second, SECOND, 'objected')
        self.assertEqual([r.review_handle for r in before.objections], [old.handle])
        waiver = self.waive(first[1])
        self.assertLessEqual(old.handle, waiver.after_handle)
        self.check_sibling(first, IMPL, 'waived')
        after = self.check_sibling(second, SECOND, 'objected')
        self.assertEqual(self.pins(second[1]), pins)
        self.assertFalse(after.objections)
        lock, = self.locks(second[1])
        args = (self.conn, PROJECT, lock.artifact, lock.content_sha256)
        self.assertIsNone(claims.standing_objection(*args))
        latest = self.verify(second[1], 'must-revise')
        self.assertGreater(latest.handle, waiver.after_handle)
        self.assertEqual(claims.standing_objection(*args),
                         claims.StandingObjection(latest.relay_id, second[1].relay_id, 'must-revise'))
        current = self.check_sibling(second, SECOND, 'objected')
        self.assertEqual([r.review_handle for r in current.objections], [latest.handle])

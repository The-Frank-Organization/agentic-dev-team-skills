"""Store-owned project join checks."""
from contextlib import closing
from dataclasses import dataclass
import json
import time

from relay_engine import approval_seal, approvals, lifecycle_outbox, restore_cancel, store_items, store_resolve, store_steps
from relay_engine.api_writer import DeclaredJob, JobOutcome, JoinPort, ProjectHeld, WriterUnavailable
from relay_engine.seal_types import SealUnusable


@dataclass(frozen=True)
class _StartSettlement:
    project_id: str
    chain: str
    files: frozenset[str]

    def run(self, conn):
        # The read snapshot ended before the writer acquired its transaction.
        if approvals._current_chain(conn, self.project_id) != self.chain:
            raise ProjectHeld(self.project_id, 'seal', 'ledger_chain_mismatch')
        settlement = approvals.settle_open(conn, self.project_id, self.chain)
        if settlement.outcome == 'question':
            fields = store_resolve.question_fields(conn, self.project_id, self.chain)
            return JobOutcome(False, fields)
        if settlement.outcome == 'nothing-open':
            return JobOutcome(False, 'nothing-open')

        # settle_open accepts exactly one earlier transaction in reservation order.
        first = settlement.entries[0]
        approvals.note_settlement(conn, self.project_id, self.chain)
        lifecycle_outbox.append_settlement_row(
            conn, project_id=self.project_id, chain_id=self.chain, occasion='start',
            outcome='finished' if settlement.outcome == 'rolled-forward' else 'undone',
            runtime_instance_id=first.runtime_instance_id, transaction_ordinal=first.transaction,
            events=tuple(lifecycle_outbox.SettledEvent(entry.number, entry.kind, entry.subject)
                         for entry in settlement.entries),
            committed_at_ms=time.time_ns() // 1_000_000)
        return JobOutcome(True, settlement.outcome)


def _check_start(conn, project_id):
    conn.execute('BEGIN').close()
    try:
        chain = approval_seal.current_chain(project_id)
        if chain is None:
            raise ProjectHeld(project_id, 'seal', 'pointer_unset')
        if approvals._current_chain(conn, project_id) != chain:
            raise ProjectHeld(project_id, 'seal', 'ledger_chain_mismatch')
        approvals.check_current(conn, project_id)
        with closing(conn.execute('PRAGMA database_list')) as rows:
            path = next(row[2] for row in rows if row[1] == 'main')
        return _StartSettlement(project_id, chain, frozenset({path}))
    finally:
        conn.rollback()


def row_11(port: JoinPort, project_id: str) -> None:
    try:
        job = port.read(lambda conn: _check_start(conn, project_id))
        result = port.submit(job)
    except SealUnusable as error:
        raise ProjectHeld(project_id, 'seal', error.cause) from error
    except approvals.CommitRefused as error:
        raise WriterUnavailable('project_not_served') from error
    except approvals.OutcomeUnknown as error:
        raise WriterUnavailable('commit_unknown') from error
    except approvals.RecordsFault as error:
        if error.cause in ('authority.store-reverted', 'authority.counter-behind',
                           'authority.chain-missing'):
            raise ProjectHeld(project_id, 'seal', 'ledger_chain_mismatch') from error
        raise WriterUnavailable('project_not_served') from error
    if result.indeterminate or result.fault:
        raise WriterUnavailable(result.fault or 'project_not_served')
    if not result.commit and isinstance(result.value, dict):
        def raise_question(cat):
            if store_items.open_question(cat, project_id, job.chain) is not None:
                return False
            store_items.write_raise(cat, kind='project_held_5d', project_id=project_id,
                                    subject=job.chain, fields=result.value, at_ms=time.time_ns() // 1_000_000)
            return True

        _catalogue_turn(port, raise_question)
        raise ProjectHeld(project_id, 'other', 'reservation_unresolved')
    if not result.commit and result.value != 'nothing-open':
        raise WriterUnavailable(result.fault or 'project_not_served')


def _catalogue_turn(port, write):
    def run(connections):
        changed = write(connections['catalogue'])
        return JobOutcome(changed, changed)

    try:
        result = port.submit_catalogue(DeclaredJob(store_steps.Declared('written', {}), run))
    except Exception as error:
        raise WriterUnavailable('project_not_served') from error
    if result.indeterminate or result.fault or result.commit is not result.value:
        raise WriterUnavailable('project_not_served')


def _recover_answers(port, project_id):
    def answers(conn):
        with closing(conn.execute('SELECT raise_id,chain_id,answer,voided,unread,answered_at_ms '
                                  'FROM resolve_answers ORDER BY raise_id')) as rows:
            return rows.fetchall()

    records = port.read(answers)
    if not records:
        return

    def end_pending(cat):
        changed = False
        for key, chain, answer, voided, unread, at_ms in records:
            if store_items.open_question(cat, project_id, chain) == key:
                store_items.write_end(cat, raise_id=key, at_ms=at_ms,
                                      fields=dict(answer=answer, voided=voided, unread=json.loads(unread)))
                changed = True
        return changed

    _catalogue_turn(port, end_pending)


def project_join(port: JoinPort, project_id: str) -> None:
    _recover_answers(port, project_id)
    if port.read(lambda conn: restore_cancel.held(conn, project_id)) is not None:
        raise ProjectHeld(project_id, 'other', 'restore_held')

    def catalogue_holds(cat):
        return (
            store_items.lowest_unended_raise(cat, kind='report_awaiting_confirmation', project_id=project_id),
            store_items.lowest_unended_raise(cat, kind='project_held_new_folder', project_id=project_id),
        )

    report, new_folder = port.read_catalogue(catalogue_holds)
    if report is not None:
        raise ProjectHeld(project_id, 'other', f'report_unconfirmed:{report}')
    if new_folder is not None:
        raise ProjectHeld(project_id, 'other', 'new_folder')
    row_11(port, project_id)

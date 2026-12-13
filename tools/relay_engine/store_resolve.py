"""Read a reservation question or commit a checked No on its held ledger."""
from contextlib import closing
from dataclasses import dataclass
import json
from typing import Literal

from relay_engine import approval_seal, approvals
from relay_engine.api_writer import Hold, JobOutcome, WriterUnavailable
from relay_engine.seal_types import SealUnusable, UnreadableEntry


_HOLD = Hold('other', 'reservation_unresolved')


@dataclass(frozen=True)
class ResolveOutcome:
    kind: Literal['completed', 'refused_mismatch', 'nothing_open', 'not_this_question', 'commit_unknown']
    voided: int = 0
    unread: tuple[int, ...] = ()


@dataclass(frozen=True)
class Question:
    raise_id: int
    chain_id: str
    minted_at_ms: int
    entries: tuple[dict, ...]


@dataclass(frozen=True)
class MismatchResult:
    """The current seal and the held ledger do not agree."""


def question_fields(conn, project, chain):
    highest = approvals.highest_number(conn, project, chain)
    entries = approval_seal.reservations_above(project, chain, highest)
    with closing(conn.execute('SELECT minted_at FROM approval_chains WHERE project_id=? AND chain_id=?',
                              (project, chain))) as rows:
        minted, = rows.fetchone()
    return dict(minted_at=minted, entries=[
        dict(number=e.number, cause=e.cause) if isinstance(e, UnreadableEntry) else
        dict(number=e.number, kind=e.kind, subject=e.subject,
             runtime_instance_id=e.runtime_instance_id, transaction=e.transaction)
        for e in entries])


@dataclass(frozen=True)
class _Turn:
    project: str
    files: frozenset[str]
    requested: int | None = None
    at_ms: int | None = None

    @property
    def mismatch(self):
        return MismatchResult() if self.at_ms is None else ResolveOutcome('refused_mismatch')

    def run(self, conn, *, raise_id):
        project = self.project
        try:
            chain = approval_seal.current_chain(project)
            if chain is None or approvals._current_chain(conn, project) != chain:
                return JobOutcome(False, self.mismatch)
            approvals.check_current(conn, project)
        except approvals.RecordsFault as error:
            if error.cause not in ('authority.store-reverted', 'authority.counter-behind', 'authority.chain-missing'):
                raise
            return JobOutcome(False, self.mismatch)
        except SealUnusable as error:
            if error.cause not in ('pointer_unset', 'ledger_chain_mismatch'):
                raise
            return JobOutcome(False, self.mismatch)

        if self.at_ms is None:
            fields = question_fields(conn, project, chain)
            if not fields['entries']:
                return JobOutcome(False, None)
            if raise_id is None:
                raise WriterUnavailable('question_item_missing')
            return JobOutcome(False, Question(raise_id, chain, fields['minted_at'], tuple(fields['entries'])))

        if raise_id is None or type(self.requested) is not int or raise_id != self.requested:
            return JobOutcome(False, ResolveOutcome('not_this_question'))
        settlement = approvals.settle_open(conn, project, chain, answer_no=True)
        if settlement.outcome == 'nothing-open':
            return JobOutcome(False, ResolveOutcome('nothing_open'))
        approvals.note_settlement(conn, project, chain)
        readable = {entry.number for entry in settlement.entries}
        unread = tuple(n for n in settlement.numbers if n not in readable)
        count = len(settlement.numbers)
        conn.execute("INSERT INTO resolve_answers (raise_id,chain_id,answer,voided,unread,answered_at_ms) "
                     "VALUES (?,?,'no',?,?,?)", (raise_id, chain, count, json.dumps(unread), self.at_ms)).close()
        return JobOutcome(True, ResolveOutcome('completed', count, unread))


def _submit(writer, project, **kwargs):
    path = writer.hold_release_file(project, hold=_HOLD)
    job = _Turn(project, frozenset({path}), **kwargs)
    result = writer.submit_hold_release(project, job, hold=_HOLD)
    if result.indeterminate:
        if job.at_ms is not None and result.fault in ('commit_unknown', 'stop_commit_unknown'):
            return ResolveOutcome('commit_unknown')
        raise WriterUnavailable(result.fault or 'commit_unknown')
    if result.fault:
        raise WriterUnavailable(result.fault)
    return result.value


def question(writer, project_id: str) -> Question | MismatchResult | None:
    return _submit(writer, project_id)


def answer_no(writer, project_id: str, raise_id: int, *, at_ms: int) -> ResolveOutcome:
    if type(at_ms) is not int:
        raise TypeError('at_ms must be an integer')
    return _submit(writer, project_id, requested=raise_id, at_ms=at_ms)

"""The live new-folder rechain pass, after operator admission and quiescence."""
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile

from . import approval_seal as seal, approvals, seal_renderer, store_backup, store_bind, store_items, store_layout, store_steps

_COUNTER = 'counter_unusable'
_HIGH_WATER = 'high_water_unusable'
_PLATFORM_B = (_COUNTER, _HIGH_WATER)
_CASE_LINES = {
    'absent': "The approval folder for {p} was new or empty, so v3 cannot tell what it held; {p}'s go-aheads and approvals are withdrawn.",
    _COUNTER: "The approval folder for {p} had lost or damaged its counters, so v3 cannot tell what it held; {p}'s go-aheads and approvals are withdrawn.",
    _HIGH_WATER: "The approval folder for {p} had lost or damaged its record of what was written, so v3 lists below the changes it could not confirm; {p}'s go-aheads and approvals are withdrawn.",
    'unset-empty': "The approval folder for {p} named no current history, so v3 cannot tell what it held; {p}'s go-aheads and approvals are withdrawn.",
    'unset-known': "The approval folder for {p} named no current history; v3 checked the newest history it holds and continued it; {p}'s go-aheads and approvals are withdrawn.",
}


class PassRefused(Exception):
    def __init__(self, cause):
        self.cause = cause
        super().__init__(cause)


class PassParked(PassRefused):
    """The void committed. Repair the seal before resuming this job."""


@dataclass(frozen=True)
class PassReport:
    project_id: str
    project_name: str
    job_id: str
    chain_id: str
    prior_chain: str
    start_case: str
    open_numbers: tuple[tuple[int, str | None, str | None], ...]
    path: Path

    def lines(self) -> tuple[str, ...]:
        notices = tuple(
            (f'Open transaction: {kind} of {subject} is not in effect on chain {self.prior_chain}.'
             if kind is not None else
             f'unreadable: approvals on chain {self.prior_chain} may have been lost without being listed')
            for _, kind, subject in self.open_numbers
        )
        return (_CASE_LINES[self.start_case].format(p=self.project_name),
                store_backup.HELD_LINE.format(name=self.project_name), *notices)


@dataclass(frozen=True)
class _Folder:
    case: str
    pointer: str | None
    prior: str


def _store_reverted():
    return approvals.RecordsFault('authority.store-reverted')


def _folder(project):
    state = seal.folder_state(project)
    if state == 'unreadable':
        raise seal.SealUnusable('folder_unusable', None)
    return (state, None if state == 'absent' else seal.current_chain(project))


def _newest_chain(conn, project, allowed):
    with closing(conn.execute(
            'SELECT chain_id FROM approval_chains WHERE project_id=? ORDER BY rowid DESC',
            (project,))) as rows:
        for chain, in rows:
            if chain in allowed:
                return chain
    raise _store_reverted()


def _inspect(bound, project, witness, recorded=None):
    """Before and inside step two, distinguish a missing witness from a bad one."""
    state, pointer = _folder(project)
    if recorded is not None and pointer is not None and pointer != recorded.pointer:
        raise _store_reverted()
    if state == 'absent':
        prior = (recorded.prior if recorded else
                 _newest_chain(bound.conn, project, witness.chains))
        return _Folder('absent', None, prior)
    if pointer is None:
        listed = set(seal.chains(project)).intersection(witness.chains)
        prior = (recorded.prior if recorded else
                 _newest_chain(bound.conn, project, listed or witness.chains))
        if prior not in listed:
            if listed:
                raise _store_reverted()
            return _Folder('unset-empty', None, prior)
        try:
            if not seal.ledger_matches(project, prior, bound.fd):
                raise _store_reverted()
            if witness.chains[prior] < seal.rendered_through(project, prior):
                raise _store_reverted()
        except seal.SealUnusable as fault:
            if fault.cause not in _PLATFORM_B:
                raise
            return _Folder(fault.cause, None, prior)
        return _Folder('unset-known', None, prior)
    if pointer not in witness.chains:
        raise _store_reverted()
    try:
        approvals.check_current(bound.conn, project)
    except seal.SealUnusable as fault:
        if fault.cause not in _PLATFORM_B:
            raise
        return _Folder(fault.cause, pointer, pointer)
    # A recording C1 can be encountered if (b) was repaired after the witness.
    return _Folder('recording', pointer, pointer)


def _read_witness(value):
    dev, ino, uuid, chains = value
    return store_bind.Witness(dev, ino, None if uuid is None else bytes.fromhex(uuid), chains)


def _capture_witness(witness):
    return [witness.dev, witness.ino, None if witness.uuid is None else witness.uuid.hex(),
            dict(witness.chains)]


def _admitted(journal, project, store, job):
    with closing(journal._conn.execute(
            "SELECT data FROM checkpoints WHERE phase='new-folder-authorized'")) as rows:
        records = [json.loads(row) for row, in rows]
    if records != [{'project_id': project, 'store_id': store, 'job_id': job}]:
        raise PassRefused('new-folder-pass-not-authorized')


def _mint_detail(journal, project, chain):
    return store_bind._journal_step(journal, 'pass-mint-detail', [project, chain])


def _details(journal, project):
    with closing(journal._conn.execute(
            "SELECT target, after_state FROM intents WHERE step='pass-mint-detail'")) as rows:
        for target, state in rows:
            target_project, chain = json.loads(target)
            if target_project == project:
                yield chain, json.loads(state)


def _rollback(conn):
    if conn.in_transaction:
        conn.rollback()


def _open_numbers(project, shape, witness):
    if shape.case not in (_HIGH_WATER, 'unset-known'):
        return []
    entries = seal.reservations_above(project, shape.prior, after=witness.chains[shape.prior])
    return [[entry.number, entry.kind, entry.subject] if isinstance(entry, seal.ReservationEntry)
            else [entry.number, None, None] for entry in entries]


@contextmanager
def _pass_renderer(root):
    service = seal._installed()
    renderer = seal_renderer.SealRenderer(
        service, store_root=root,
        open_reader=lambda store, project: sqlite3.connect(
            store_layout.ledger_path(store, project).as_uri() + '?mode=ro',
            uri=True, isolation_level=None),
        events_after=approvals.events_after, clock_ms=service.clock_ms,
        tick=lambda _seconds: False, wait=lambda event, seconds: event.wait(seconds),
        bound_s=5,
    )
    service.attach_renderer(renderer)
    try:
        yield renderer
    finally:
        renderer.stop()


def _record_settlement(journal, project, chain, obligation, pending=None):
    ident = (pending.id if pending is not None else
             journal.intent('pass-settled', [project, chain], None, obligation))
    journal.receipt(ident, obligation)


def _settle(journal, bound, project, chain, prior, detail, renderer):
    obligation = _obligation(detail, prior)
    target = [project, chain]
    pending, receipt = store_backup._journal_record_view(journal._conn, 'pass-settled', lambda _: True)
    if pending is not None:
        _require(pending.target == target, target, pending.target)
        _require(pending.after == obligation, obligation, pending.after)
        if receipt is not None:
            _require(receipt == obligation, obligation, receipt)
            return
    if obligation is None:
        return
    through = obligation['through']
    # The pointer can already name the successor. Check this ledger and
    # the predecessor directly, without changing the current chain.
    try:
        if not seal.ledger_matches(project, prior, bound.fd):
            raise _store_reverted()
        if store_bind._chain_numbers(bound.conn, project).get(prior) != through:
            raise _store_reverted()
        if seal.counter_head(project, prior) < through:
            raise approvals.RecordsFault('authority.counter-behind')
        if seal.rendered_through(project, prior) > through:
            raise _store_reverted()
        store_bind._check_bound(bound, project)
        renderer.ledger_opened(project)
        seal.drain(project, prior, through=through)
    except seal.SealUnusable as fault:
        raise PassParked(fault.cause) from fault
    store_bind._check_bound(bound, project)
    _record_settlement(journal, project, chain, obligation, pending)


def _stage(journal, bound, project, job, witness, before, renderer, writer_hold):
    conn = bound.conn
    mint = store_bind.mint_intent(journal, project, job, predecessor=(before.prior, 0), bound=bound)
    try:
        conn.execute('BEGIN IMMEDIATE').close()
        shape = _inspect(bound, project, witness, before)
        recording = shape.case == 'recording'
        obligation = None
        if recording:
            renderer.ledger_opened(project)
            voided = approvals.void_own_open(conn, project, occasion='running')
            highest = store_bind._chain_numbers(conn, project)[shape.prior]
            if any(entry.number > highest for entry in seal.reservations_above(
                    project, shape.prior, after=highest)):
                raise approvals.RecordsFault('authority.reservation-unresolved')
            if voided:
                obligation = {'chain': shape.prior, 'through': highest}
        numbers = _open_numbers(project, shape, witness)
        chain = store_bind.stage_mint(conn, mint)
        detail = {'chains': store_bind._chain_numbers(conn, project),
                  'case': before.case if recording else shape.case,
                  'recording': recording, 'settle': obligation,
                  'pointer': shape.pointer, 'open_numbers': numbers}
        # Persist the candidate and its obligation before the ledger commit.
        # On restart only the matching committed postimage can authorize it.
        journal.intent('pass-mint-detail', [project, chain], None, detail)
        fault = approvals.commit(conn)
    except BaseException:
        _rollback(conn)
        raise
    if fault is not None:
        raise PassParked(fault.cause) from fault
    store_bind._check_bound(bound, project)
    if obligation is not None:
        _record_settlement(journal, project, chain, obligation)
    writer_hold.check()
    store_bind.publish_mint(journal, bound, mint, chain)
    return chain, detail


def _pointer(journal, bound, project, before, chain):
    old = store_bind._journal_step(journal, 'pass-pointer', project)
    if old is not None and old[2] != {'chain': chain}:
        raise store_steps.StepStateUnknown(old[1], old[2], chain)
    # The mint detail fixes the branch. Read the pointer, not the admission
    # classification, even if a previous set_current left only its counter link.
    missing = False
    try:
        current = seal.current_chain(project)
    except seal.SealUnusable as fault:
        if fault.cause == 'pointer_damaged' and old is not None and old[3] is not None:
            current = seal.POINTER_UNREADABLE
        elif fault.cause == 'folder_unusable':
            try:
                os.lstat(seal._installed().folder._project(project))
            except FileNotFoundError:
                missing = True
                current = None
            else:
                raise
        else:
            raise
    expected = before.pointer if old is None else old[1]['chain']
    if old is None:
        if current != expected and not missing:
            raise store_steps.StepStateUnknown(expected, chain, current)
        if missing:
            expected = None
        store_bind._check_bound(bound, project)
        ident = journal.intent('pass-pointer', project, {'chain': expected}, {'chain': chain})
    else:
        ident = old[0]
    if current != chain:
        if old is not None and old[3] is not None:
            if current not in (None, seal.POINTER_UNREADABLE):
                raise store_steps.StepStateUnknown(expected, chain, current)
            # set_current's abandoned-counter check guards the retake.
            expected = current
        elif expected is not None and (missing or store_bind._journal_step(
                journal, 'pass-pointer-absent', project) is not None):
            if current is not None:
                raise store_steps.StepStateUnknown(None, chain, current)
            store_bind._check_bound(bound, project)
            if store_bind._journal_step(journal, 'pass-pointer-absent', project) is None:
                journal.intent('pass-pointer-absent', project, {'chain': expected}, {'chain': None})
            expected = None
        elif current != expected:
            raise store_steps.StepStateUnknown(expected, chain, current)
        store_bind._check_bound(bound, project)
        seal.set_current(project, chain, ledger_fd=bound.fd, expected=expected, bind='rebind')
        bound.after_write()
    store_bind._check_bound(bound, project)
    journal.receipt(ident, {'chain': chain})


def _make_report(journal, report, guard, root):
    last = store_bind._journal_step(journal, 'pass-last', report.project_id)
    if last is not None and last[3] is not None:
        return
    raw = _report_bytes(report)
    existing = report.path.read_bytes() if report.path.exists() else None
    if existing != raw:
        guard.check(root)
        with tempfile.NamedTemporaryFile(dir=report.path.parent, prefix='.pass-report-',
                                         delete=False) as out:
            tmp = Path(out.name)
            try:
                out.write(raw)
                out.flush()
                os.fsync(out.fileno())
                guard.check(root)
                os.replace(tmp, report.path)
                store_steps._sync_dir(report.path.parent)
            finally:
                tmp.unlink(missing_ok=True)
    if last is None:
        guard.check(root)
        ident = journal.intent('pass-last', report.project_id, None, {'chain': report.chain_id})
    else:
        ident = last[0]
    guard.check(root)
    journal.receipt(ident, {'chain': report.chain_id})


def _blocking_restore(root):
    for job in store_backup.open_restores(root):
        folder = root / 'recovery' / job
        checkpoints, _ = store_backup._probe_restore(root, folder)
        if 'restore-swap' in checkpoints:
            return True
        with closing(store_backup._offline_read(folder / 'job.sqlite3')) as conn:
            suspension, _ = store_backup._journal_record_view(
                conn, 'restore-suspend', lambda target: target == job)
            if suspension is not None:
                return True
    return False


_HOLD = 'project_held_new_folder'


def _require_catalogue(conn, store):
    if store_layout._row(conn, 'SELECT store_id FROM catalogue_identity WHERE id=1') != (store,):
        raise PassRefused('store-changed')


def _raise_once(guard, root, store, project, job, kind, fields, now_ms):
    """Caller holds jobs_lock. Read and append in the same transaction."""
    guard.check(root)
    with closing(store_layout.open_catalogue(root)) as conn, conn:
        conn.execute('BEGIN IMMEDIATE').close()
        _require_catalogue(conn, store)
        if kind == _HOLD:
            store_items.lowest_unended_raise(conn, kind=kind, project_id=project)
            prior = store_items.find_raise(conn, kind=kind, project_id=project, subject=job)
            if prior is not None and prior.end_id is not None:
                raise PassRefused('new-folder-pass-superseded')
        store_items.ensure_raise(conn, kind=kind, project_id=project, subject=job,
                                 fields=fields, at_ms=now_ms)
        guard.check(root)


def _report_bytes(report):
    return ('\n'.join(report.lines()) + '\n').encode()


def _raise_report(guard, root, report, now_ms):
    with store_backup.jobs_lock(root):
        state = pass_state(root, report.project_id, report.job_id)
        if not pass_eligible(root, state) or state.chain != report.chain_id:
            raise PassRefused('new-folder-pass-not-eligible')
        fields = {'report_path': str(report.path),
                  'report_sha256': hashlib.sha256(_report_bytes(report)).hexdigest()}
        _raise_once(guard, root, state.store_id, report.project_id, report.job_id,
                    'report_awaiting_confirmation', fields, now_ms)


def _resume_refusal(journal, project):
    ident, _, outcome, receipt = store_bind._journal_step(journal, 'pass-refused', project)
    if receipt is None:
        journal.receipt(ident, outcome)
    if outcome['cause'] == 'authority.store-reverted':
        raise _store_reverted()
    raise PassRefused(outcome['cause'])


def _start_pass(journal, guard, root, project, job, now_ms):
    with store_backup.jobs_lock(root):
        guard.check(root)
        state = pass_state(root, project, job)
        if state.state == 'ended':
            raise PassRefused('new-folder-pass-ended')
        if state.state == 'refused':
            _resume_refusal(journal, project)
        if _blocking_restore(root):
            raise PassRefused('new-folder-pass-suspended')
        if state.state == 'completed':
            if not pass_eligible(root, state):
                raise PassRefused('new-folder-pass-completed')
            return store_bind._journal_step(journal, 'new-folder-pass', project)[2], state.chain

        store = store_layout.read_store_id(root)
        _admitted(journal, project, store, job)
        if state.state == 'pending' and state.store_id != store:
            raise PassRefused('store-changed')
        if any(other != job for other in _pending_jobs(root, project)):
            raise PassRefused('new-folder-pass-pending')
        _raise_once(guard, root, store, project, job, _HOLD, {}, now_ms)
        if state.state == 'pending':
            return store_bind._journal_step(journal, 'new-folder-pass', project)[2], None

        with closing(store_backup._offline_read(store_layout.catalogue_path(root))) as catalogue:
            _require_catalogue(catalogue, store)
            route = store_layout.route(catalogue, project_id=project)
        start = {
            'store_id': store,
            'witness': _capture_witness(store_bind.witness(guard, route.ledger_path)),
            'switch': 'not known',
            'project_name': route.name,
        }
        guard.check(root)
        journal.intent('new-folder-pass', project, None, start)
        return start, None


def _pass_project(conn):
    intent, _ = store_backup._journal_record_view(conn, 'new-folder-pass', lambda target: True)
    if intent is not None:
        return seal.require_canonical_id(intent.target)
    return None


def _terminal_pass(conn, project):
    _, completed = store_backup._journal_record_view(conn, 'pass-last', lambda target: target == project)
    # A T13.c refusal is terminal even if its receipt has not yet been written.
    refusal, _ = store_backup._journal_record_view(conn, 'pass-refused', lambda target: target == project)
    return completed is not None or refusal is not None


def open_passes(root) -> tuple[str, ...]:
    """Census of resumable pass ids without opening any journal for write."""
    return _pending_jobs(root, None)


def _pending_jobs(root, selected):
    root = Path(root)
    recovery = root / 'recovery'
    if not os.path.lexists(recovery):
        return ()
    store_backup._restore_parents(recovery / 'unused', root)
    opened = []
    for folder in sorted(recovery.iterdir()):
        if folder.is_symlink() or not folder.is_dir():
            continue
        try:
            job = store_layout._canonical_job(folder.name)
        except ValueError:
            continue
        db = folder / 'job.sqlite3'
        if not os.path.lexists(db):
            continue
        store_backup._ordinary_file(db, root)
        with closing(store_backup._offline_read(db)) as conn:
            project = _pass_project(conn)
        if project is not None and selected in (None, project):
            if pass_state(root, project, job).state == 'pending':
                opened.append(job)
    return tuple(opened)


@dataclass(frozen=True)
class PassState:
    state: str
    store_id: str | None = None
    chain: str | None = None
    cause: str | None = None


def _require(condition, expected, observed):
    if not condition:
        raise store_steps.StepStateUnknown('pass journal', expected, observed)


def _canonical(value, *, job=False):
    try:
        return store_layout._canonical_job(value) if job else seal.require_canonical_id(value)
    except (TypeError, ValueError) as error:
        raise store_steps.StepStateUnknown('pass journal', 'canonical id', value) from error


def _check_ending(root, job, restore):
    _canonical(restore, job=True)
    folder = root / 'recovery' / restore
    checkpoints, _ = store_backup._probe_restore(root, folder)
    start = checkpoints.get('restore-start')
    _require(isinstance(start, dict) and start.get('job_id') == restore and
             checkpoints.get('restore-swapped') is True, 'named swapped restore', restore)
    with closing(store_backup._offline_read(folder / 'job.sqlite3')) as conn:
        intent, _ = store_backup._journal_record_view(conn, 'restore-suspend', lambda _: True)
    _require(intent is not None and intent.target == restore and isinstance(intent.after, dict),
             'restore suspension', restore)
    members = intent.after.get('pass_job_ids')
    _require(isinstance(members, list) and members.count(job) == 1, job, members)
    _require(len({_canonical(member, job=True) for member in members}) == len(members),
             'unique suspended jobs', members)


def _obligation(detail, prior):
    _require('settle' in detail and type(detail.get('recording')) is bool,
             'recording and settlement', detail)
    obligation = detail['settle']
    if obligation is not None:
        _require(detail['recording'] and isinstance(obligation, dict) and
                 set(obligation) == {'chain', 'through'} and obligation['chain'] == prior and
                 type(obligation['through']) is int and obligation['through'] > 0,
                 'recorded void on predecessor', obligation)
    return obligation


def _pass_records(conn, project, job):
    # Different candidate mints can survive a rollback. Only one intent for
    # each candidate is valid. All other pass steps are singletons.
    rows = store_backup._rows(conn, 'SELECT i.step,i.target,i.after_state,r.observed '
                             'FROM intents i LEFT JOIN receipts r ON i.id=r.intent_id ORDER BY i.id')
    _require(not store_layout._row(conn, 'SELECT 1 FROM receipts r LEFT JOIN intents i '
                                  'ON i.id=r.intent_id WHERE i.id IS NULL LIMIT 1'),
             'intent for each receipt', job)
    if not any(step == 'new-folder-pass' or step.startswith('pass-') for step, *_ in rows):
        return {}
    records = {}
    for step, raw_target, raw_after, raw_receipt in rows:
        target, after = json.loads(raw_target), json.loads(raw_after)
        if step in ('pass-mint-detail', 'pass-settled'):
            _require(isinstance(target, list) and len(target) == 2 and target[0] == project,
                     'project and chain', target)
            chain = _canonical(target[1])
            key = (step, chain) if step == 'pass-mint-detail' else step
        else:
            _require(target == project, project, target)
            key = step
        _require(key not in records and isinstance(after, dict), 'unique pass step', key)
        if step == 'pass-pointer':
            _require(set(after) == {'chain'}, 'pointer target', after)
            _canonical(after['chain'])
        if step in ('live-cut', 'live-mint'):
            _require(after.get('job_id') == job, job, after)
        if raw_receipt is not None:
            receipt = json.loads(raw_receipt)
            _require(isinstance(receipt, dict), 'receipt object', receipt)
            if step == 'live-mint':
                _require(set(receipt) == {'chain'}, 'mint receipt', receipt)
                _canonical(receipt['chain'])
            elif step == 'live-cut':
                _require(set(receipt) == {'cut_handle'} and type(receipt['cut_handle']) is int,
                         'cut receipt', receipt)
            elif step == 'pass-settled':
                _require(type(receipt.get('through')) is int and receipt == after, after, receipt)
            elif step == 'pass-last':
                _require(set(receipt) == {'ended_by'} or
                         (set(receipt) == {'chain'} and receipt == after), 'terminal receipt', receipt)
            else:
                _require(step in ('pass-refused', 'pass-pointer') and receipt == after,
                         after, receipt)
        else:
            receipt = None
        records[key] = (target, after, receipt)
    return records


def _read_state(root, project, job, conn):
    records = _pass_records(conn, project, job)
    if not records:
        return PassState('absent')
    _require('new-folder-pass' in records, 'pass start', job)
    store = _canonical(records['new-folder-pass'][1].get('store_id'))
    admitted = store_backup._rows(conn, "SELECT data FROM checkpoints WHERE phase='new-folder-authorized'")
    if admitted:
        expected = {'project_id': project, 'store_id': store, 'job_id': job}
        _require([json.loads(raw) for raw, in admitted] == [expected], 'matching authorization', job)
    prior = records.get('pass-precheck', (None, {}, None))[1].get('prior')
    settled = records.get('pass-settled')
    mint = records.get('live-mint')
    minted = mint[2]['chain'] if mint and mint[2] is not None else None
    pointer = records.get('pass-pointer')
    if pointer is not None:
        _require(pointer[1]['chain'] == minted, 'pointer to published mint', pointer[1])
    if settled:
        target, after, _ = settled
        _require(type(after.get('through')) is int, 'settlement number', after)
        detail = records.get(('pass-mint-detail', target[1]))
        _require(detail is not None and after == _obligation(detail[1], prior)
                 and minted in (None, target[1]), 'settlement for this mint', settled)
    last = records.get('pass-last')
    receipt = last[2] if last else None
    refused = records.get('pass-refused')
    if refused:
        cause = refused[1].get('cause')
        _require(receipt is None and isinstance(cause, str) and cause, 'terminal refusal', refused)
        return PassState('refused', store, cause=cause)
    if receipt is None:
        return PassState('pending', store)
    if 'ended_by' in receipt:
        _require(last[1] == receipt or last[1] == {'chain': minted} and minted is not None,
                 'frozen pass or restore outcome', last[1])
        _check_ending(root, job, receipt['ended_by'])
        return PassState('ended', store)
    chain = _canonical(receipt['chain'])
    _require(minted == chain, 'published mint', receipt)
    detail = records.get(('pass-mint-detail', chain))
    _require(detail is not None, 'mint detail', chain)
    if _obligation(detail[1], prior) is not None:
        _require(settled is not None and settled[2] is not None, 'settlement receipt', chain)
    return PassState('completed', store, chain)


def pass_state(root, project_id, job_id) -> PassState:
    """Classify the journal alone. A later store replacement cannot change history."""
    root = store_layout.resolve_root(root)
    project = seal.require_canonical_id(project_id)
    job = store_layout._canonical_job(job_id)
    path = root / 'recovery' / job / 'job.sqlite3'
    store_backup._restore_parents(path, root, missing=True)
    if not os.path.lexists(path):
        return PassState('absent')
    store_backup._ordinary_file(path, root)
    with closing(store_backup._offline_read(path)) as conn:
        conn.execute('BEGIN').close()
        return _read_state(root, project, job, conn)


def pass_eligible(root, state: PassState) -> bool:
    return state.state == 'completed' and state.store_id == store_layout.read_store_id(root)


def abandon_pass(guard, root, project_id, job_id) -> None:
    """Record abandonment of a stopped pass. Leave the project hold in place."""
    guard.check(root)
    root = store_layout.resolve_root(root)
    project = seal.require_canonical_id(project_id)
    job = store_layout._canonical_job(job_id)
    with store_backup.jobs_lock(root):
        guard.check(root)
        state = pass_state(root, project, job)
        replay = state.state == 'refused' and state.cause == 'abandoned'
        if state.state != 'pending' and not replay:
            raise PassRefused('new-folder-pass-not-pending')
        if _blocking_restore(root):
            raise PassRefused('new-folder-pass-suspended')

        # A bare pass-last intent has no receipt. Leave it untouched.
        with closing(store_steps.open_journal(root / 'recovery' / job)) as journal:
            if replay:
                ident, _, outcome, receipt = store_bind._journal_step(journal, 'pass-refused', project)
                if receipt is not None:
                    return
            else:
                outcome = {'cause': 'abandoned'}
                guard.check(root)
                ident = journal.intent('pass-refused', project, None, outcome)
            guard.check(root)
            journal.receipt(ident, outcome)


def end_suspended(root, pass_job_ids, *, by_job_id) -> None:
    """Write the terminal receipt only for named members of a frozen census."""
    root = Path(root)
    ending_job = store_layout._canonical_job(by_job_id)
    outcome = {'ended_by': ending_job}
    for value in pass_job_ids:
        job = store_layout._canonical_job(value)
        folder = root / 'recovery' / job
        store_backup._ordinary_file(folder / 'job.sqlite3', root)
        with closing(store_steps.open_journal(folder)) as journal:
            project = _pass_project(journal._conn)
            if project is None:
                raise PassRefused('missing-suspended-pass')
            if _terminal_pass(journal._conn, project):
                continue
            last = store_bind._journal_step(journal, 'pass-last', project)
            ident = (last[0] if last is not None else
                     journal.intent('pass-last', project, None, outcome))
            journal.receipt(ident, outcome)


def _report(root, project, job, start, before, chain, detail):
    return PassReport(project, start['project_name'], job, chain, before.prior, detail['case'],
                      tuple(tuple(row) for row in detail['open_numbers']),
                      root / 'recovery' / job / 'new-folder-report.txt')


def _run(journal, guard, root, project, job, now_ms, start, renderer, writer_hold):
    witness = _read_witness(start['witness'])
    observation = store_bind._journal_step(journal, 'pass-precheck', project)
    before = _Folder(**observation[2]) if observation is not None else None
    recorded_mint = store_bind._journal_step(journal, 'live-mint', project)
    done = None
    if recorded_mint is not None:
        if before is None:
            raise PassRefused('missing-pass-precheck')
        receipt = recorded_mint[3]
        if receipt is not None:
            chain = receipt['chain']
            recorded = _mint_detail(journal, project, chain)
            if recorded is None:
                raise PassRefused('missing-mint-detail')
            done = chain, recorded[2]
        else:
            for chain, detail in _details(journal, project):
                after = replace(witness, chains=detail['chains'])
                try:
                    with store_bind.bound_ledger(guard, root, project, after):
                        if done is not None:
                            raise PassRefused('ambiguous-mint')
                        done = chain, detail
                except store_bind.BindRefused as fault:
                    if fault.step != 4:
                        raise

    if done is None:
        # A candidate whose transaction rolled back leaves the original
        # witness intact. Rebind that witness before any new ledger write.
        with store_bind.bound_ledger(guard, root, project, witness) as bound:
            if store_bind._journal_step(journal, 'live-cut', project) is None or before is None:
                bound.conn.execute('BEGIN IMMEDIATE').close()
                try:
                    shape = _inspect(bound, project, witness, before)
                finally:
                    bound.conn.rollback()
                if before is None:
                    if shape.case == 'recording':
                        raise PassRefused('new-folder-pass-not-needed')
                    before = shape
                    journal.intent('pass-precheck', project, None, {
                        'case': before.case, 'pointer': before.pointer, 'prior': before.prior,
                    })
            writer_hold.check()
            store_bind.cut(journal, bound, project, job, now_ms)
        with store_bind.bound_ledger(guard, root, project, witness) as bound:
            chain, detail = _stage(journal, bound, project, job, witness, before, renderer, writer_hold)
    else:
        chain, detail = done
        after = replace(witness, chains=detail['chains'])
        with store_bind.bound_ledger(guard, root, project, after) as bound:
            mint = store_bind.mint_intent(journal, project, job,
                                          predecessor=(before.prior, 0), bound=bound)
            if store_bind.committed_mint(bound.conn, mint) != chain:
                raise _store_reverted()
            writer_hold.check()
            _settle(journal, bound, project, chain, before.prior, detail, renderer)
            if recorded_mint[3] is None:
                writer_hold.check()
                store_bind.publish_mint(journal, bound, mint, chain)

    report = _report(root, project, job, start, before, chain, detail)
    with store_bind.bound_ledger(guard, root, project, replace(witness, chains=detail['chains'])) as bound:
        writer_hold.check()
        _pointer(journal, bound, project, replace(before, pointer=detail['pointer']), chain)
    _make_report(journal, report, guard, root)
    return report


def _refuse_reverted(journal, guard, root, project):
    with store_backup.jobs_lock(root):
        guard.check(root)
        outcome = {'record': 'T13.c', 'cause': 'authority.store-reverted'}
        ident = journal.intent('pass-refused', project, None, outcome)
        journal.receipt(ident, outcome)


def new_folder_pass(guard, root, project_id, job_id, *, now_ms, writer_hold) -> PassReport:
    """Run an operator-admitted pass on a stopped, drained and fenced project.

    Each attempt requires a fresh exclusive seal service with no renderer.
    The caller holds the writer fence until the pass and report delivery end.
    """
    guard.check(root)
    root = store_layout.resolve_root(root)
    job = store_layout._canonical_job(job_id)
    seal.require_canonical_id(project_id)
    if type(now_ms) is not int or now_ms < 0:
        raise ValueError('pass requires Unix epoch milliseconds')
    if (getattr(writer_hold, 'project_id', None) != project_id
            or getattr(writer_hold, 'job_id', None) != job
            or not callable(getattr(writer_hold, 'check', None))):
        raise PassRefused('new-folder-pass-writer-hold-required')
    writer_hold.check()
    job_path = root / 'recovery' / job
    store_backup._ordinary_file(job_path / 'job.sqlite3', root)
    with _pass_renderer(root) as renderer, closing(store_steps.open_journal(job_path)) as journal:
        start, completed = _start_pass(journal, guard, root, project_id, job, now_ms)
        if completed is not None:
            before = _Folder(**store_bind._journal_step(journal, 'pass-precheck', project_id)[2])
            detail = _mint_detail(journal, project_id, completed)[2]
            report = _report(root, project_id, job, start, before, completed, detail)
        else:
            try:
                report = _run(journal, guard, root, project_id, job, now_ms,
                              start, renderer, writer_hold)
            except store_bind.BindRefused as fault:
                if isinstance(fault.__cause__, OSError):
                    raise fault.__cause__ from None
                _refuse_reverted(journal, guard, root, project_id)
                raise _store_reverted() from fault
            except approvals.RecordsFault as fault:
                if fault.cause == 'authority.store-reverted':
                    _refuse_reverted(journal, guard, root, project_id)
                raise
        _raise_report(guard, root, report, now_ms)
        return report

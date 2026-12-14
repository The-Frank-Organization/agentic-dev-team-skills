"""Confirmed checkout acts. Only registration and unregistration take a folder lock."""
from collections.abc import Callable, Mapping
from contextlib import closing, suppress
from dataclasses import dataclass, field
import errno
import os
import stat
from types import MappingProxyType
from typing import Literal, Protocol

from relay_engine import addresses, checkout_lock, checkout_store, store_layout, submit
from relay_engine.api_principals import OperatorPrincipal
from relay_engine.api_protocol import ComponentRefusal


class AdapterResult(Protocol):
    kind: str


HANDLED_KINDS: Mapping[str, frozenset[str]] = MappingProxyType({
    'install_hooks': frozenset({'installed', 'hooks_dir_elsewhere', 'hooks_not_a_folder',
                                'local_hook_conflict', 'hooks_unreadable', 'git_too_old'}),
    'remove_hooks': frozenset({'removed', 'hooks_not_a_folder', 'remove_failed'}),
    'inspect_hooks': frozenset({'hooks_state', 'hooks_dir_elsewhere', 'hooks_not_a_folder',
                                'hooks_unreadable', 'git_too_old'}),
    'resolve_checkout_path': frozenset({'resolved', 'not_a_checkout', 'git_no_answer'}),
})

REGISTER_ARGS = frozenset({'project', 'repository', 'git_common_dir', 'worktree_path'})
UNREGISTER_ARGS = frozenset({'git_common_dir', 'worktree_path'})
_SURFACES = ('terminal', 'page')
_NOT_OPERATOR = ComponentRefusal('E_API_AUTH', 'not_operator')
_INVALID_ARGS = ComponentRefusal('E_API_PROTOCOL', 'invalid_args')
HANDLER_FAULT = ComponentRefusal('E_API_INTERNAL', 'handler_fault')


@dataclass(frozen=True)
class StepOutcome:
    step: str
    outcome: str


@dataclass(frozen=True)
class ActAnswer:
    status: Literal['ok', 'refused', 'partial']
    code: str
    steps: tuple[StepOutcome, ...]
    remedy: str | None = None
    values: Mapping[str, str] = field(default_factory=dict)
    hooks: Mapping | None = None


class ActFault(Exception):
    """The act cannot name its outcome: a writer outcome not known, or an unknown kind."""


@dataclass(frozen=True)
class JobResult:
    state: Literal['committed', 'rolled_back', 'refused']
    value: object = None
    reason: str | None = None


@dataclass(frozen=True)
class CheckoutContext:
    catalogue_read: Callable
    catalogue_job: Callable
    ledger_job: Callable
    read_ledger: Callable
    served_projects: Callable[[], frozenset]
    install_hooks: Callable[[int], AdapterResult]
    inspect_hooks: Callable[[int], AdapterResult]
    remove_hooks: Callable[[int], AdapterResult]
    resolve_checkout_path: Callable[[str], AdapterResult]
    now_ms: Callable[[], int]
    monotonic_ns: Callable[[], int]


def refused_read_errors():
    from relay_engine import api_writer, errors

    return (api_writer.WriterUnavailable, store_layout.LayoutFault, api_writer.UndeclaredFile,
            errors.EngineError)


def is_refused_read(error) -> bool:
    from relay_engine import errors

    return not isinstance(error, errors.EngineError) or error.code == 'E-SCHEMA-MISMATCH'


def job_result(outcome) -> JobResult:
    """Read the writer's outcome; a not-known outcome is never read as failed or as done."""
    if outcome.indeterminate or outcome.fault == 'rollback_failed':
        raise ActFault('writer_outcome_not_known')
    if not outcome.commit and outcome.fault == 'stop_unwritten':
        # The stop refused the request and nothing was written: the same fact as a refused submit.
        return JobResult('refused', reason='stopped')
    if not outcome.commit:
        return JobResult('rolled_back', outcome.value)
    return JobResult('committed', outcome.value)


def checkout_context(service, hooks: Mapping[str, Callable], *,
                     monotonic_ns: Callable[[], int] | None = None) -> CheckoutContext:
    """Bind the acts to the service's writer, its clock and Adapter's four functions."""
    import time

    from relay_engine import api_writer, store_steps

    port = service.port

    def refusal(error):
        return JobResult('refused', reason=getattr(error, 'reason', None) or type(error).__name__)

    def run_checked(fn):
        def run(conn):
            try:
                return api_writer.JobOutcome(True, fn(conn))
            except checkout_store.CheckoutRefused as refused:
                return api_writer.JobOutcome(False, refused)
        return run

    def catalogue_job(fn):
        run = run_checked(fn)
        try:
            outcome = port.submit_declared(api_writer.DeclaredJob(
                store_steps.Declared('written', {}), lambda conns: run(conns['catalogue'])))
        except (api_writer.WriterUnavailable, store_layout.LayoutFault, api_writer.UndeclaredFile) as error:
            return refusal(error)
        return job_result(outcome)

    def ledger_job(project_id, fn):
        try:
            job = _LedgerJob(frozenset({port.ledger_file(project_id)}), run_checked(fn))
            outcome = port.submit(project_id, job)
        except (api_writer.WriterUnavailable, store_layout.LayoutFault, api_writer.UndeclaredFile) as error:
            return refusal(error)
        return job_result(outcome)

    def read_ledger(project_id, fn):
        return port.read_declared(store_steps.Declared(None, {project_id: 'read'}),
                                  lambda connections: fn(connections[project_id]))

    return CheckoutContext(
        catalogue_read=lambda fn: port.read_catalogue(fn), catalogue_job=catalogue_job,
        ledger_job=ledger_job, read_ledger=read_ledger, served_projects=lambda: port.served_projects(),
        install_hooks=hooks['install_hooks'], inspect_hooks=hooks['inspect_hooks'],
        remove_hooks=hooks['remove_hooks'], resolve_checkout_path=hooks['resolve_checkout_path'],
        now_ms=service.clock, monotonic_ns=monotonic_ns or time.monotonic_ns)


@dataclass(frozen=True)
class _LedgerJob:
    files: frozenset
    run: Callable


# -- shared reads -----------------------------------------------------------------------


def _one(conn, sql, parameters):
    with closing(conn.execute(sql, parameters)) as cursor:
        return cursor.fetchone()


def _project_by_name(conn, name):
    return _one(conn, 'SELECT project_id, state FROM project_routes WHERE name = ?', (name,))


def _project_name(conn, project_id):
    row = _one(conn, 'SELECT name FROM project_routes WHERE project_id = ?', (project_id,))
    return row[0] if row is not None else None


def _open_route(conn, dev, ino):
    return next((row for row in store_layout.checkout_routes(conn, dev=dev, ino=ino)
                 if row.ended_at is None), None)


@dataclass(frozen=True)
class _RepositoryName:
    name: str | None
    unread: bool


def _repository_name(ctx, project_id, repository_id) -> _RepositoryName:
    """Read a route's repository name in its own ledger, after any catalogue callback."""
    def read(conn):
        row = _one(conn, 'SELECT name FROM repositories WHERE id = ?', (repository_id,))
        return row[0] if row is not None else None

    try:
        return _RepositoryName(ctx.read_ledger(project_id, read), False)
    except refused_read_errors() as error:
        if not is_refused_read(error):
            raise
        return _RepositoryName(None, True)


def _elsewhere_values(project_name, name: _RepositoryName) -> dict:
    """Erratum 5 r3 P1: the three key sets of the elsewhere answer."""
    if name.unread:
        return {'other_project': project_name}
    if name.name is None:
        return {'project': project_name}
    return {'other_project': project_name, 'other_repository': name.name}


def _kind(function, result) -> str:
    kind = getattr(result, 'kind', None)
    if type(kind) is not str or kind not in HANDLED_KINDS[function]:
        raise ActFault('unhandled_kind')
    return kind


def _error_values(error: OSError, git_common_dir: str) -> dict:
    return {'git_common_dir': git_common_dir,
            'error_name': errno.errorcode.get(error.errno, str(error.errno)),
            'error_message': os.strerror(error.errno) if error.errno is not None else str(error)}


def _folder_refusal(error: OSError, git_common_dir: str):
    if error.filename is None:
        # The folder opened; flock or fstat failed for a reason other than another holder (erratum 9 X3).
        return 'checkout_lock_failed', _error_values(error, git_common_dir)
    if error.errno in (errno.ENOENT, errno.ENOTDIR):
        return 'checkout_folder_missing', {'git_common_dir': git_common_dir}
    return 'checkout_folder_unreadable', _error_values(error, git_common_dir)


class _IdFileError(Exception):
    """Erratum 9 X2: the id file could not be read, written or deleted."""

    def __init__(self, error: OSError):
        super().__init__(error)
        self.error = error


def _read_id(held):
    """The id file, first read at step d (erratum 9 r2 X2); a read error other than absence is named."""
    try:
        return checkout_lock.read_checkout_id(held)
    except OSError as error:
        raise _IdFileError(error) from error


def _hold(ctx, git_common_dir):
    """Step b: open and lock, or name why not; nothing changes either way."""
    try:
        return checkout_lock.hold(git_common_dir, monotonic_ns=ctx.monotonic_ns), None
    except checkout_lock.CheckoutBusy:
        return None, ('checkout_busy', {})
    except OSError as error:
        return None, _folder_refusal(error, git_common_dir)


def _register_step_b(failure, worktree_path):
    """Errata 5 and 6: a folder gone since the command resolved it is not a checkout; nothing changed."""
    code, values = failure
    if code == 'checkout_folder_missing':
        return 'not_a_checkout', {'path': worktree_path}
    return code, values


def _principal_refusal(principal):
    if not isinstance(principal, OperatorPrincipal) or principal.surface not in _SURFACES:
        return _NOT_OPERATOR
    return None


def _text_args(args, names):
    return (isinstance(args, Mapping) and set(args) == names
            and all(type(args[name]) is str for name in names))


def _hook_values(result, git_common_dir) -> dict:
    """The words' placeholders for a hooks result that is not success."""
    own = os.path.join(git_common_dir, 'hooks')
    if result.kind == 'hooks_dir_elsewhere':
        return {'scope': result.scope, 'value': result.value, 'own_hooks': own}
    if result.kind == 'hooks_not_a_folder':
        return {'path': own} if result.target is None else {'path': own, 'target': result.target}
    if result.kind == 'local_hook_conflict':
        return {'name': result.name}
    if result.kind == 'hooks_unreadable':
        return {'git_message': result.message}
    if result.kind == 'git_too_old':
        return {'found_version': result.version}
    return {}


def _empty_hooks(result_kind):
    return {'result': result_kind, 'done': [], 'remaining': [], 'error': None,
            'missing': [], 'not_current': []}


def _inspected_hooks(result) -> dict:
    hooks = _empty_hooks(result.kind)
    if result.kind == 'hooks_state':
        hooks['missing'] = list(result.missing)
        hooks['not_current'] = [name for name, _reason in result.not_current]
    return hooks


def _removal_hooks(result) -> dict:
    hooks = _empty_hooks(result.kind)
    if result.kind in ('removed', 'remove_failed'):
        hooks['done'] = [{'name': name, 'action': action} for name, action in result.done]
    if result.kind == 'remove_failed':
        hooks['remaining'] = [{'name': name, 'state': state} for name, state in result.remaining]
        error = result.error
        if error.files is not None:
            hooks['error'] = {'conflict': list(error.files)}
        else:
            number = error.errno
            hooks['error'] = {'call': error.call, 'name': error.name,
                              'errno': str(number) if number is not None else '0',
                              'message': os.strerror(number) if number is not None else ''}
    return hooks


# -- the owed ledger work, run by both acts ----------------------------------------------


def _owed_work(ctx, dev, ino) -> dict | None:
    """Section 7: every route on these keys with a NULL marker, its job then its acknowledgement.

    Answers each settled route's outcome and the path its ledger row names, by checkout id;
    None when the catalogue read of the owed routes is refused, so nothing ran and all stays owed.
    """
    try:
        routes = ctx.catalogue_read(lambda conn: tuple(
            row for row in store_layout.checkout_routes(conn, dev=dev, ino=ino)
            if row.ledger_synced_at is None))
    except refused_read_errors() as error:
        if not is_refused_read(error):
            raise
        return None
    outcomes = {}
    for route in routes:
        owed = 'write' if route.ended_at is None else 'end'
        step = checkout_store.write_ledger_row_step if owed == 'write' else checkout_store.end_ledger_row_step
        now = ctx.now_ms()
        job = ctx.ledger_job(route.project_id, lambda conn, route=route, step=step, now=now:
                             step(conn, route, now_ms=now))
        # Refused or rolled back: nothing was written and the route stays owed (plan r4 section 6).
        if job.state != 'committed':
            outcomes[route.checkout_id] = ('owed', route.worktree_path)
            continue
        now = ctx.now_ms()
        acknowledged = ctx.catalogue_job(lambda conn, route=route, owed=owed, now=now:
                                         checkout_store.acknowledge_step(conn, route.checkout_id, owed,
                                                                         now_ms=now))
        written = job.value if acknowledged.state == 'committed' else 'owed'
        outcomes[route.checkout_id] = (written, route.worktree_path)
    return outcomes


# -- registration ------------------------------------------------------------------------


def _register_step_i(outcomes, own):
    """Step i (section 5 i): owed while any route on these keys, this one included, stays owed.

    Owed comes before superseded: owed asks for an action. Otherwise the act's own route's outcome,
    with its row's path for superseded. A refused read of the owed routes ran nothing: owed.
    """
    if outcomes is None or any(outcome == 'owed' for outcome, _path in outcomes.values()):
        return 'owed', None
    return outcomes.get(own, (None, None))


@dataclass(frozen=True)
class _Clear:
    project_id: str


def _register_precheck(ctx, held, file_id, project, repository):
    """Step d: step 2's reads again, by the held keys, in three separate calls (G0)."""
    def snapshot(conn):
        found = _project_by_name(conn, project)
        route = _open_route(conn, held.dev, held.ino)
        other = _project_name(conn, route.project_id) if route is not None else None
        return found, route, other

    try:
        found, route, other_name = ctx.catalogue_read(snapshot)
    except refused_read_errors() as error:
        if not is_refused_read(error):
            raise
        return 'runtime_not_ready', {}
    if found is None:
        return 'project_not_found', {'project': project}
    project_id, state = found
    if state != 'active':
        return 'project_not_active', {'project': project}
    if route is not None:
        name = _repository_name(ctx, route.project_id, route.repository_id)
        if route.project_id != project_id:
            return 'checkout_registered_elsewhere', _elsewhere_values(other_name, name)
        if name.unread:
            return 'runtime_not_ready', {}
        if name.name is None:
            return 'checkout_registered_elsewhere', {'project': project}
        if name.name != repository:
            return 'checkout_registered_elsewhere', {'other_project': project,
                                                     'other_repository': name.name}
        if route.checkout_id != file_id:
            return 'checkout_route_unmatched', {'project': project, 'repository': repository}
        return _Clear(project_id)
    from relay_engine import checkout_route

    try:
        served = project_id in ctx.served_projects()
        state = checkout_route.repository_state(project_id, repository,
                                                read_ledger=ctx.read_ledger, served=served)
    except refused_read_errors() as error:
        if not is_refused_read(error):
            raise
        return 'runtime_not_ready', {}
    if state == 'new_unservable':
        return 'new_unservable', {'project': project, 'repository': repository}
    return _Clear(project_id)


def _keep_or_new_id(ctx, held) -> tuple[str, str]:
    """Step f: keep a well-formed id no other route holds, else write a new one."""
    file_id = _read_id(held)
    if file_id is not None:
        holder = ctx.catalogue_read(lambda conn: store_layout.checkout_route(conn, file_id))
        if holder is None or (holder.ended_at is None and (holder.dev, holder.ino) == (held.dev, held.ino)):
            return file_id, 'kept'
    checkout_id = submit.new_uuid7(ctx.now_ms())
    try:
        checkout_lock.write_checkout_id(held, checkout_id)
    except OSError as error:
        raise _IdFileError(error) from error
    return checkout_id, 'new'


def _ensure_repository(ctx, project_id, repository):
    """Step g: one ledger job; a stopped project's known name is read read-only (G3)."""
    now = ctx.now_ms()
    job = ctx.ledger_job(project_id, lambda conn: checkout_store.ensure_repository_step(
        conn, project_id, repository, now_ms=now))
    if job.state == 'committed':
        ensured = job.value
        return ('inserted' if ensured.inserted else 'found'), ensured.repository_id, ensured.ledger_order
    if job.state == 'rolled_back':
        refused = job.value
        return 'refused', getattr(refused, 'reason', 'runtime_not_ready'), None
    if job.reason != 'project_not_served':
        return 'refused', 'runtime_not_ready', None

    def read(conn):
        row = _one(conn, 'SELECT id FROM repositories WHERE project_id = ? AND name = ?',
                   (project_id, repository))
        order = _one(conn, 'SELECT COALESCE(MAX(route_created_at), 0) FROM repository_checkouts', ())[0]
        return (row[0] if row is not None else None), order

    try:
        repository_id, ledger_order = ctx.read_ledger(project_id, read)
    except refused_read_errors() as error:
        if not is_refused_read(error):
            raise
        return 'refused', 'runtime_not_ready', None
    if repository_id is None:
        return 'refused', 'new_unservable', None
    return 'read_readonly', repository_id, ledger_order


def _route_refusal_values(ctx, refused, project, repository, project_id) -> dict | None:
    """Step h's own refusals, named as step d names them; None where step d answers runtime_not_ready."""
    if refused.reason in ('project_not_found', 'project_not_active'):
        return {'project': project}
    if refused.reason == 'checkout_route_unmatched':
        return {'project': project, 'repository': repository}
    other = refused.detail['project_id']
    other_name = ctx.catalogue_read(lambda conn: _project_name(conn, other))
    name = _repository_name(ctx, other, refused.detail['repository_id'])
    if other == project_id and name.unread:
        return None
    return _elsewhere_values(other_name, name)


def register_act(principal: OperatorPrincipal, args: Mapping, *,
                 ctx: CheckoutContext) -> ActAnswer | ComponentRefusal:
    """Design r12 section 5, steps a to k, on the calling worker thread."""
    refusal = _principal_refusal(principal)
    if refusal is not None:
        return refusal
    if not _text_args(args, REGISTER_ARGS):
        return _INVALID_ARGS
    project, repository = args['project'], args['repository']
    try:
        addresses.validate_name('repository', repository)
    except addresses.AddressRefused:
        return ActAnswer('refused', 'repository_name_invalid', (StepOutcome('a', 'verified'),),
                         values={'name': repository})
    steps = [StepOutcome('a', 'verified')]

    def refused(code, values=None):
        return ActAnswer('refused', code, tuple(steps), values=values or {})

    held, failure = _hold(ctx, args['git_common_dir'])
    if held is None:
        return refused(*_register_step_b(failure, args['worktree_path']))
    with held:
        steps.append(StepOutcome('b', 'locked'))
        steps.append(StepOutcome('c', 'keys_read'))
        try:
            file_id = _read_id(held)
        except _IdFileError as failure:
            return refused('checkout_id_file_unreadable', _error_values(failure.error, args['git_common_dir']))
        clear = _register_precheck(ctx, held, file_id, project, repository)
        if not isinstance(clear, _Clear):
            return refused(*clear)
        steps.append(StepOutcome('d', 'clear'))

        installed = ctx.install_hooks(held.fd)
        if _kind('install_hooks', installed) != 'installed':
            return refused(installed.kind, _hook_values(installed, args['git_common_dir']))
        steps.append(StepOutcome('e', 'installed'))

        try:
            checkout_id, id_outcome = _keep_or_new_id(ctx, held)
        except _IdFileError as failure:
            return refused('checkout_id_file_unreadable', _error_values(failure.error, args['git_common_dir']))
        except refused_read_errors() as error:
            if not is_refused_read(error):
                raise
            return refused('runtime_not_ready')
        steps.append(StepOutcome('f', id_outcome))

        repository_outcome, repository_id, ledger_order = _ensure_repository(
            ctx, clear.project_id, repository)
        if repository_outcome == 'refused':
            values = ({'project': project, 'repository': repository}
                      if repository_id == 'new_unservable' else {})
            return refused(repository_id, values)
        steps.append(StepOutcome('g', repository_outcome))

        now = ctx.now_ms()
        route = checkout_store.NewRoute(checkout_id, clear.project_id, repository_id,
                                        args['git_common_dir'], args['worktree_path'],
                                        held.dev, held.ino)
        job = ctx.catalogue_job(lambda conn: checkout_store.register_route_step(
            conn, route, ledger_order=ledger_order, now_ms=now))
        if job.state == 'refused':
            return refused('runtime_not_ready')
        if job.state == 'rolled_back':
            reason = getattr(job.value, 'reason', None)
            if type(reason) is not str:
                raise ActFault('route_job_rolled_back')
            try:
                values = _route_refusal_values(ctx, job.value, project, repository, clear.project_id)
            except refused_read_errors() as error:
                if not is_refused_read(error):
                    raise
                values = None
            if values is None:
                return refused('runtime_not_ready')
            return refused(reason, values)
        route_outcome = ('already_registered' if isinstance(job.value, checkout_store.AlreadyRegistered)
                         else 'registered')
        steps.append(StepOutcome('h', route_outcome))

        ledger, ledger_path = _register_step_i(_owed_work(ctx, held.dev, held.ino), checkout_id)
        if ledger is not None:
            steps.append(StepOutcome('i', ledger))

        inspected = ctx.inspect_hooks(held.fd)
        kind = _kind('inspect_hooks', inspected)
        clean = kind == 'hooks_state' and not inspected.missing and not inspected.not_current
        after = 'clean' if clean else ('not_clean' if kind == 'hooks_state' else kind)
        steps.append(StepOutcome('j', after))

    values = {'project': project, 'repository': repository}
    if ledger == 'superseded':
        values['worktree_path'] = ledger_path
    if not clean:
        values.update(_hook_values(inspected, args['git_common_dir']))
    partial = not clean or ledger in ('owed', 'superseded')
    return ActAnswer('partial' if partial else 'ok', route_outcome, tuple(steps), values=values,
                     hooks=None if clean else _inspected_hooks(inspected))


# -- unregistration ----------------------------------------------------------------------


def _unregister_step_e(outcomes, own):
    """Step e names the directory's owed ledger work (section 6 e): owed while any route stays owed.

    A refused read of the owed routes ran nothing, so the work stays owed. Otherwise the act's own
    route's outcome, or, with no open route at step d, the newest settled route's outcome.
    """
    if outcomes is None:
        return 'owed'
    if not outcomes:
        return None
    if any(outcome == 'owed' for outcome, _path in outcomes.values()):
        return 'owed'
    if own is not None and own in outcomes:
        return outcomes[own][0]
    return next(reversed(outcomes.values()))[0]


def _delete_id(held) -> bool:
    """Step f: delete the id file. A folder or other non-regular file at its path is no id: absent.

    A failure after the name is gone (the folder's fsync) still deleted it; only a name that stays is refused.
    """
    try:
        info = os.lstat('adt-checkout-id', dir_fd=held.fd)
    except FileNotFoundError:
        return False
    except OSError as error:
        raise _IdFileError(error) from error
    if not stat.S_ISREG(info.st_mode):
        return False
    try:
        return checkout_lock.delete_checkout_id(held)
    except OSError as error:
        try:
            os.lstat('adt-checkout-id', dir_fd=held.fd)
        except FileNotFoundError:
            return True
        except OSError:
            pass
        raise _IdFileError(error) from error


def _selection_matches(conn, held, selected):
    """Read the current and selected routes in one snapshot while holding the folder lock."""
    try:
        conn.execute('BEGIN').close()
        current = _open_route(conn, held.dev, held.ino)
        row = store_layout.checkout_route(conn, selected)
        conn.execute('COMMIT').close()
    except BaseException:
        with suppress(BaseException):
            conn.execute('ROLLBACK').close()
        raise
    if current is not None:
        return current.checkout_id == selected
    return (row is not None and row.ended_at is not None
            and (row.dev, row.ino) == (held.dev, held.ino))


def unregister_act(principal: OperatorPrincipal, args: Mapping, *, ctx: CheckoutContext,
                   selected: str | None = None) -> ActAnswer | ComponentRefusal:
    """Design r12 section 6, steps a to h, on the calling worker thread."""
    refusal = _principal_refusal(principal)
    if refusal is not None:
        return refusal
    if not _text_args(args, UNREGISTER_ARGS):
        return _INVALID_ARGS
    steps = [StepOutcome('a', 'verified')]

    def refused(code, values=None):
        return ActAnswer('refused', code, tuple(steps), values=values or {})

    held, failure = _hold(ctx, args['git_common_dir'])
    if held is None:
        return refused(*failure)
    with held:
        steps.append(StepOutcome('b', 'locked'))
        steps.append(StepOutcome('c', 'keys_read'))
        # Page step c1 must precede every job, including cleanup for an ended registration.
        if selected is not None:
            try:
                matches = ctx.catalogue_read(lambda conn: _selection_matches(conn, held, selected))
            except refused_read_errors() as error:
                if not is_refused_read(error):
                    raise
                return refused('runtime_not_ready')
            if not matches:
                return refused('checkout_selection_stale')
        try:
            file_id = _read_id(held)
        except _IdFileError as failure:
            return refused('checkout_id_file_unreadable', _error_values(failure.error, args['git_common_dir']))

        now = ctx.now_ms()
        job = ctx.catalogue_job(lambda conn: checkout_store.unregister_route_step(
            conn, dev=held.dev, ino=held.ino, checkout_id=file_id, now_ms=now))
        if job.state == 'refused':
            return refused('runtime_not_ready')
        if job.state != 'committed':
            raise ActFault('unregister_rolled_back')
        ended = job.value
        if isinstance(ended, checkout_store.Ended):
            steps.append(StepOutcome('d', ended.end_reason))
            own = ended.checkout_id
        else:
            steps.append(StepOutcome('d', 'not_registered'))
            own = None

        ledger = _unregister_step_e(_owed_work(ctx, held.dev, held.ino), own)
        if ledger is not None:
            steps.append(StepOutcome('e', ledger))

        try:
            deleted = _delete_id(held)
        except _IdFileError as failure:
            # Erratum 9 r2 X2: a late refusal; the route ended at step d and step e ran.
            return refused('checkout_id_file_unreadable', _error_values(failure.error, args['git_common_dir']))
        steps.append(StepOutcome('f', 'deleted' if deleted else 'absent'))

        removed = ctx.remove_hooks(held.fd)
        removal = _kind('remove_hooks', removed)
        steps.append(StepOutcome('g', removal))

    values = {}
    if removal == 'hooks_not_a_folder':
        values = _hook_values(removed, args['git_common_dir'])
    partial = removal != 'removed' or ledger == 'owed'
    code = 'unregistered' if own is not None else 'not_registered'
    return ActAnswer('partial' if partial else 'ok', code, tuple(steps), values=values,
                     hooks=_removal_hooks(removed))


# -- the wire ----------------------------------------------------------------------------


def answer_mapping(answer: ActAnswer) -> dict:
    """The one wire shape both acts return: strings, null, and the named arrays only."""
    for key, value in answer.values.items():
        if type(key) is not str or type(value) is not str:
            raise TypeError('answer values are text')
    return {'status': answer.status, 'code': answer.code, 'values': dict(answer.values),
            'steps': [{'step': step.step, 'outcome': step.outcome} for step in answer.steps],
            'hooks': None if answer.hooks is None else dict(answer.hooks),
            'remedy': answer.remedy}


def bind_act(act: Callable[..., ActAnswer | ComponentRefusal],
             ctx: CheckoutContext) -> Callable[[OperatorPrincipal, Mapping], Mapping | ComponentRefusal]:
    """The handler TerminalActs calls: the act, then its one wire shape."""
    def handler(principal, args):
        try:
            answer = act(principal, args, ctx=ctx)
        except ActFault:
            return HANDLER_FAULT
        except refused_read_errors() as error:
            # A read refused after step d: what the earlier steps did is not named here.
            if not is_refused_read(error):
                raise
            return HANDLER_FAULT
        if isinstance(answer, ComponentRefusal):
            return answer
        return answer_mapping(answer)
    return handler


@dataclass(frozen=True)
class Resolved:
    git_common_dir: str
    worktree_path: str


def resolve_in_service(worktree_path: str, *, resolve: Callable[[str], AdapterResult]) -> Resolved | ActAnswer:
    """Use Adapter's bounded resolver once, after the page checks the name."""
    verified = (StepOutcome('a', 'verified'),)
    if not os.path.isabs(worktree_path):
        return ActAnswer('refused', 'path_not_absolute', verified)
    result = resolve(worktree_path)
    kind = _kind('resolve_checkout_path', result)
    if kind == 'resolved':
        return Resolved(result.git_common_dir, result.worktree_path)
    values = {'path': worktree_path}
    if kind == 'git_no_answer' and result.git_message is not None:
        values['git_message'] = result.git_message
    return ActAnswer('refused', kind, verified, values=values)


# -- forget an entry selected on the operator page ----------------------------------------


def _forget_snapshot(conn, selected):
    conn.execute('BEGIN').close()
    try:
        route = store_layout.checkout_route(conn, selected)
        if route is None or (route.ended_at is not None and route.ledger_synced_at is not None):
            result = route, (), ()
        else:
            result = route, store_layout.project_routes(conn), store_layout.open_stops(conn)
        conn.execute('COMMIT').close()
        return result
    except BaseException:
        if conn.in_transaction:
            with suppress(Exception):
                conn.execute('ROLLBACK').close()
        raise


def _forget_folder(route):
    """Compare identities only. A replacement at the same path belongs to someone else."""
    path = route.git_common_dir
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    except OSError as error:
        if error.errno in (errno.ENOENT, errno.ENOTDIR):
            return None
        return ActAnswer('refused', 'checkout_folder_unreadable', (), values=_error_values(error, path))
    try:
        try:
            identity = os.fstat(fd)
        finally:
            os.close(fd)
    except OSError as error:
        return ActAnswer('refused', 'checkout_folder_unreadable', (), values=_error_values(error, path))
    if (identity.st_dev, identity.st_ino) == (route.dev, route.ino):
        return ActAnswer('refused', 'checkout_folder_present', (), values={'git_common_dir': path})
    return None


def _forget_step(conn, step):
    from relay_engine.api_writer import JobOutcome

    try:
        return JobOutcome(True, step(conn))
    except Exception as error:
        # Ask the writer to roll back. Only its final outcome can confirm that rollback.
        return JobOutcome(False, error)


def _forget_result(send):
    """Keep G2's three rollback_failed cases distinct at the writer boundary."""
    from relay_engine import api_writer

    try:
        outcome = send()
    except api_writer.TurnIndeterminate:
        return 'unknown', 'indeterminate'
    except api_writer.WriterUnavailable as error:
        return ('unknown' if error.reason == 'rollback_failed' else 'refused'), error.reason
    except (store_layout.LayoutFault, api_writer.UndeclaredFile) as error:
        return 'refused', type(error).__name__
    if outcome.indeterminate:
        return 'unknown', 'rollback_failed' if outcome.fault == 'rollback_failed' else 'indeterminate'
    if outcome.commit:
        return 'committed', outcome.value
    if outcome.fault == 'stop_unwritten':
        return 'refused', 'stopped'
    if isinstance(outcome.value, checkout_store.CheckoutRefused):
        return 'refused', outcome.value.reason
    return 'refused', 'rolled back'


def forget_act(principal, args, *, ctx) -> ActAnswer | ComponentRefusal:
    """Remove one registration by id. No folder lock, hook operation or path-based end."""
    if type(principal) is not OperatorPrincipal or principal.surface != 'page':
        return ComponentRefusal('E_API_AUTH', 'not_signed_in')

    from relay_engine import api_platform, api_writer, store_steps

    selected = args['checkout_id']
    port = ctx.port
    try:
        route, projects, stops = port.read_catalogue(lambda conn: _forget_snapshot(conn, selected))
        if route is None:
            return ActAnswer('refused', 'checkout_selection_stale', ())
        ended = route.ended_at is not None
        if ended and route.ledger_synced_at is not None:
            return ActAnswer('ok', 'already_removed', ())
        states = api_platform.service_projects(projects, stops, *port.project_view())
    except refused_read_errors() as error:
        if not is_refused_read(error):
            raise
        return ComponentRefusal('E_API_UNAVAILABLE', 'runtime_not_ready')

    project = route.project_id
    name = next((p.name for p in projects if p.project_id == project), project)
    values = {'project': name, 'worktree_path': route.worktree_path}
    if not any(row['project_id'] == project and row['state'] == 'served' for row in states):
        return ActAnswer('refused', 'project_not_served', (), values=values)
    if not ended:
        refusal = _forget_folder(route)
        if refusal is not None:
            return refusal

    def ledger():
        now = ctx.clock()
        job = _LedgerJob(frozenset({port.ledger_file(project)}), lambda conn: _forget_step(
            conn, lambda db: checkout_store.forget_ledger_row_step(db, route, now_ms=now)))
        return port.submit(project, job)

    def catalogue(step):
        now = ctx.clock()
        job = api_writer.DeclaredJob(store_steps.Declared('written', {}), lambda conns: _forget_step(
            conns['catalogue'], lambda db: step(db, now)))
        return _forget_result(lambda: port.submit_declared(job))

    # Write an ended row even when registration never completed its own ledger write.
    state, value = _forget_result(ledger)
    if state != 'committed':
        code = 'record_unknown' if state == 'unknown' else 'record_unavailable'
        if state == 'refused' and value == 'project_not_served':
            code = 'project_not_served'
        return ActAnswer('refused', code, (), values=dict(values, reason=value))

    if not ended:
        state, value = catalogue(lambda conn, now: checkout_store.forget_route_step(
            conn, checkout_id=selected, now_ms=now))
        if state != 'committed':
            code = 'route_unknown' if state == 'unknown' else 'record_ended_route_open'
            return ActAnswer('partial', code, (), values=dict(values, reason=value))
        if isinstance(value, checkout_store.Ended):
            return ActAnswer('ok', 'removed', (), values=values)
        if not isinstance(value, checkout_store.NotRegistered):
            raise ActFault('unhandled_kind')

    # Another act can end the route without settling the marker. Either acknowledgement is safe.
    state, value = catalogue(lambda conn, now: checkout_store.acknowledge_step(
        conn, selected, 'end', now_ms=now))
    if state != 'committed':
        code = 'marker_unknown' if state == 'unknown' else 'record_ended_marker_owed'
        return ActAnswer('partial', code, (), values=dict(values, reason=value))
    return ActAnswer('ok', 'record_finished', (), values=values)

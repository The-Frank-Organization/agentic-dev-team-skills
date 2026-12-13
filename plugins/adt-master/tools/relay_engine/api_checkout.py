"""Checkout registration reads and confirmed acts."""
from contextlib import closing
from dataclasses import dataclass
import os
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from relay_engine.checkout_route import CheckoutRoute, ListedRoute

from relay_engine import api_compose, api_definitions as d, errors
from relay_engine.api_protocol import ComponentRefusal

_ROUTE = 'checkout.route'
_NOT_READY = ComponentRefusal('E_API_UNAVAILABLE', 'runtime_not_ready')


@dataclass(frozen=True)
class _CatalogueSnapshot:
    registered: bool
    project_id: str | None
    project_name: str | None
    repository_id: str | None
    pending: bool
    requested_project_id: str | None
    current: "CheckoutRoute | None"
    routes: "tuple[ListedRoute, ...]"


def _snapshot(conn, dev, ino, checkout_id, requested_project):
    from relay_engine import checkout_route

    route, routes = checkout_route.route_snapshot(conn, dev=dev, ino=ino)
    open_project_id = route.project_id if route is not None else None
    open_name = next((item.project for item in routes if item.open), None)
    requested_project_id = None
    if requested_project is not None:
        with closing(conn.execute('SELECT project_id FROM project_routes WHERE name = ?',
                                  (requested_project,))) as cursor:
            found = cursor.fetchone()
        requested_project_id = found[0] if found is not None else None
    return _CatalogueSnapshot(
        route is not None and route.checkout_id == checkout_id, open_project_id, open_name,
        route.repository_id if route is not None else None,
        any(item.owed != 'none' for item in routes), requested_project_id, route, routes)


def _checkout_keys(directory):
    from relay_engine import checkout_lock

    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        info = os.fstat(fd)
        checkout_id = checkout_lock.read_checkout_id(checkout_lock.HeldCheckout(fd, info.st_dev, info.st_ino))
        return info.st_dev, info.st_ino, checkout_id
    finally:
        os.close(fd)


def _refused_read(error):
    return not isinstance(error, errors.EngineError) or error.code == 'E-SCHEMA-MISMATCH'


def _route(args, _principal, checkout_port):
    from relay_engine import api_writer, checkout_route, store_layout, store_steps

    port = checkout_port.store
    refusals = (api_writer.WriterUnavailable, store_layout.LayoutFault,
                api_writer.UndeclaredFile, errors.EngineError)
    try:
        dev, ino, checkout_id = _checkout_keys(args['git_common_dir'])
    except OSError:
        return _NOT_READY
    requested_project = args.get('project')
    requested_repository = args.get('repository')
    both_present = requested_project is not None and requested_repository is not None
    try:
        catalogue = port.read_catalogue(
            lambda conn: _snapshot(conn, dev, ino, checkout_id, requested_project if both_present else None))
    except refusals as error:
        if not _refused_read(error):
            raise
        return _NOT_READY

    # Leave the catalogue callback before either guarded ledger read.
    def read_ledger(project, fn):
        declaration = store_steps.Declared(None, {project: 'read'})
        return port.read_declared(declaration, lambda connections: fn(connections[project]))

    def read_ledger_row(project, path):
        def by_path(conn):
            with closing(conn.execute('SELECT checkout_id, ended_at FROM repository_checkouts WHERE path = ?',
                                      (path,))) as cursor:
                return cursor.fetchone()
        return read_ledger(project, by_path)

    try:
        observed = checkout_route.path_holder(catalogue.current, read_ledger_row=read_ledger_row,
                                              read_catalogue=port.read_catalogue)
    except refusals as error:
        if not _refused_read(error):
            raise
        return _NOT_READY
    holder = observed.holder
    flag = checkout_route.wire_bool
    repository_name = None
    name_unread = False
    if catalogue.project_id is not None:
        def read_name(conn):
            with closing(conn.execute('SELECT name FROM repositories WHERE id = ?',
                                      (catalogue.repository_id,))) as cursor:
                row = cursor.fetchone()
            return row[0] if row is not None else None

        try:
            repository_name = read_ledger(catalogue.project_id, read_name)
        except refusals as error:
            if not _refused_read(error):
                raise
            name_unread = True

    state = None
    if both_present and (catalogue.project_id is None
                         or catalogue.project_id == catalogue.requested_project_id):
        asked = catalogue.requested_project_id
        if asked is None:
            return ComponentRefusal('E_API_NOT_FOUND', 'project_unknown')
        try:
            served = asked in port.served_projects()
            state = checkout_route.repository_state(
                asked, requested_repository, read_ledger=read_ledger, served=served)
        except refusals as error:
            if not _refused_read(error):
                raise
            return _NOT_READY

    return {'registered': checkout_route.wire_bool(catalogue.registered),
            'open_on_inode': checkout_route.wire_bool(catalogue.project_id is not None),
            'project': catalogue.project_name, 'repository': repository_name,
            'repository_id': catalogue.repository_id if catalogue.registered else None,
            'pending': checkout_route.wire_bool(catalogue.pending),
            'repository_name_unread': checkout_route.wire_bool(name_unread),
            'repository_state': state,
            'routes': [dict(checkout_id=r.checkout_id, project=r.project, repository_id=r.repository_id,
                            worktree_path=r.worktree_path, open=flag(r.open), owed=r.owed)
                       for r in catalogue.routes],
            'path_holder_unread': flag(observed.unread),
            'path_holder': None if holder is None else dict(
                checkout_id=holder.checkout_id, this_route=flag(holder.this_route),
                ledger_ended=flag(holder.ledger_ended), holder_state=holder.holder_state)}


def _register(args, principal, checkout_port):
    from relay_engine.api_principals import OperatorPrincipal

    if type(principal) is not OperatorPrincipal or principal.surface != 'page':
        return ComponentRefusal('E_API_AUTH', 'not_signed_in')

    from relay_engine import addresses, checkout_acts as acts, checkout_cli

    context = checkout_port.context
    names = {'project': args['project'], 'repository': args['repository']}

    def result(answer, checkout=None):
        if isinstance(answer, ComponentRefusal):
            return answer
        view = checkout_cli.answer_from_mapping(answer)
        text = checkout_cli.render(view, surface='page', act='register', checkout=checkout,
                                   step_names=names, store_root=context.store_root)
        return {'answer': answer, 'text': text}

    try:
        addresses.validate_name('repository', args['repository'])
    except addresses.AddressRefused:
        refusal = acts.ActAnswer('refused', 'repository_name_invalid', (acts.StepOutcome('a', 'verified'),),
                                 values={'name': args['repository']})
        return result(acts.answer_mapping(refusal))

    hooks = getattr(context, 'checkout_hooks', None)
    if hooks is None:
        return _NOT_READY
    ctx = acts.checkout_context(context, hooks)
    try:
        resolved = acts.resolve_in_service(args['worktree_path'], resolve=ctx.resolve_checkout_path)
    except acts.ActFault:
        return acts.HANDLER_FAULT
    if isinstance(resolved, acts.ActAnswer):
        return result(acts.answer_mapping(resolved))
    request = dict(names, git_common_dir=resolved.git_common_dir, worktree_path=resolved.worktree_path)
    answer = acts.bind_act(acts.register_act, ctx)(principal, request)
    return result(answer, resolved.worktree_path)


def _unregister(args, principal, checkout_port):
    from relay_engine.api_principals import OperatorPrincipal

    if type(principal) is not OperatorPrincipal or principal.surface != 'page':
        return ComponentRefusal('E_API_AUTH', 'not_signed_in')

    from functools import partial
    from relay_engine import checkout_acts as acts, checkout_cli

    context = checkout_port.context
    hooks = getattr(context, 'checkout_hooks', None)
    if hooks is None:
        return _NOT_READY
    ctx = acts.checkout_context(context, hooks)
    selected_act = partial(acts.unregister_act, selected=args['checkout_id'])
    request = {key: args[key] for key in ('git_common_dir', 'worktree_path')}
    answer = acts.bind_act(selected_act, ctx)(principal, request)
    if isinstance(answer, ComponentRefusal):
        return answer
    text = checkout_cli.render(checkout_cli.answer_from_mapping(answer), surface='page', act='unregister',
                               checkout=args['worktree_path'], store_root=context.store_root)
    return {'answer': answer, 'text': text}


def _forget(args, principal, checkout_port):
    from relay_engine.api_principals import OperatorPrincipal

    if type(principal) is not OperatorPrincipal or principal.surface != 'page':
        return ComponentRefusal('E_API_AUTH', 'not_signed_in')

    from relay_engine import checkout_acts, checkout_cli

    answer = checkout_acts.forget_act(principal, args, ctx=checkout_port.context)
    if isinstance(answer, ComponentRefusal):
        return answer
    return {'answer': answer.code, 'text': checkout_cli.forget_text(answer.code, answer.values)}


def _list(_args, _principal, checkout_port):
    from relay_engine import api_writer, checkout_cli, checkout_route, store_layout

    root = checkout_port.context.store_root
    try:
        listed = checkout_route.list_checkouts(checkout_port.store, store_root=root)
    except (api_writer.WriterUnavailable, store_layout.LayoutFault,
            api_writer.UndeclaredFile, errors.EngineError) as error:
        if not _refused_read(error):
            raise
        return _NOT_READY
    answer = checkout_route.list_answer(listed)
    return dict(answer, truncated_line=checkout_cli.truncated_line(answer, store_root=root))


_PURPOSES = ('checkout_register', 'checkout_unregister')
_MAX_RESULT_BYTES = 65536


def _without_hooks(_principal, _args):
    return _NOT_READY


@dataclass(frozen=True)
class CheckoutPort:
    """The checkout component's own port; Store's writer stays reachable as `store`."""
    store: object
    context: object

    def terminal_registrations(self):
        from relay_engine import checkout_acts

        hooks = getattr(self.context, 'checkout_hooks', None)
        if hooks is None:
            return tuple((purpose, _without_hooks, _MAX_RESULT_BYTES) for purpose in _PURPOSES)
        ctx = checkout_acts.checkout_context(self.context, hooks)
        acts = {'checkout_register': checkout_acts.register_act,
                'checkout_unregister': checkout_acts.unregister_act}
        return tuple((purpose, checkout_acts.bind_act(acts[purpose], ctx), _MAX_RESULT_BYTES)
                     for purpose in _PURPOSES)


def checkout_component() -> api_compose.ApiComponent:
    ref = d.TypeRef

    def fields(*specs):
        return d.Record(tuple(d.FieldDef(name, ref(type_name), *extra)
                              for name, type_name, *extra in specs))

    types = (
        d.TypeDef('CheckoutRegisterArgs', fields(
            ('project', 'Utf8'), ('repository', 'Utf8'), ('worktree_path', 'Utf8'))),
        d.TypeDef('CheckoutRegisterStatus', d.LiteralSet(('ok', 'refused', 'partial'))),
        # Preserve outside text in both copies. The encoded response must fit one frame.
        d.TypeDef('CheckoutOutputText', d.String(r'[^\x00]*', 0, None)),
        d.TypeDef('CheckoutOptionalOutputText', d.Nullable(ref('CheckoutOutputText'))),
        d.TypeDef('CheckoutRegisterValues', fields(*(
            (key, 'CheckoutOutputText', True) for key in (
                'project', 'repository', 'other_project', 'other_repository', 'worktree_path',
                'git_common_dir', 'error_name', 'error_message', 'name', 'scope', 'value',
                'own_hooks', 'path', 'target', 'git_message', 'found_version')))),
        d.TypeDef('CheckoutActStep', fields(('step', 'Utf8'), ('outcome', 'Utf8'))),
        d.TypeDef('CheckoutActSteps', d.Array(ref('CheckoutActStep'), 10)),
        d.TypeDef('CheckoutHookNames', d.Array(ref('Utf8'), d.MAX_ARRAY_ITEMS)),
        # Registration only reports inspection. Removal actions never occur in this answer.
        d.TypeDef('CheckoutNoActions', d.Array(ref('Utf8'), 0)),
        d.TypeDef('CheckoutInspection', fields(
            ('result', 'Utf8'), ('done', 'CheckoutNoActions'), ('remaining', 'CheckoutNoActions'),
            ('error', 'CheckoutOptionalOutputText'), ('missing', 'CheckoutHookNames'),
            ('not_current', 'CheckoutHookNames'))),
        d.TypeDef('CheckoutOptionalInspection', d.Nullable(ref('CheckoutInspection'))),
        d.TypeDef('CheckoutRegisterAnswer', fields(
            ('status', 'CheckoutRegisterStatus'), ('code', 'Utf8'), ('values', 'CheckoutRegisterValues'),
            ('steps', 'CheckoutActSteps'), ('hooks', 'CheckoutOptionalInspection'),
            ('remedy', 'CheckoutOptionalOutputText'))),
        d.TypeDef('CheckoutRegisterResult', fields(
            ('answer', 'CheckoutRegisterAnswer'), ('text', 'CheckoutOutputText'))),
        d.TypeDef('CheckoutForgetArgs', fields(('checkout_id', 'OpaqueId'))),
        d.TypeDef('CheckoutForgetAnswer', d.LiteralSet((
            'removed', 'record_finished', 'already_removed', 'checkout_selection_stale',
            'project_not_served', 'record_unavailable', 'record_ended_route_open',
            'record_unknown', 'route_unknown', 'marker_unknown', 'record_ended_marker_owed',
            'checkout_folder_present', 'checkout_folder_unreadable'))),
        d.TypeDef('CheckoutForgetResult', fields(
            ('answer', 'CheckoutForgetAnswer'), ('text', 'CheckoutOutputText'))),
        d.TypeDef('CheckoutUnregisterArgs', fields(
            ('checkout_id', 'OpaqueId'), ('git_common_dir', 'Utf8'), ('worktree_path', 'Utf8'))),
        d.TypeDef('CheckoutRemovedHook', fields(('name', 'Utf8'), ('action', 'Utf8'))),
        d.TypeDef('CheckoutRemainingHook', fields(('name', 'Utf8'), ('state', 'Utf8'))),
        d.TypeDef('CheckoutRemovedHooks', d.Array(ref('CheckoutRemovedHook'), d.MAX_ARRAY_ITEMS)),
        d.TypeDef('CheckoutRemainingHooks', d.Array(ref('CheckoutRemainingHook'), d.MAX_ARRAY_ITEMS)),
        d.TypeDef('CheckoutConflictFiles', d.Array(ref('CheckoutOutputText'), 2)),
        # The existing wire error is untagged. answer_from_mapping checks the two exact key sets.
        d.TypeDef('CheckoutRemovalError', fields(
            ('conflict', 'CheckoutConflictFiles', True), ('call', 'Utf8', True),
            ('name', 'CheckoutOutputText', True), ('errno', 'UInt64', True),
            ('message', 'CheckoutOutputText', True))),
        d.TypeDef('CheckoutOptionalRemovalError', d.Nullable(ref('CheckoutRemovalError'))),
        d.TypeDef('CheckoutRemoval', fields(
            ('result', 'Utf8'), ('done', 'CheckoutRemovedHooks'), ('remaining', 'CheckoutRemainingHooks'),
            ('error', 'CheckoutOptionalRemovalError'), ('missing', 'CheckoutNoActions'),
            ('not_current', 'CheckoutNoActions'))),
        d.TypeDef('CheckoutOptionalRemoval', d.Nullable(ref('CheckoutRemoval'))),
        d.TypeDef('CheckoutUnregisterAnswer', fields(
            ('status', 'CheckoutRegisterStatus'), ('code', 'Utf8'), ('values', 'CheckoutRegisterValues'),
            ('steps', 'CheckoutActSteps'), ('hooks', 'CheckoutOptionalRemoval'),
            ('remedy', 'CheckoutOptionalOutputText'))),
        d.TypeDef('CheckoutUnregisterResult', fields(
            ('answer', 'CheckoutUnregisterAnswer'), ('text', 'CheckoutOutputText'))),
        d.TypeDef('CheckoutListArgs', fields()),
        d.TypeDef('CheckoutProjectState', d.LiteralSet(
            ('served', 'stopped', 'not_served_yet', 'held', 'not_active'))),
        d.TypeDef('ListedCheckoutWire', fields(
            ('checkout_id', 'OpaqueId'), ('project_id', 'OpaqueId'), ('project', 'Utf8'),
            ('project_state', 'CheckoutProjectState'), ('repository', 'CheckoutOptionalText'),
            ('worktree_path', 'Utf8'), ('git_common_dir', 'Utf8'), ('created_at', 'UInt64'))),
        d.TypeDef('CheckoutListEntries', d.Array(ref('ListedCheckoutWire'), 500)),
        d.TypeDef('CheckoutListLine', d.String(r'[^\x00]*', 0, 41388)),
        d.TypeDef('CheckoutOptionalLine', d.Nullable(ref('CheckoutListLine'))),
        d.TypeDef('CheckoutListResult', fields(
            ('checkouts', 'CheckoutListEntries'), ('truncated', 'CheckoutRouteFlag'),
            ('truncated_line', 'CheckoutOptionalLine'))),
        d.TypeDef('CheckoutOptionalText', d.Nullable(ref('Utf8'))),
        d.TypeDef('CheckoutOptionalRepositoryId', d.Nullable(ref('OpaqueId'))),
        d.TypeDef('CheckoutRouteFlag', d.LiteralSet(('true', 'false'))),
        d.TypeDef('CheckoutRepositoryState', d.LiteralSet(('known', 'new', 'new_unservable'))),
        d.TypeDef('CheckoutOptionalRepositoryState', d.Nullable(ref('CheckoutRepositoryState'))),
        d.TypeDef('CheckoutRouteArgs', fields(
            ('git_common_dir', 'Utf8'), ('project', 'CheckoutOptionalText', True),
            ('repository', 'CheckoutOptionalText', True))),
        d.TypeDef('CheckoutOwed', d.LiteralSet(('write', 'end', 'none'))),
        d.TypeDef('CheckoutListedRoute', fields(
            ('checkout_id', 'OpaqueId'), ('project', 'Utf8'), ('repository_id', 'OpaqueId'),
            ('worktree_path', 'Utf8'), ('open', 'CheckoutRouteFlag'), ('owed', 'CheckoutOwed'))),
        d.TypeDef('CheckoutListedRoutes', d.Array(ref('CheckoutListedRoute'), d.MAX_ARRAY_ITEMS)),
        d.TypeDef('CheckoutHolderState', d.LiteralSet(('open', 'ended', 'unknown'))),
        d.TypeDef('CheckoutPathHolder', fields(
            ('checkout_id', 'OpaqueId'), ('this_route', 'CheckoutRouteFlag'),
            ('ledger_ended', 'CheckoutRouteFlag'), ('holder_state', 'CheckoutHolderState'))),
        d.TypeDef('CheckoutOptionalPathHolder', d.Nullable(ref('CheckoutPathHolder'))),
        d.TypeDef('CheckoutRouteResult', fields(
            ('registered', 'CheckoutRouteFlag'), ('open_on_inode', 'CheckoutRouteFlag'),
            ('project', 'CheckoutOptionalText'), ('repository', 'CheckoutOptionalText'),
            ('repository_id', 'CheckoutOptionalRepositoryId'),
            ('pending', 'CheckoutRouteFlag'), ('repository_name_unread', 'CheckoutRouteFlag'),
            ('repository_state', 'CheckoutOptionalRepositoryState'),
            ('routes', 'CheckoutListedRoutes'), ('path_holder_unread', 'CheckoutRouteFlag'),
            ('path_holder', 'CheckoutOptionalPathHolder'))),
    )
    error = ref('ApiError')
    operation = d.OperationDef(_ROUTE, ref('CheckoutRouteArgs'), ref('CheckoutRouteResult'),
                               error, 'unsigned', 'pure_observation', 'read_repeat', 'none')
    listing = d.OperationDef('checkout.list', ref('CheckoutListArgs'), ref('CheckoutListResult'),
                             error, 'unsigned', 'pure_observation', 'read_repeat', 'none')
    register = d.OperationDef('checkout.register', ref('CheckoutRegisterArgs'), ref('CheckoutRegisterResult'),
                              error, 'operator', 'operator_confirmed_act', 'none', 'none')
    unregister = d.OperationDef('checkout.unregister', ref('CheckoutUnregisterArgs'), ref('CheckoutUnregisterResult'),
                                error, 'operator', 'operator_confirmed_act', 'none', 'none')
    forget = d.OperationDef('checkout.forget', ref('CheckoutForgetArgs'), ref('CheckoutForgetResult'),
                            error, 'operator', 'operator_confirmed_act', 'none', 'none')
    graph = d.DefinitionGraph(types, (operation, listing, register, unregister, forget), error)
    return api_compose.ApiComponent('checkout', graph,
                                    {_ROUTE: _route, 'checkout.list': _list, 'checkout.register': _register,
                                     'checkout.unregister': _unregister, 'checkout.forget': _forget},
                                    lambda context: CheckoutPort(context.port, context))


@dataclass(frozen=True)
class _LedgerJob:
    """One writer job on a project's ledger, as the writer's worker form takes it."""
    run: object
    files: frozenset


def _job_state(submit):
    """Read one writer job's outcome as section 6 names it, never guessing an unknown one."""
    from relay_engine import api_writer, store_layout

    try:
        outcome = submit()
    except api_writer.TurnIndeterminate:
        return 'unknown', None
    except api_writer.WriterUnavailable as error:
        return ('unknown' if error.reason == 'rollback_failed' else 'refused'), None
    except (store_layout.LayoutFault, api_writer.UndeclaredFile, errors.EngineError):
        return 'refused', None
    except api_writer.NestedWriterJob:
        raise
    except Exception:
        # A raise is never read as committed: the route stays owed for the next serve.
        return 'fault', None
    if outcome.indeterminate:
        return 'unknown', None
    if not outcome.commit:
        return 'rolled_back', None
    return 'committed', outcome.value


def settle_owed_ends(port, project_id, *, now_ms, stopping, log):
    """F11: end the ledger row of each ended route whose end is owed, then acknowledge it.

    It runs only on a thread that holds no writer job. Each job is its own submission.
    A route whose ledger job is not committed stays owed for the project's next serve.
    """
    from relay_engine import api_writer, checkout_store, store_layout, store_steps

    if stopping():
        return ()
    try:
        routes = port.read_declared(
            store_steps.Declared('read', {}),
            lambda connections: store_layout.owed_ended_routes(connections['catalogue'], project_id))
    except (api_writer.WriterUnavailable, store_layout.LayoutFault,
            api_writer.UndeclaredFile, errors.EngineError) as error:
        if not stopping():
            log(project_id, None, 'read_refused ' + type(error).__name__)
        return ()
    results = []
    for route in routes:
        if stopping():
            break

        def end_row(conn, route=route):
            ended = checkout_store.forget_ledger_row_step(conn, route, now_ms=now_ms())
            return api_writer.JobOutcome(True, ended)

        state, _ = _job_state(lambda: port.submit(project_id, _LedgerJob(
            end_row, frozenset({port.ledger_file(project_id)}))))
        if state != 'committed':
            outcome = 'ledger_' + state
        elif stopping():
            outcome = 'ledger_committed_not_acknowledged'
        else:
            def acknowledge(connections, route=route):
                return api_writer.JobOutcome(True, checkout_store.acknowledge_step(
                    connections['catalogue'], route.checkout_id, 'end', now_ms=now_ms()))

            state, value = _job_state(lambda: port.submit_declared(api_writer.DeclaredJob(
                store_steps.Declared('written', {}), acknowledge)))
            if state == 'committed':
                outcome = 'settled' if value else 'already_settled'
            else:
                outcome = 'acknowledgement_' + state
        log(project_id, route.checkout_id, outcome)
        results.append((route.checkout_id, outcome))
    return tuple(results)

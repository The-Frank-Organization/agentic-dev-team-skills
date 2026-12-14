"""Read checkout registrations and repository names without taking a write turn."""
from collections.abc import Callable, Mapping
from contextlib import closing, suppress
from dataclasses import dataclass
from typing import Literal, TYPE_CHECKING

from relay_engine import store_layout

if TYPE_CHECKING:
    from relay_engine.api_writer import StorePort

CheckoutRoute = store_layout.CheckoutRoute


def open_on_inode(catalogue_conn, *, dev: int, ino: int) -> CheckoutRoute | None:
    """Return the latest open route on the checkout's two filesystem keys."""
    return next((row for row in store_layout.checkout_routes(catalogue_conn, dev=dev, ino=ino)
                 if row.ended_at is None), None)


def registered(catalogue_conn, *, dev: int, ino: int,
               checkout_id: str | None) -> CheckoutRoute | None:
    """Require both filesystem identity and a matching id for registration."""
    route = open_on_inode(catalogue_conn, dev=dev, ino=ino)
    return route if route is not None and route.checkout_id == checkout_id else None


def repository_state(project: str, repository: str, *, read_ledger: Callable,
                     served: bool) -> Literal['known', 'new', 'new_unservable']:
    """Classify absence only after a successful read of the requested ledger."""
    def exists(conn):
        with closing(conn.execute('SELECT 1 FROM repositories WHERE project_id = ? AND name = ?',
                                  (project, repository))) as cursor:
            return cursor.fetchone() is not None

    if read_ledger(project, exists):
        return 'known'
    return 'new' if served else 'new_unservable'


def wire_bool(value: bool) -> str:
    return 'true' if value else 'false'


def bool_from_wire(value: str) -> bool:
    if value == 'true':
        return True
    if value == 'false':
        return False
    raise ValueError('checkout wire flag must be true or false text')


@dataclass(frozen=True)
class ListedRoute:
    checkout_id: str
    project: str
    repository_id: str
    worktree_path: str
    open: bool
    owed: Literal['write', 'end', 'none']


@dataclass(frozen=True)
class PathHolder:
    checkout_id: str
    this_route: bool
    ledger_ended: bool
    holder_state: Literal['open', 'ended', 'unknown']


@dataclass(frozen=True)
class HolderRead:
    unread: bool
    holder: PathHolder | None


def route_snapshot(catalogue_conn, *, dev: int, ino: int) -> tuple[CheckoutRoute | None, tuple[ListedRoute, ...]]:
    """Read the open route and the status list from the same catalogue rows."""
    names = {}
    listed = []
    current = None
    for row in store_layout.checkout_routes(catalogue_conn, dev=dev, ino=ino):
        if row.ended_at is None:
            current = row
        elif row.ledger_synced_at is not None:
            continue
        if row.project_id not in names:
            with closing(catalogue_conn.execute('SELECT name FROM project_routes WHERE project_id = ?',
                                                (row.project_id,))) as cursor:
                names[row.project_id] = cursor.fetchone()[0]
        owed = 'none' if row.ledger_synced_at is not None else 'write' if row.ended_at is None else 'end'
        listed.append(ListedRoute(row.checkout_id, names[row.project_id], row.repository_id,
                                  row.worktree_path, row.ended_at is None, owed))
    return current, tuple(listed)


def listed_routes(catalogue_conn, *, dev: int, ino: int) -> tuple[ListedRoute, ...]:
    return route_snapshot(catalogue_conn, dev=dev, ino=ino)[1]


def path_holder(open_route: CheckoutRoute | None, *,
                read_ledger_row: Callable[[str, str], tuple[str, int | None] | None],
                read_catalogue: Callable) -> HolderRead:
    if open_route is None:
        return HolderRead(False, None)
    from relay_engine import checkout_acts

    try:
        row = read_ledger_row(open_route.project_id, open_route.worktree_path)
    except checkout_acts.refused_read_errors() as error:
        if not checkout_acts.is_refused_read(error):
            raise
        return HolderRead(True, None)
    if row is None:
        return HolderRead(False, None)
    checkout_id, ended_at = row

    def classify(conn):
        owner = store_layout.checkout_route(conn, checkout_id)
        state = 'unknown' if owner is None else 'open' if owner.ended_at is None else 'ended'
        return PathHolder(checkout_id, checkout_id == open_route.checkout_id, ended_at is not None, state)

    return HolderRead(False, read_catalogue(classify))


LIST_MAX_ENTRIES = 500
LIST_MAX_BYTES = 8_388_608


@dataclass(frozen=True)
class ListedCheckout:
    checkout_id: str
    project_id: str
    project: str
    project_state: str
    repository: str | None
    worktree_path: str
    git_common_dir: str
    created_at: int


@dataclass(frozen=True)
class ListedCheckouts:
    entries: tuple[ListedCheckout, ...]
    truncated: bool


def _list_snapshot(conn):
    try:
        conn.execute('BEGIN').close()
        routes = store_layout.open_checkout_routes(conn)
        projects = store_layout.project_routes(conn)
        stops = store_layout.open_stops(conn)
        conn.execute('COMMIT').close()
        return routes, projects, stops
    except BaseException:
        if conn.in_transaction:
            with suppress(BaseException):
                conn.execute('ROLLBACK').close()
        raise


def _repository_names(port, project, wanted):
    from relay_engine import api_writer, store_steps

    def read(connections):
        conn = connections[project]
        with closing(conn.execute('SELECT id, name FROM repositories WHERE project_id = ?',
                                  (project,))) as cursor:
            return {key: name for key, name in cursor if key in wanted}

    try:
        return port.read_declared(store_steps.Declared(None, {project: 'read'}), read)
    except api_writer.WriterUnavailable as error:
        if error.reason != 'project_not_served':
            raise
        return {}


def _list_row(entry):
    return dict(checkout_id=entry.checkout_id, project_id=entry.project_id,
                project=entry.project, project_state=entry.project_state,
                repository=entry.repository, worktree_path=entry.worktree_path,
                git_common_dir=entry.git_common_dir, created_at=str(entry.created_at))


def list_answer(listed: ListedCheckouts) -> Mapping:
    return {'checkouts': [_list_row(entry) for entry in listed.entries],
            'truncated': wire_bool(listed.truncated)}


def _cut(entries, store_root):
    from relay_engine import checkout_cli, jcs

    # The empty array already accounts for both brackets. Add rows and commas only.
    sizes = [0]
    for entry in entries[:LIST_MAX_ENTRIES]:
        sizes.append(sizes[-1] + int(len(sizes) > 1) + len(jcs.jcs_encode(_list_row(entry))))

    def measure(count, cut):
        answer = {'checkouts': entries[:count], 'truncated': wire_bool(cut)}
        line = checkout_cli.truncated_line(answer, store_root=store_root)
        envelope = dict(checkouts=[], truncated=answer['truncated'], truncated_line=line)
        return sizes[count] + len(jcs.jcs_encode(envelope))

    # Removing the warning can make the whole result smaller than a proper prefix.
    if len(entries) <= LIST_MAX_ENTRIES and measure(len(entries), False) <= LIST_MAX_BYTES:
        return ListedCheckouts(tuple(entries), False)
    keep = 0
    for count in range(1, min(len(entries) - 1, LIST_MAX_ENTRIES) + 1):
        if measure(count, True) > LIST_MAX_BYTES:
            break
        keep = count
    return ListedCheckouts(tuple(entries[:keep]), True)


def list_checkouts(port: 'StorePort', *, store_root: str) -> ListedCheckouts:
    from relay_engine import api_platform

    routes, projects, stops = port.read_catalogue(_list_snapshot)
    names = {row.project_id: row.name for row in projects}
    states = {row['project_id']: row['state']
              for row in api_platform.service_projects(projects, stops, *port.project_view())}
    wanted = {}
    for route in routes:
        if states.get(route.project_id) == 'served':
            wanted.setdefault(route.project_id, set()).add(route.repository_id)
    repositories = {project: _repository_names(port, project, ids)
                    for project, ids in wanted.items()}
    entries = [
        ListedCheckout(row.checkout_id, row.project_id, names[row.project_id],
                       states.get(row.project_id, 'not_active'),
                       repositories.get(row.project_id, {}).get(row.repository_id),
                       row.worktree_path, row.git_common_dir, row.created_at)
        for row in routes]
    entries.sort(key=lambda row: (row.project.encode(), row.worktree_path.encode(),
                                  row.checkout_id.encode()))
    return _cut(entries, store_root)

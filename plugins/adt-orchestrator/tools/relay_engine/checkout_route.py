"""Read checkout registrations and repository names without taking a write turn."""
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from typing import Literal

from relay_engine import store_layout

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

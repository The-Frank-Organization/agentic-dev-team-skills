"""Check two-host integration evidence. Do not schedule any test."""

import ast
import re
from hashlib import sha256


def _require_row(ok):
    if not ok:
        raise ValueError("invalid coverage row")


def _fields(value, *keys):
    _require_row(type(value) is dict and set(value) == set(keys))


def _word(s):
    return type(s) is str and bool(s.strip()) and not any(c in s for c in "\n\r\0")


def _strings(items, *, empty=False):
    _require_row(type(items) is list and (empty or items) and all(map(_word, items)))
    _require_row(len(set(items)) == len(items))


def _mapping(obj, *, empty=True):
    _require_row(type(obj) is dict and (empty or obj))
    _require_row(all(_word(k) and _word(v) for k, v in obj.items()))


def _shape(row):
    _fields(row, "names", "linux", "env", "mac", "mac_support", "mac_lines", "records", "full_on_mac")
    names, linux = row["names"], row["linux"]
    _fields(names, "count", "sha256")
    _require_row(type(names["count"]) is int and names["count"] > 0)
    _require_row(_word(names["sha256"]) and re.fullmatch("[a-f0-9]{64}", names["sha256"]))
    _fields(linux, "host", "python_min", "lines", "nested_failure", "stdout")
    _require_row(_word(linux["host"]))
    version = linux["python_min"]
    _require_row(type(version) is list and len(version) == 2 and all(type(x) is int and x >= 0 for x in version))
    _mapping(linux["lines"])
    _mapping(linux["nested_failure"])
    _require_row(type(linux["stdout"]) is list)
    for event in linux["stdout"]:
        _fields(event, "test", "keys", "fixed", "times")
        _require_row(_word(event["test"]) and type(event["fixed"]) is dict)
        _strings(event["keys"])
        _strings(event["times"], empty=True)
        fixed, times = set(event["fixed"]), set(event["times"])
        _require_row(not fixed.intersection(times) and fixed | times == set(event["keys"]))
    # A single test can produce multiple events. mac_lines can name a test in mac.
    _fields(row["env"], "PYTHONDONTWRITEBYTECODE", "PYTHONPATH", "PYTHONWARNINGS")
    for name in ("env", "mac", "mac_support", "mac_lines", "records"):
        _mapping(row[name])
    _strings(row["full_on_mac"])
    for name in row["full_on_mac"]:
        _require_row(not name.startswith("/") and all(c not in ("", ".", "..") for c in name.split("/")))


class NoCoverageRow(ValueError):
    """The coverage file is well formed but the requested module has no entry."""


def load_row(raw: bytes, module: str) -> dict:
    import adapter_parts
    doc = adapter_parts._decode(raw)
    _fields(doc, "version", "rows")
    _require_row(type(doc["version"]) is int and doc["version"] == 1)
    rows = doc["rows"]
    _require_row(type(rows) is dict and all(map(_word, rows)))
    for row in rows.values():
        _shape(row)
    if module not in rows:
        raise NoCoverageRow("module has no coverage row")
    return rows[module]


def descriptions(source: bytes, ids: list[str]) -> dict[str, str]:
    """One module at a time. Never load test code to discover its descriptions."""
    tree = ast.parse(source)
    result = {}
    for name in ids:
        _, owner, method = name.rsplit(".", 2)
        classes = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == owner]
        if len(classes) != 1:
            raise ValueError(name)
        methods = [node for node in classes[0].body
                   if isinstance(node, ast.FunctionDef) and node.name == method]
        if len(methods) != 1:
            raise ValueError(name)
        doc = ast.get_docstring(methods[0], clean=False)
        line = doc.strip().split("\n")[0].strip() if doc else ""
        if line:
            if len(line.splitlines()) != 1:
                raise ValueError(name)
            result[name] = line
    return result


def _descriptions(repo, module, approved, ids, support):
    import adapter_parts
    groups = {module: dict.fromkeys(ids)}
    for name in support:
        origin, _, _ = name.rsplit(".", 2)
        groups.setdefault(origin, {})[name] = None
    result = {}
    for origin, names in groups.items():
        if not all(part.isidentifier() for part in origin.split(".")):
            raise ValueError("invalid module")
        path = repo/approved.file if origin == module else repo/"tools"/(origin.replace(".", "/") + ".py")
        result.update(descriptions(adapter_parts._bytes(path), list(names)))
    return result


def _coverage(repo, module, raw, reasons, docs=None):
    import release_check_isolated as isolated
    if raw is None:
        reasons[2] = "invalid coverage row"
        return None, None
    try:
        row = load_row(raw, module)
    except NoCoverageRow:
        reasons[2] = "module has no coverage row"
        return None, None
    except ValueError:
        reasons[2] = "invalid coverage row"
        return None, None
    approved = isolated.APPROVED.get(module)
    if approved is None:
        reasons[3] = "module absent from APPROVED"
        return row, None
    try:
        ids = isolated.expected_ids(module, approved, repo)
    except (ValueError, SyntaxError, FileNotFoundError):
        reasons[3] = "source names unavailable"
        return row, None
    signature = sha256("".join(name + "\n" for name in ids).encode()).hexdigest()
    if row["names"] != dict(count=len(ids), sha256=signature):
        reasons[3] = "source count or digest differs"
    try:
        found = _descriptions(repo, module, approved, ids, row["mac_support"])
        if docs is not None:
            docs.update(found)
    except (ValueError, SyntaxError, FileNotFoundError):
        reasons.setdefault(3, "source description unavailable")
    mac = row["mac"]
    if [name for name in ids if name in mac] != list(mac) or set(ids).intersection(row["mac_support"]):
        reasons[4] = "Mac selection differs"
    return row, ids

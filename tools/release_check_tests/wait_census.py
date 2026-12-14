"""Static wait inventory shared by the evidence writer and the regression tests.

Parse source as data. Never import a candidate test or evaluate its expressions.
"""

import ast
from collections import Counter
from dataclasses import dataclass, replace
import operator
import re
import textwrap
import warnings


def paths(root):
    tools = root / "tools"
    directories = [*tools.rglob("tests"), *tools.glob("*_tests")]
    files = {p for directory in directories for p in directory.rglob("*")
             if p.suffix in (".py", ".sh", ".mjs", ".ts", ".js") and p.is_file()}
    files.update(tools.glob("check-*.py"))
    files.update(tools.glob("check-*.sh"))
    files.update(tools / p for p in ("release-check.py", "release_check_batch.py",
                                     "adapters/claude-code/test-adapter.sh"))
    return sorted(p.relative_to(root).as_posix() for p in files)


@dataclass(frozen=True)
class Site:
    file: str
    line: int
    function: str
    call: str
    value: float | None
    unit: str
    kind: str
    outer: str = ""
    source: str = "ast"
    expression: str = ""
    launcher_limit: str = ""

    def key(self):
        return self.file, self.function, self.call, self.value, self.unit

    @property
    def short(self):
        return self.value is not None and self.value < {"s": 60, "ms": 60000, "ns": 60_000_000_000}[self.unit]


# Positions are zero based. In particular a Queue's first argument is not its timeout.
POSITIONS = {
    "sleep": 0, "join": 0, "settimeout": 0, "result": 0, "exception": 0,
    "wait": 0, "wait_for": 1, "acquire": 1, "get": 1, "put": 2,
    "communicate": 1, "select": 3, "as_completed": 1, "Barrier": 2,
    "poll": 0, "create_connection": 1,
}
ARITHMETIC = {ast.Add: operator.add, ast.Sub: operator.sub,
              ast.Mult: operator.mul, ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv}
CLOCK = re.compile(r"(?:time\.)?(?:monotonic|perf_counter|time)(?:_ns)?\(\)")
TIME_WORD = re.compile(r"deadline|timeout|seconds|delay|budget|grace|_s$|_ms$", re.I)


def number(node, names):
    """Resolve only constants, simple arithmetic and numeric names in this scope."""
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        return node.value if abs(node.value) < 1e15 else None
    if isinstance(node, ast.IfExp):
        # Either branch might be the shorter ceiling.
        choices = [number(side, names) for side in (node.body, node.orelse)]
        return min(choices) if None not in choices else None
    if isinstance(node, (ast.Name, ast.Attribute)):
        return names.get(ast.unparse(node))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
        values = [number(arg, names) for arg in node.args]
        if len(values) >= 2 and None not in values and node.func.id in ("min", "max"):
            return (min if node.func.id == "min" else max)(values)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        n = number(node.operand, names)
        if n is not None:
            return -n if isinstance(node.op, ast.USub) else n
    if isinstance(node, ast.BinOp) and type(node.op) in ARITHMETIC:
        a, b = number(node.left, names), number(node.right, names)
        if a is not None and b is not None and not (b == 0 and isinstance(node.op, (ast.Div, ast.FloorDiv))):
            result = ARITHMETIC[type(node.op)](a, b)
            if abs(result) < 1e15:
                return result
    return None


def bindings(body, inherited, prefix=""):
    names = inherited.copy()
    for statement in body:
        if isinstance(statement, (ast.Assign, ast.AnnAssign)):
            targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    key = target.id
                    names[key] = number(statement.value, names)
                    if prefix:
                        names["self." + key] = names[prefix + "." + key] = names[key]
    return names


def duration(node):
    """Return the interval in an absolute monotonic deadline."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        if isinstance(node.left, ast.Call) and CLOCK.fullmatch(ast.unparse(node.left)):
            return node.right
    return node


def timeout_arg(node):
    func = ast.unparse(node.func)
    method = func.rsplit(".", 1)[-1]
    for kw in node.keywords:
        if kw.arg == "seconds" and method in ("wait_until", "wait_for", "wait_for_path", "wait_gone"):
            return kw.value, "s"
        if kw.arg in ("timeout", "timeout_ms", "timeout_s", "timeout_ns", "deadline", "ceiling"):
            if isinstance(kw.value, ast.Constant) and kw.value.value is None:
                return None, ""
            return kw.value, {"timeout_ms": "ms", "timeout_ns": "ns"}.get(kw.arg, "s")
    if method == "get" and node.args:
        # Queue.get(block, timeout) and dict.get(key, default) share a name.
        block = node.args[0]
        if not ((isinstance(block, ast.Constant) and isinstance(block.value, bool)) or
                (isinstance(block, ast.Name) and block.id in ("block", "blocking"))):
            return None, ""
    if method == "poll" and node.args and (
            len(node.args) > 1 or ".clock" in ast.unparse(node.args[0])):
        return None, ""
    index = POSITIONS.get(method)
    if method == "wait" and (func in ("futures.wait", "concurrent.futures.wait", "asyncio.wait")
                             or func == "wait" and len(node.args) > 1):
        index = 1
    if method == "select" and len(node.args) == 1 and "selector" in func:
        index = 0
    if index is None or len(node.args) <= index:
        return None, ""
    arg = node.args[index]
    if method == "join" and (func.endswith("path.join") or len(node.args) != 1 or
                             isinstance(node.func, ast.Attribute) and
                             isinstance(node.func.value, (ast.Constant, ast.JoinedStr)) or
                             isinstance(arg, (ast.List, ast.Tuple, ast.ListComp, ast.GeneratorExp, ast.Lambda))):
        return None, ""
    if method in ("get", "put", "acquire") and func.startswith(("os.", "sys.", "env.")):
        return None, ""
    if isinstance(arg, ast.Constant) and type(arg.value) not in (int, float):
        return None, ""
    if isinstance(arg, (ast.Lambda, ast.Starred)):
        return None, ""
    return arg, "s"


EMBEDDED = re.compile(
    r"\b(?:sleep|wait|join|communicate|acquire|result|exception|select|settimeout|wait_for|"
    r"as_completed|get|put|monotonic|monotonic_ns|perf_counter|poll|Barrier)\s*\("
    r"|\btimeout(?:_ms|_ns|_s)?\s*=|['\"](?:/bin/)?sleep['\"],")
FALLBACK = re.compile(
    r"\b(sleep|wait|join|acquire|result|exception|settimeout|poll)\s*\(\s*(?:timeout\s*=\s*)?"
    r"|\b(timeout(?:_ms)?)\s*=\s*|\b(monotonic)\(\)\s*\+\s*")
NUM = re.compile(r"(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")


def parse(source):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        warnings.simplefilter("ignore", DeprecationWarning)
        return ast.parse(source)


class PythonSites(ast.NodeVisitor):
    def __init__(self, path, rows, offset=0, scope="", depth=0):
        self.path, self.rows, self.offset = path, rows, offset
        self.scope, self.depth = scope, depth
        self.names = {}
        self.limits = {}
        self.outer = ""
        self.recorded = set()

    def record(self, node, kind, arg, unit="s", *, value=None):
        self.recorded.add(arg)
        if value is None:
            value = number(duration(arg), self.names)
        if kind == "deadline" and "_ns()" in ast.unparse(node):
            unit = "ns"
        if kind == "elapsed" and "--deadline-ms" in ast.unparse(node):
            unit = "ms"
        line = node.lineno if kind == "rounds" else arg.lineno
        self.rows.append(Site(self.path, self.offset + line, self.scope,
                              ast.unparse(node), value, unit, kind, self.outer,
                              "embedded" if self.depth else "ast", ast.unparse(arg)))

    def visit_Module(self, node):
        self.names = bindings(node.body, self.names)
        self.generic_visit(node)

    def scope_body(self, node):
        old = self.scope, self.names, self.limits, self.outer
        self.scope = f"{self.scope}.{node.name}".strip(".")
        self.limits, self.outer = {}, ""
        self.names = self.names.copy()
        is_class = isinstance(node, ast.ClassDef)
        if not is_class:
            args = node.args
            positional = args.posonlyargs + args.args
            pairs = list(zip(reversed(positional), reversed(args.defaults)))
            pairs.extend(zip(args.kwonlyargs, args.kw_defaults))
            for param, arg in pairs:
                self.names[param.arg] = number(arg, self.names)
                if (arg is not None and TIME_WORD.search(param.arg)
                        and not (isinstance(arg, ast.Constant) and arg.value is None)):
                    self.record(arg, "default:" + param.arg, arg,
                                "ms" if param.arg.endswith("_ms") else "s")
        self.names = bindings(node.body, self.names, node.name if is_class else "")
        local = self.names
        self.generic_visit(node)
        self.scope, self.names, self.limits, self.outer = old
        if is_class:
            self.names.update((k, v) for k, v in local.items() if k.startswith(node.name + "."))

    visit_ClassDef = visit_FunctionDef = visit_AsyncFunctionDef = scope_body

    def visit_Assign(self, node):
        if isinstance(node.targets[0], ast.Tuple) and isinstance(node.value, ast.Tuple):
            for left, right in zip(node.targets[0].elts, node.value.elts):
                if duration(right) is not right:
                    key = ast.unparse(left)
                    self.limits[key] = f"{key} at {self.offset + node.lineno}"
        target = ast.unparse(node.targets[0])
        arg = duration(node.value)
        if (arg is node.value and target.endswith("deadline") and
                isinstance(arg, ast.BinOp) and isinstance(arg.op, ast.Add)):
            arg = arg.right
        if arg is not node.value:
            self.recorded.add(node.value)
            self.record(node, "deadline", arg)
            self.limits[target] = f"{target} at {self.offset + node.lineno}"
        elif isinstance(node.targets[0], ast.Name):
            if target == "timeout" and isinstance(node.value, ast.Constant):
                self.record(node, "timeout setting", node.value)
            if (target.isupper() and re.search(r"(?:_SECONDS|_WAIT_S|_START_S|_INTERVAL|_TIMEOUT_S)$", target)
                    and number(node.value, self.names) is not None):
                self.record(node, "setting", node.value)
            self.names[target] = number(node.value, self.names)
        self.generic_visit(node)

    def visit_Compare(self, node):
        if len(node.comparators) == 1:
            rhs = node.comparators[0]
            lhs = ast.unparse(node.left)
            if (re.search(r"\belapsed\b|(?:monotonic|perf_counter)\(\) - ", lhs)
                    and isinstance(node.ops[0], (ast.Gt, ast.GtE, ast.Lt, ast.LtE))):
                self.record(node, "elapsed", rhs)
        self.generic_visit(node)

    def visit_BinOp(self, node):
        interval = duration(node)
        if interval is not node and node not in self.recorded:
            self.record(node, "deadline", interval)
        self.generic_visit(node)

    def loop(self, node):
        previous = self.outer
        body = list(ast.walk(node))
        reads = {n.id for n in body if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
        limits = [value for name, value in self.limits.items() if name in reads]
        if "deadline" in reads and "deadline" not in self.limits:
            limits.append("dynamic deadline")
        self.outer = ", ".join(limits) or previous or "unbounded loop"
        if isinstance(node, ast.For) and isinstance(node.iter, ast.Call) and (
                ast.unparse(node.iter.func) == "range" and len(node.iter.args) == 1):
            rounds = number(node.iter.args[0], self.names)
            for call in body:
                if isinstance(call, ast.Call) and ast.unparse(call.func).endswith(".sleep") and call.args:
                    step = number(call.args[0], self.names)
                    if step is not None and rounds is not None:
                        self.record(node.iter, "rounds", call.args[0], value=rounds * step)
                        self.outer = f"rounds at {self.offset + node.lineno}"
                        break
        self.generic_visit(node)
        self.outer = previous

    visit_While = visit_For = loop

    def visit_List(self, node):
        # A child may run sleep directly, including in a Docker command.
        for name, arg in zip(node.elts, node.elts[1:]):
            if (isinstance(name, ast.Constant) and name.value in ("sleep", "/bin/sleep")
                    and isinstance(arg, ast.Constant) and NUM.fullmatch(str(arg.value))):
                self.record(node, "sleep", arg, value=float(arg.value))
        self.generic_visit(node)

    visit_Tuple = visit_List

    def visit_Call(self, node):
        method = ast.unparse(node.func).rsplit(".", 1)[-1]
        arg, unit = timeout_arg(node)
        if arg is not None:
            self.record(node, method, arg, unit)
        elif method in ("assertLess", "assertLessEqual") and len(node.args) >= 2:
            if re.search(r"monotonic|perf_counter|elapsed|duration|deadline|\.time(?:_ns)?\(|started|latency",
                         ast.unparse(node.args[0]) + " " + ast.unparse(node.args[1]), re.I):
                self.record(node, "elapsed", node.args[1])
        start = len(self.rows)
        self.generic_visit(node)
        # A subprocess cap bounds the embedded program, but does not turn
        # a bare sleep into a poll step. Keep that cap separate from outer.
        if arg is not None and method in {"run", "call", "check_call", "check_output"}:
            limit = f"{method} at {self.offset + node.lineno}, {ast.unparse(arg)} {unit}"
            for index in range(start, len(self.rows)):
                row = self.rows[index]
                if row.function.startswith(self.scope + ".<script>") and not row.launcher_limit:
                    self.rows[index] = replace(row, launcher_limit=limit)

    def visit_JoinedStr(self, node):
        # A formatted child program can span several literal fragments.
        def fragment(part):
            if isinstance(part, ast.Constant):
                return part.value
            value = number(part.value, self.names)
            return "DYNAMIC_VALUE" if value is None else repr(value)
        source = "".join(map(fragment, node.values))
        self.embedded(node, source)
        for part in node.values:
            if isinstance(part, ast.FormattedValue):
                self.visit(part.value)

    def visit_Constant(self, node):
        if isinstance(node.value, str):
            self.embedded(node, node.value)
        elif isinstance(node.value, bytes):
            self.embedded(node, node.value.decode("utf-8", errors="replace"))

    def embedded(self, node, source):
        start = len(self.rows)
        self.parse_embedded(node, source)
        if self.depth or start == len(self.rows):
            return
        # Match adjacent literals against their own physical lines only.
        # One physical line can contain several logical lines and vice versa.
        first = node.lineno
        for i in range(start, len(self.rows)):
            row = self.rows[i]
            marker = "sleep " if row.source == "shell" else row.kind + "("
            if row.kind == "sleep" and row.call.startswith(("[", "(")):
                marker = "sleep"
            candidates = []
            for lineno in range(first, node.end_lineno + 1):
                line = self.lines[lineno - 1]
                if marker in line:
                    candidates.append(lineno)
            exact = [n for n in candidates if row.expression in self.lines[n - 1]]
            if candidates:
                first = min(exact or candidates, key=lambda n: abs(n - row.line))
                self.rows[i] = replace(row, line=first)

    def parse_embedded(self, node, source):
        offset = self.offset + node.lineno - 1
        scope = self.scope + ".<script>"
        if not EMBEDDED.search(source):
            if SHELL_SLEEP.search(source):
                for row in scripts("child.sh", source):
                    self.rows.append(replace(row, file=self.path, function=scope,
                                             line=offset + min(row.line, node.end_lineno - node.lineno + 1)))
            return
        try:
            program = parse(textwrap.dedent(source))
        except (SyntaxError, ValueError):
            program = None
        if program is not None and self.depth < 5:
            child = PythonSites(self.path, self.rows, offset, scope, self.depth + 1)
            child.names = self.names.copy()
            start = len(self.rows)
            child.visit(program)
            # Escaped newlines in adjacent literals add virtual source lines.
            # Align multiline payloads to the closing physical line of the string.
            delta = max(0, source.count("\n") - (node.end_lineno - node.lineno))
            if delta:
                for i in range(start, len(self.rows)):
                    row = self.rows[i]
                    self.rows[i] = replace(row, line=max(offset + 1, row.line - delta))
            return
        for line_no, line in enumerate(source.splitlines(), offset + 1):
            for match in FALLBACK.finditer(line):
                literal = NUM.match(line, match.end())
                kind = next(group for group in match.groups() if group)
                self.rows.append(Site(self.path, line_no, scope, line.strip(),
                                      float(literal[0]) if literal else None,
                                      "ms" if kind == "timeout_ms" else "s", kind,
                                      source="line scan", expression=line[match.end():].strip()))


JS_WAIT = re.compile(
    r"\b(timeout)\s*:\s*|\b(setDefaultTimeout|setDefaultNavigationTimeout|waitForTimeout|delay)"
    r"\s*\(\s*|\b((?:performance|Date)\.now)\(\)\s*\+\s*|\b(setTimeout)\([^,]*,\s*")
SHELL_BOUND = re.compile(r"(?:-lt|-le|-gt|-ge|<|>)\s*(\d+)")
SHELL_SLEEP = re.compile(r"\bsleep\s+([.\d]+|\$[\w{}]+)")


def scripts(path, source):
    shell = path.endswith(".sh")
    bound = None
    loop = False
    deadline = ""
    for lineno, raw in enumerate(source.splitlines(), 1):
        line = raw.strip()
        if line.startswith(("#", "//")):
            continue
        if shell:
            if re.match(r"(?:while|until|for)\s", line):
                loop, bound = True, None
            if line.startswith("done"):
                loop, bound = False, None
            if loop and (test := SHELL_BOUND.search(line)):
                bound = (lineno, line, int(test[1]))
            for match in SHELL_SLEEP.finditer(line):
                step = float(match[1]) if NUM.fullmatch(match[1]) else None
                outer = "unbounded loop" if loop else ""
                if bound and step is not None:
                    start, text, count = bound
                    yield Site(path, start, "", text, count * step, "s", "rounds",
                               source="shell", expression=f"{count} * {step}")
                    outer = f"rounds at {start}"
                yield Site(path, lineno, "", line, step, "s", "sleep", outer, "shell", match[1])
            continue
        if line.startswith("}"):
            deadline = ""
        for match in JS_WAIT.finditer(line):
            name = next(group for group in match.groups() if group)
            literal = NUM.match(line, match.end())
            value = float(literal[0]) if literal else None
            if name.endswith(".now"):
                name = "deadline"
                deadline = f"deadline at {lineno}"
            elif name in ("setTimeout", "delay", "waitForTimeout"):
                name = "sleep"
            yield Site(path, lineno, "", line, value, "ms", name,
                       deadline if name == "sleep" else "", "script", line[match.end():])


def scan(path, source):
    if not path.endswith(".py"):
        return list(scripts(path, source))
    rows = []
    visitor = PythonSites(path, rows)
    visitor.lines = source.splitlines()
    visitor.visit(parse(source))
    return rows


def inventory(root, files=None):
    for path in paths(root) if files is None else files:
        yield from scan(path, (root / path).read_text(encoding="utf-8"))


def findings(rows, exceptions):
    """Consume one exception per site, rejecting surplus and stale counts."""
    allowed = Counter()
    for item in exceptions:
        key = tuple(item[field] for field in ("file", "function", "call", "value", "unit"))
        count = item["count"]
        if (item["class"] not in {"B", "D", "E", "F"} or not item["reason"].strip()
                or len(item["reason"].splitlines()) != 1 or type(count) is not int or count < 1
                or key in allowed):
            raise ValueError(f"invalid wait exception: {item!r}")
        allowed[key] = count
    for row in rows:
        key = row.key()
        if allowed[key] > 0:
            allowed[key] -= 1
            continue
        if row.kind == "sleep":
            if row.outer and row.outer not in ("unbounded loop", "dynamic deadline"):
                continue
        elif not row.short:
            continue
        yield f"{row.file}:{row.line} {row.function} {row.call} ({row.value} {row.unit})"
    for key, count in allowed.items():
        if count:
            yield f"stale wait exception: {key!r} ({count} unmatched)"

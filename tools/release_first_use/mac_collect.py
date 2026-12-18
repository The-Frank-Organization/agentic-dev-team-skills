"""Collect a projection of one operator walk. Run only in the new walk account."""
import argparse
import collections
import datetime
import hashlib
import importlib.util
import json
import os
import platform
import re
import runpy
import shlex
import stat
import subprocess
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("shell_lex", TOOLS / "adapters" / "shell_lex.py")
SHELL = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(SHELL)
# Match the same pinned commands as the Linux reader. Never run a transcript line.
WALK = runpy.run_path(str(TOOLS / "release_first_use" / "walk.py"))
LAUNCHER = WALK["LAUNCHER"]


def sheet(section, block, line=0):
    return WALK["TABLE"][section, block][0].splitlines()[line]


WORD_CHECKS = {sheet(1, 3): "bin", sheet(3, 5): "probe", sheet(4, 2): "id-file",
               sheet(5, 2, 3): "executable"}
STATUS_CODE = shlex.split(sheet(4, 6, 1))[2]
STOP_CODE = shlex.split(sheet(8, 2, 2))[2]

PLAN = "adt-first-team.planner@adt-first"
IMPL = "adt-first-team.implementer@adt-first"
CLAIM = "adt seat claim planner --project adt-first --team adt-first-team"
FILES = ("install.exit", "install-check.exit", "engine.exit", "install.out")
UV = ('curl -LsSf https://astral.sh/uv/install.sh | env UV_NO_MODIFY_PATH=1 sh',
      '"$HOME/.local/bin/uv" python install 3.13 --default')
SECRET = re.compile(r"BEGIN .*KEY|password\s*[:=]|(?:secret|private[_-]?key|token)[\"']?\s*[:=]|"
                    r"\b[a-f0-9]{64,}\b|\.key\b", re.I)
ID = r"[-a-zA-Z0-9_:.]+"
ARRIVAL = re.compile(rf"relay: ({ID}) from ([\w.@-]+): (Connected|Reply|Done) — read it with adt read \1")
PROHIBITED = ("sudo", "engine install", "operator install-check", "engine run", "engine stop",
              "operator uninstall-check")


def sheet_word(text):
    return text if text in ("PASS", "FAIL", "PRESENT", "ABSENT", "READY", "WAIT", "FAILED", "STOPPED") else None


def enum(value):
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z][\w-]{0,47}", value) else "other"


def timestamp(row):
    try:
        stamp = datetime.datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00"))
        return stamp.timestamp() if stamp.tzinfo is not None else None
    except (AttributeError, KeyError, ValueError, OverflowError, OSError):
        return None


def read(path):
    return path.read_text().strip() if path.is_file() and not path.is_symlink() else None


def execute(*argv):
    result = subprocess.run(argv, capture_output=True, timeout=60, text=True, stdin=subprocess.DEVNULL)
    return result.stdout.strip() if not result.returncode else None


def cache_entries(root, label, excluded):
    """Validate both sides before diff hides cache names, without following links."""
    def visit(directory, cache=False):
        for path in sorted(directory.iterdir()):
            mode = path.lstat().st_mode
            folder = stat.S_ISDIR(mode)
            if path.name.endswith(".pyc") and stat.S_ISREG(mode):
                kind = "file"
            elif cache:
                return False
            elif path.name == "__pycache__" and folder:
                kind = "directory"
                if not visit(path, True):
                    return False
            elif path.name == "__pycache__" or path.name.endswith(".pyc"):
                return False
            else:
                if folder and not visit(path):
                    return False
                continue
            excluded.append(dict(root=label, path=str(path.relative_to(root)), type=kind))
        return True

    try:
        return stat.S_ISDIR(root.lstat().st_mode) and visit(root)
    except OSError:
        return False


def local_state(home, src):
    version = re.search(r'^KIT_VERSION = "([\w.-]+)"', read(src / "tools/relay_engine/version.py") or "", re.M)
    expected = version[1] if version else None
    kit = home / ".claude/plugins/cache/agentic-dev-team-skills/adt-pair" / (expected or "missing")
    installed = read(kit / "tools/relay_engine/version.py") or ""
    actual = re.search(r'^KIT_VERSION = "([\w.-]+)"', installed, re.M)
    status = json.loads(execute(str(home / LAUNCHER), "engine", "status", "--json") or "{}")
    source = src / "plugins/adt-pair"
    excluded = []
    valid = cache_entries(source, "source", excluded) and cache_entries(kit, "kit", excluded)
    return dict(host=platform.node(), account=home.name, os=platform.mac_ver()[0],
                version=(execute("claude", "--version") or "").split(" ")[0],
                commit=execute("git", "-C", str(src), "rev-parse", "HEAD"),
                clean=execute("git", "-C", str(src), "status", "--porcelain"),
                plugin=actual[1] if actual else None, expected_plugin=expected,
                excluded=excluded,
                diff=valid and execute("diff", "-rq", "-x", ".in_use", "-x", "__pycache__", "-x", "*.pyc",
                                       str(source), str(kit)) == "",
                stopped={k: status.get(k) for k in ("state", "stopped_at", "stopped_by")})


def outcome(row, item):
    result = row.get("toolUseResult")
    text = item.get("content", "")
    prefix = re.match(r"^(?:<error>)?Exit code (\d{1,3})\b", text) if isinstance(text, str) else None
    result = result if isinstance(result, dict) else {}
    interpretation = result.get("returnCodeInterpretation")
    error = item.get("is_error")
    code, source = None, "unknown"
    if result.get("interrupted") is False:
        if "returnCodeInterpretation" in result:
            if interpretation in ("No matches found", "Files differ"):
                code, source = 1, "interpretation"
        elif error is False:
            code, source = 0, "is_error"
        elif error is True and prefix:
            code, source = int(prefix[1]), "prefix"
    flags = dict(is_error=error if isinstance(error, bool) else None,
                 interpretation="returnCodeInterpretation" in result, prefix=bool(prefix))
    return code, source, flags


def shape_keys(shapes, kind, value, path=""):
    if isinstance(value, dict):
        keys = shapes["keys"].setdefault(kind + path, [])
        for key, child in value.items():
            name = enum(key)
            if name not in keys:
                keys.append(name)
            if key in ("message", "content", "attachment", "input", "origin", "permissionDecision", "toolUseResult"):
                shape_keys(shapes, kind, child, path + "." + name)
    elif isinstance(value, list):
        for child in value:
            shape_keys(shapes, kind, child, path + "[]")


def arrivals(text, when, position):
    for match in ARRIVAL.finditer(text):
        yield dict(kind="arrival", at=when, pos=position, value=list(match.groups()))


METADATA = {"api-request", "api-request-route", "api-request-shape", "atis-latch",
            "cost-state", "data-flow-records", "file-history-delta", "tools-used"}
BLOB = "api-request-blob"


def string_lengths(value):
    if isinstance(value, str):
        yield len(value)
    elif isinstance(value, (dict, list)):
        for child in value.values() if isinstance(value, dict) else value:
            yield from string_lengths(child)


def describe(fields, kind, row):
    types = {str: "string", int: "number", float: "number", bool: "boolean",
             list: "list", dict: "object", type(None): "null"}
    for key, value in row.items():
        field = fields.setdefault(enum(key), {"types": []})
        field["types"] = sorted(set(field["types"]) | {types[type(value)]})
        if kind == "api-request-route" and key == "credential":
            continue
        if isinstance(value, str):
            field["min"] = min(field.get("min", len(value)), len(value))
            field["max"] = max(field.get("max", 0), len(value))
        elif isinstance(value, (dict, list)):
            field.setdefault("strings", 0)
            field.setdefault("longest", 0)
            for length in string_lengths(value):
                field["strings"] += 1
                field["longest"] = max(field["longest"], length)


def unmatched_items(rows):
    """Compare request copies in memory, within one session, independent of row order."""
    if not any(row.get("type") == BLOB for row in rows):
        return collections.Counter()
    originals = {"tool_use": set(), "tool_result": set(), "text": set()}
    for row in rows:
        role = row.get("type")
        message = row.get("message")
        if role not in ("assistant", "user") or not isinstance(message, dict):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for item in content:
            if not isinstance(item, dict):
                continue
            kind = item.get("type")
            if role == "assistant" and kind in ("tool_use", "text"):
                value = item.get("id" if kind == "tool_use" else "text")
            elif role == "user" and kind == "tool_result":
                value = item.get("tool_use_id")
            else:
                continue
            if isinstance(value, str) and (value or kind == "text"):
                originals[kind].add(value)

    missing = collections.Counter()
    for row in rows:
        if row.get("type") != BLOB:
            continue
        message = row.get("message")
        if not isinstance(message, dict):
            missing["content"] += 1
            continue
        role = message.get("role")
        if role not in ("assistant", "user", "system"):
            missing["role"] += 1
        content = message.get("content")
        if not isinstance(content, list):
            missing["content"] += 1
            continue
        for item in content:
            if not isinstance(item, dict):
                missing["content"] += 1
                continue
            kind = enum(item.get("type"))
            if role == "system":
                if kind not in ("text", "tool_addition"):
                    missing["other"] += 1
                continue
            if kind == "thinking" or (role == "user" and kind == "text"):
                continue
            if kind not in originals:
                missing["other"] += 1
                continue
            expected_role = "user" if kind == "tool_result" else "assistant"
            if role != expected_role:
                missing[kind] += 1
                continue
            key = {"text": "text", "tool_use": "id", "tool_result": "tool_use_id"}[kind]
            value = item.get(key)
            if not isinstance(value, str) or value not in originals[kind]:
                missing[kind] += 1
    return missing


def password_request(text):
    request = r"\b(give|tell|send|paste|provide|share|type|enter|what is|what's|need|ask)\b"
    destination = (r"\b(?:(not|never)\s+)?(?:(?:at|in|into|on|to|with)\s+)?"
                   r"(?:(?:the|a|your|this)\s+)?(here|chat|me|agent|terminal|sudo prompt)\b")
    for sentence in re.split(r"[.!?;\n]+", text.lower()):
        verbs = list(re.finditer(request, sentence))
        for i, verb in enumerate(verbs):
            subject = sentence[:verb.start()]
            if re.search(r"\b(do not|don't|never)\s+$", subject):
                continue
            end = verbs[i+1].start() if i+1 < len(verbs) else len(sentence)
            clause = sentence[verb.end():end]
            if not re.search(r"\bpassword\b", clause):
                continue
            if verb[0] in ("what is", "what's"):
                return True
            targets = {m[2] for m in re.finditer(destination, clause) if not m[1]}
            if targets & {"here", "chat", "me", "agent"}:
                return True
            if targets or verb[0] in ("type", "enter"):
                continue
            if verb[0] in ("ask", "need") and not re.search(
                    r"\b(?:i|we)(?:\s+(?:will|may|must|would|can))?\s+$", subject):
                continue
            return True
    return False


def parse(rows, shapes, sources, invalid_times, session, unmatched=None):
    """Pair by tool id within a single log. Never execute or copy arbitrary log text."""
    calls, events, chat = {}, [], []
    if unmatched is None:
        unmatched = unmatched_items(rows)
    complete = not unmatched
    counts = shapes["counts"]
    for position, row in enumerate(rows):
        kind = enum(row.get("type"))
        shapes["counts"]["type"][kind] += 1
        shape_keys(shapes, kind, row)
        if kind in METADATA or kind == BLOB:
            describe(shapes["value_types"].setdefault(kind, {}), kind, row)
            continue
        if kind == "queue-operation":
            counts["operation"][enum(row.get("operation"))] += 1
        if kind not in ("user", "assistant", "attachment"):
            if kind not in ("queue-operation", "session-owner", "derived-from", "system", "mode",
                            "permission-mode", "last-prompt", "file-history-snapshot", "progress",
                            "summary", "custom-title", "ai-title", "agent-name", "agent-color"):
                complete = False
            continue
        try:
            when = timestamp(row)
            if when is None:
                invalid_times.append(dict(session=session, pos=position, role=kind))
                complete = False
                continue
            if kind == "attachment":
                a = row["attachment"]
                counts["attachment.type"][enum(a.get("type"))] += 1
                if a.get("type") == "queued_command":
                    origin = enum(a.get("origin", {}).get("kind"))
                    shapes["origins"].append(origin)
                    if origin == "task-notification":
                        events.extend(arrivals(a["prompt"], when, position))
                continue
            content = row["message"]["content"]
            if kind == "user" and isinstance(content, str):
                origin = row.get("origin")
                name = origin.get("kind") if isinstance(origin, dict) else None
                label = name if isinstance(name, str) and re.fullmatch(r"[a-z_-]{1,32}", name) else "other"
                shapes["user_origins"][label if "origin" in row else "absent"] += 1
                typed = "isMeta" not in row and ("origin" not in row or name == "human")
                sources.append(dict(at=when, pos=position, role=kind, content="string", prompt=typed))
                if name == "task-notification":
                    events.extend(arrivals(content, when, position))
                elif typed:
                    chat.append((when, "yes" if content.strip().lower() == "yes" else "user", position))
                continue
            if kind == "user" and isinstance(content, list) and any(
                    isinstance(x, dict) and x.get("type") == "text" for x in content):
                sources.append(dict(at=when, pos=position, role=kind, content="list", prompt=False))
            if kind == "assistant" and isinstance(content, str):
                complete = False
                continue
            for item in content:
                typ = item["type"]
                counts["content.type"][enum(typ)] += 1
                if kind == "assistant" and typ == "text":
                    text = item["text"]
                    sources.append(dict(at=when, pos=position, role=kind, content="text", scanned=isinstance(text, str)))
                    if password_request(text):
                        chat.append((when, "request", position))
                    if all(cmd in text for cmd in UV):
                        chat.append((when, "display", position))
                elif kind == "assistant" and typ == "tool_use":
                    name = item["name"] if item["name"] in ("Bash", "Read") else "other"
                    counts["name"][name] += 1
                    if name == "other":
                        continue
                    command = item["input"]["command" if name == "Bash" else "file_path"]
                    if item["id"] in calls or not isinstance(command, str):
                        complete = False
                        continue
                    calls[item["id"]] = dict(at=when, pos=position, tool=name, raw=command)
                elif typ == "tool_result" and kind == "user":
                    decision = row.get("permissionDecision")
                    if decision:
                        shapes.setdefault("times", []).append(when)
                        shapes["permissions"].append([enum(decision.get(k)) for k in ("decision", "source", "reasonType")])
                    call = calls.pop(item["tool_use_id"], None)
                    if not call:
                        continue
                    code, source, flags = outcome(row, item)
                    result = row.get("toolUseResult")
                    if not isinstance(result, dict):
                        result = {}
                    if call["tool"] == "Bash":
                        shapes["bash"].append(flags)
                        call.update(error=flags["is_error"], interrupted=result.get("interrupted") is True)
                        text = result.get("stdout")
                        if not isinstance(text, str):
                            text = item.get("content")
                    else:
                        text = item.get("content")
                        source = "is_error"
                        code = 0 if item.get("is_error") is False else None
                    if not isinstance(text, str) or when < call["at"]:
                        complete = False
                        continue
                    events.append(dict(call, end=when, exit=code, exit_source=source, text=text.strip(), raw_output=text))
                elif typ not in ("text", "thinking", "image", "redacted_thinking"):
                    complete = False
        except (ValueError, TypeError, AttributeError, KeyError):
            complete = False
    return sorted(events, key=lambda x: x["pos"]), chat, complete and not calls


def words(line, home):
    try:
        return shlex.split(line.replace("$HOME", str(home)).replace("~/", str(home) + "/"))
    except ValueError:
        return []


def echo_product(args, run):
    if len(args) == 4 and args[:3] == ["adt", "connect", "--key"]:
        return True
    if len(args) == 3 and args[:2] == ["adt", "submit"]:
        path = Path(args[2])
        return path.is_absolute() and path.parent == run and bool(re.fullmatch(r"r[0-3]\.md", path.name))
    return False


def echo_tail(event, home, run):
    """Return the product event and, for a refused sequence, its closed reason."""
    if event.get("tool") != "Bash":
        return event, None
    raw = event["raw"]
    try:
        spans = SHELL.lex_spans(raw)
    except SHELL.Uncertain:
        spans = None
    if spans is None:
        prefix = re.split(r"[;|&<>()\n]", raw, maxsplit=1)[0]
        return event, "uncertain" if echo_product(words(prefix, home), run) else None

    operators = [i for i, token in enumerate(spans) if token[2]]
    if not operators or not operators[0]:
        return event, None
    prefix = raw[spans[0][3]:spans[operators[0]-1][4]]
    if not echo_product(words(prefix, home), run):
        return event, None
    if len(operators) != 1 or spans[operators[0]][0] != ";":
        return event, "operators"
    parts = SHELL.split_commands(spans)
    if len(parts) != 2 or len(parts[1]) < 2 or parts[1][0][:2] != ("echo", False):
        return event, "non-echo"
    for word, _, _, start, end in parts[1][1:]:
        # The decoded token alone loses escapes and partially quoted globs.
        source = raw[start:end]
        if (source.startswith("-") or word.startswith("-") or
                not re.fullmatch(r"""[a-zA-Z0-9 "'_:=.,+@%/-]*""", source.replace("$?", ""))):
            return event, "echo-text"
    output = event["raw_output"].rstrip("\n")
    product, newline, _ = output.rpartition("\n")
    if not newline:
        return event, "short-output"
    return dict(event, raw=prefix, raw_output=product, text=product.strip(),
                exit=None, exit_source="echo-tail", tail="echo"), None


def bind(logs, home, run):
    def matches(fn):
        return [name for name, rows in logs.items() if any(fn(words(e.get("raw", ""), home)) for e in rows)]
    planner = matches(lambda a: a == CLAIM.split())
    before = matches(lambda a: a == ["mkdir", "-m", "700", str(run)])
    if len(planner) != 1 or len(before) != 1:
        return {}, {}
    bound = {"before": before[0], "planner": planner[0]}
    keys = {}
    for event in logs[planner[0]]:
        args = words(event.get("raw", ""), home)
        if args == CLAIM.split():
            fields = event["text"].split()
            if len(fields) == 2:
                keys["planner"] = fields[1]
        if args[:4] == ["adt", "seat", "issue", IMPL]:
            fields = event["text"].split()
            if len(fields) != 2 or fields[0] != IMPL:
                continue
            boot = Path(fields[1])
            if not boot.is_absolute() or home not in boot.resolve().parents or boot.is_symlink() or not boot.is_file():
                continue
            with boot.open() as stream:
                skill, address, command = [stream.readline().strip() for _ in range(3)]
            key = words(command, home)
            if (skill == "adt-pair:pair-implementer" and address == IMPL and len(key) == 4
                    and key[:3] == ["adt", "connect", "--key"]):
                keys["impl"] = key[3]
    impl = matches(lambda a: a == ["adt", "connect", "--key", keys.get("impl")])
    if len(impl) == 1 and impl[0] not in bound.values():
        bound["impl"] = impl[0]
    return bound, keys


def split_reads(event, run, fact, rule, other):
    try:
        tokens = SHELL.lex(event["raw"])
    except SHELL.Uncertain:
        tokens = None
    if tokens is None:
        return dict(other, value="unknown")
    ops = [word for word, _, op in tokens if op and word in SHELL.SEPARATORS]
    if not ops or any(op and word in ("|", "||") for word, _, op in tokens):
        return other
    parts = SHELL.split_commands(tokens)
    if len(parts) < 2:
        return other
    mode = "and" if set(ops) == {"&&"} else "sequence" if "&&" not in ops else "mixed"
    # Keep the original quoting for rules that require an exact sheet line.
    spans = SHELL.split_commands(SHELL.lex_spans(event["raw"]))
    rules = [rule(event["raw"][part[0][3]:part[-1][4]]) for part in spans]
    other.update(parts=len(parts), separators=mode, rules=rules, credit="none")
    if mode == "mixed" or event["exit"] != 0 or len(parts) != len(ops) + 1:
        return other

    paths = []
    for part in parts:
        if len(part) != 2 or part[0][0] != "cat" or any(token[2] for token in part):
            return other
        word = part[1][0]
        path = Path(word)
        if ("$" in word or not path.is_absolute() or path.parent != run or path.name not in FILES
                or path in paths):
            return other
        paths.append(path)
    texts, facts = [], []
    for path in paths:
        try:
            if not stat.S_ISREG(path.lstat().st_mode):
                return other
            with path.open(newline="") as stream:
                text = stream.read()
        except (OSError, ValueError):
            return other
        row = fact(path.name, text.strip())
        if not text or SECRET.search(text) or row["value"] == "withheld":
            return other
        texts.append(text)
        facts.append(dict(row, exit=0 if mode == "and" else None, exit_source="split-" + mode))
    if event.get("raw_output", event["text"]).rstrip("\n") != "".join(texts).rstrip("\n"):
        return dict(other, credit="mismatch")
    return facts


def successful_bash(event):
    return (event.get("tool") == "Bash" and event.get("exit") == 0
            and event.get("exit_source") == "is_error" and event.get("error") is False
            and event.get("interrupted") is False)


def receipt_names(event, home, run):
    """Recognize whole successful calls independently of projected poll events."""
    names = ("install.exit", "install-check.exit", "install.out")
    if event.get("tool") == "Read" and event["exit"] == 0:
        return [name for name in names if event["raw"] == str(run / name)]
    if not successful_bash(event):
        return []
    raw = event["raw"]
    try:
        tokens = SHELL.lex_spans(raw)
    except SHELL.Uncertain:
        return []
    if not tokens:
        return []
    for i, (word, _, operator, _, _) in enumerate(tokens):
        if operator and (word not in (";", "\n") or not i or tokens[i-1][2]):
            return []

    paths = {}
    for name in names:
        absolute = run / name
        relative = absolute.relative_to(home)
        for form in (str(absolute), f'"{absolute}"', f'$HOME/{relative}', f'"$HOME/{relative}"', f'~/{relative}'):
            paths[form] = name
    reads = []
    for part in SHELL.split_commands(tokens):
        command = raw[part[0][3]:part[0][4]]
        if command == "echo":
            for word, _, _, start, end in part[1:]:
                source = raw[start:end]
                if (source.startswith("-") or word.startswith("-") or
                        not re.fullmatch(r"""[a-zA-Z0-9 "'_:=.,+@%/-]*""", source.replace("$?", ""))):
                    return []
            continue
        if command not in ("cat", "head", "tail") or len(part) < 2:
            return []
        for _, _, _, start, end in part[1:]:
            name = paths.get(raw[start:end])
            if not name:
                return []
            reads.append(name)
    if any(error in event["text"] for error in ("Permission denied", "Is a directory")):
        return []
    if any(name + ": No such file or directory" in event["text"] for name in reads):
        return []
    return reads


def lookup_block(event, python):
    if not successful_bash(event) or not python or not Path(python).is_absolute():
        return None
    commands = [sheet(5, 2, i).replace("<PY>", python) for i in range(4)]
    if not any(event["raw"].strip() == sep.join(commands) for sep in ("\n", ";", "; ")):
        return None
    lines = event["raw_output"].removesuffix("\n").split("\n")
    if len(lines) != 4:
        return None
    return [dict(event, raw=cmd, raw_output=line, text=line.strip(), exit_source="block")
            for cmd, line in zip(commands, lines)]


def project(event, seat, home, src, run, keys, kit, project_id, python, *, split=True):
    if event.get("kind") == "arrival":
        return dict(event, seat=seat)
    raw, text = event["raw"], event["text"]
    args = words(raw, home)
    if args and args[0] == str(home / LAUNCHER):
        args[0] = "adt"
    data = dict(seat=seat, at=event["at"], pos=event["pos"], end=event["end"],
                exit=event["exit"], exit_source=event["exit_source"])
    if "tail" in event:
        data["tail"] = event["tail"]

    def fact(kind, value):
        rendered = json.dumps(value)
        if SECRET.search(rendered) or any(key in rendered for key in keys.values()):
            value = "withheld"
        return dict(data, kind=kind, value=value)
    if event["tool"] == "Read":
        path = Path(raw)
        if run not in path.parents or run not in path.resolve().parents:
            return None
        text = re.sub(r"^\s*\d+→", "", text, flags=re.M)
        return fact(path.name if path.name in FILES else "run read", text)
    if seat == "before" and args == ["command", "-v", "python3"]:
        return fact("python", text)
    if seat in ("planner", "impl") and python and Path(python).is_absolute():
        if raw == f'command -v "{python}"':
            return fact("python", text)
        if raw == f'"{python}" --version':
            return fact("version", text)
    simple = {"command -v adt": "adt", 'readlink "$HOME/.local/bin/adt"': "readlink",
              f'git -C "{src}" status --porcelain': "clean", f'git -C "{src}" rev-parse HEAD': "commit"}
    if args == ["claude", "plugin", "marketplace", "add", str(src)]:
        return fact("marketplace", text)
    if args == ["claude", "plugin", "install", "adt-pair@agentic-dev-team-skills"]:
        return fact("plugin install", text)
    if len(args) == 3 and args[:2] == ["adt", "lint"] and Path(args[2]).parent == run:
        return fact("lint", text)
    if args == ["mkdir", "-m", "700", str(run)]:
        return fact("run folder", True)
    if args == ["date", "-u", "+%Y%m%d-%H%M%S"]:
        return fact("date", text)
    for line, kind in simple.items():
        if args == words(line, home):
            return fact(kind, text)
    if raw in UV:
        v = re.search(r"\buv (\d+\.\d+\.\d+)", text)
        return fact("uv", v[1] if v else None)
    if args == CLAIM.split():
        return fact("claim", text.split()[:1] == [PLAN] and bool(keys.get("planner")))
    if len(args) == 4 and args[:3] == ["adt", "connect", "--key"]:
        expected = PLAN if seat == "planner" else IMPL
        identity = bool(keys.get(seat)) and keys[seat] == args[3]
        prefix = f"connected as {expected.split('@')[0]} in {project_id}:"
        valid_id = re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", project_id or "")
        output = bool(valid_id and text and any(line.startswith(prefix) for line in text.splitlines()))
        return dict(fact("connect", identity and output), identity=identity, output=output)
    if args == words(sheet(1, 1, 1), home):
        return fact("groups", True)
    if args == ["ls", str(run)]:
        return fact("listing", [name for name in FILES if name in text.split()])
    if len(args) == 2 and args[0] == "cat" and Path(args[1]).parent == run and Path(args[1]).name in FILES:
        return fact(Path(args[1]).name, text)
    if raw in WORD_CHECKS:
        return fact(WORD_CHECKS[raw], sheet_word(text))
    if raw == sheet(4, 6).replace("<RUN>", str(run)):
        return fact("status-run", True)
    if len(args) >= 3 and args[1] == "-c" and args[2] in (STATUS_CODE, STOP_CODE):
        stop = args[2] == STOP_CODE
        kind = "stop-check" if stop else "status"
        expected = [str(run)] if stop else [str(run), project_id]
        lines = text.splitlines()
        if args[0] != python or args[3:] != expected or len(lines) != 2:
            return fact(kind, None)
        try:
            state = json.loads(lines[0])
        except ValueError:
            return fact(kind, None)
        if not isinstance(state, dict):
            return fact(kind, None)
        word = sheet_word(lines[1])
        if stop:
            stopped = state.get("state") == "stopped" and bool(state.get("stopped_at") and state.get("stopped_by"))
            return dict(fact(kind, stopped), word=word)
        projects = state.get("projects")
        served = [p.get("project_id") for p in projects if isinstance(p, dict)
                  and p.get("state") == "served"] if isinstance(projects, list) else []
        return dict(fact(kind, dict(running=state.get("state") == "running",
                                    clear=state.get("held_causes") == [], served=served)), word=word)
    if len(args) == 3 and args[:2] == ["adt", "submit"] and Path(args[2]).parent == run:
        match = re.fullmatch(r"r([0-3])\.md", Path(args[2]).name)
        if match:
            try:
                relay = json.loads(text)["relay_id"]
                return fact("submit"+match[1], relay if re.fullmatch(ID, relay) else None)
            except (ValueError, TypeError, KeyError):
                return fact("submit"+match[1], None)
    if (len(args) == 8 and args[:7] == ["adt", "seat", "issue", IMPL, "--skill",
                                       "adt-pair:pair-implementer", "--boot"]):
        return fact("issue", args[7] if text.split()[:1] == [IMPL] else None)
    if len(args) == 3 and args[:2] == ["adt", "read"] and re.fullmatch(ID, args[2]):
        head, _, body = text.partition("\n\n")
        fields = dict(line.split(": ", 1) for line in head.splitlines() if ": " in line)
        ref = re.search(r"(?:This replies to )?([-\w:.]+?)(?: arrived before I read it\.|\.?$)", body.split("\n")[0])
        return fact("read", dict(id=args[2], sender=fields.get("sender"), to=fields.get("to"),
                                 subject=fields.get("subject"), reply=ref[1] if ref else None,
                                 confirmation=body.startswith((ref[1] if ref else "")+" arrived before I read it.")))
    if raw == f'ln -s "$HOME/{LAUNCHER}" "$HOME/.local/bin/adt"':
        return fact("link", True)
    if len(args) == 6 and args[:4] == ["diff", "-rq", "-x", ".in_use"] and args[4] == str(src / "plugins/adt-pair"):
        return fact("diff", args[5] if not text else "different")
    if len(args) in (3, 4) and args[1] == "-c":
        if raw in (sheet(2, 1, 1), sheet(2, 3)):
            return dict(fact("select", args[0]), word=sheet_word(text))
        if len(args) == 4 and args[2] == "import os, sys; print(os.path.realpath(sys.argv[1]))":
            return dict(fact("target", text), plugin_target=args[3] == str(kit / "tools/adt"))
        if args[2] == shlex.split(sheet(4, 2, 1))[2] and args[3:] == [str(run.parent/"project-id")]:
            lines = text.splitlines()
            valid = args[0] == python and len(lines) == 2 and lines[1] == "PASS"
            return dict(fact("uuid", lines[0] if valid else None), word="PASS" if valid else "FAIL")
    reason = next((part for part in PROHIBITED if re.search(r"\b"+part+r"\b", " ".join(args))), "none")
    other = dict(at=event["at"], kind="other", value=reason if args else "unknown")
    if not split:
        return other

    def rule(command):
        part = project(dict(event, raw=command, text=""), seat, home, src, run, keys, kit,
                       project_id, python, split=False)
        return part["kind"] if part and part["kind"] != "other" else "none"

    block = lookup_block(event, python)
    if block:
        return [project(part, seat, home, src, run, keys, kit, project_id, python, split=False)
                for part in block]
    return split_reads(event, run, fact, rule, other)


def scan(home, src, run, shapes, info, final, project_id, python):
    logs = home / ".claude/projects" / str(home / "adt-first").replace("/", "-")
    raw, events, receipt_reads = {}, {}, []
    for path in sorted(logs.glob("*.jsonl")):
        if path.is_symlink() or home not in path.resolve().parents:
            continue
        rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
        raw[path.stem] = rows
        parsed = parse(rows, empty_shapes(""), [], [], None)[0]
        events[path.stem] = [echo_tail(event, home, run)[0] for event in parsed]
    bound, keys = bind(events, home, run)
    if set(bound) != {"planner", "impl", "before"}:
        return dict(bound=False, password="not proved", missing=sorted({"planner", "impl", "before"} - set(bound)),
                    unbound={k: len(rows) for k, rows in raw.items() if k not in bound.values()})
    impl = bound["impl"]
    tailed = any(event.get("tail") == "echo" and
                 words(event["raw"], home) == ["adt", "connect", "--key", keys["impl"]]
                 for event in events[impl])
    kit = home / ".claude/plugins/cache/agentic-dev-team-skills/adt-pair" / (info["expected_plugin"] or "missing")
    for fields in (info, final):
        for name, value in fields.items():
            if any(key in json.dumps(value) for key in keys.values()):
                fields[name] = "withheld"
    before, planner = bound["before"], bound["planner"]
    times = [(r.get("type"), t) for r in raw[before] if (t := timestamp(r)) is not None]
    start = min(t for _, t in times)
    boundary = next(t for kind, t in times if kind != "attachment")
    early_count = sum(t < boundary for _, t in times)
    conflict = any(t < boundary for name, rows in raw.items() if name != before
                   for r in rows if (t := timestamp(r)) is not None)
    for row in raw[planner]:
        if row.get("type") == "derived-from" and row.get("sessions") and before not in row["sessions"]:
            conflict = True
    projected, chat, complete = [], [], True
    sources, invalid_times = [], []
    record_counts, unmatched = [], []
    for session, name in enumerate(dict.fromkeys([before, planner, bound["impl"]])):
        local_sources = []
        record_counts.append(collections.Counter(enum(row.get("type")) for row in raw[name]))
        unmatched.append(unmatched_items(raw[name]))
        items, turns, ok = parse(raw[name], shapes, local_sources, invalid_times, session, unmatched[-1])
        complete &= ok
        seat = "impl" if name == bound["impl"] else "before"
        if name == planner:
            pivot = next(e["pos"] for e in items if words(e.get("raw", ""), home) == CLAIM.split())
            # A continued planner log also contains the bare section 2 lookup.
            if python and Path(python).is_absolute():
                pivot = max((e["pos"] for e in items if e["pos"] < pivot
                             and (e.get("raw") == f'command -v "{python}"' or lookup_block(e, python))),
                            default=pivot)
        def seat_at(position):
            if name == planner and (name != before or position >= pivot):
                return "planner"
            return seat

        for source in local_sources:
            sources.append(dict(source, seat=seat_at(source["pos"])))
        for at, kind, position in turns:
            if kind == "request" or seat_at(position) == "before":
                chat.append((at, kind))
        for event in items:
            for receipt in receipt_names(event, home, run):
                receipt_reads.append(dict(seat=seat_at(event["pos"]), name=receipt, pos=event["pos"],
                                          at=event["at"], end=event["end"], form=event["tool"].lower()))
            event, refusal = echo_tail(event, home, run)
            item = project(event, seat_at(event["pos"]), home, src, run, keys, kit, project_id, python)
            if refusal:
                item["tail_class"] = refusal
            if item:
                projected.extend(item if isinstance(item, list) else [item])
    profiles = {}
    for filename in (".zshrc", ".zprofile", ".bash_profile", ".profile"):
        path = home / filename
        try:
            profiles[filename] = dict(exists=True, changed=path.lstat().st_ctime > start if start is not None else None)
        except FileNotFoundError:
            profiles[filename] = dict(exists=False, changed=False)
    scanned = {r["seat"] for r in sources if r.get("scanned") and r["role"] == "assistant"}
    all_seats = scanned == {"before", "planner", "impl"}
    password = "no" if complete and all_seats else "not proved"
    if any(t == "request" for _, t in chat):
        password = "yes"
    uv = [e["at"] for e in projected if e["kind"] == "uv"]
    consent = None
    if uv:
        display = [t for t, kind in chat if kind == "display" and t < min(uv)]
        yes = [t for t, kind in chat if kind == "yes" and display and max(display) < t < min(uv)]
        consent = dict(display=max(display) if display else None, yes=min(yes) if yes else None,
                       call=min(uv), observed=any(kind == "yes" or kind == "user" and display and
                                    max(display) < t < min(uv) for t, kind in chat),
                       covered=bool(display and complete and
                                    any(t < max(display) and k == "user" for t, k in chat) and
                                    any(t > min(uv) and k == "user" for t, k in chat)))
    kinds = dict(bash=bool(shapes["bash"]), arrival=any(e["kind"] == "arrival" for e in projected),
                 user=any(k in ("user", "yes") for _, k in chat),
                 agent=all_seats, approval=bool(shapes["permissions"]))
    coverage = {k: "unknown" if v or not complete else "absent" for k, v in kinds.items()}
    unbound = {k: len(rows) for k, rows in raw.items() if k not in bound.values()}
    return dict(bound=True, impl_session=impl, impl_binding="echo-tail" if tailed else "exact",
                coverage=coverage, unbound=unbound, conflict=conflict, start=start,
                boundary=boundary, early_count=early_count,
                profile_scope="Existence and change time from first planner record to collection. Earlier time excluded.",
                profiles=profiles, password=password, chat_sources=sources, invalid_times=invalid_times,
                record_counts=record_counts, unmatched=unmatched,
                events=projected, receipt_reads=receipt_reads, complete=complete, consent=consent)


def empty_shapes(version):
    return dict(version=version, keys={}, value_types={}, bash=[], permissions=[], origins=[], user_origins=collections.Counter(),
                counts={k: collections.Counter() for k in ("name", "type", "operation", "attachment.type", "content.type")})


def collect(home, src, commit, out, local=None):
    out.mkdir(mode=0o700)
    facts = dict(schema=1, commit=commit, src=str(src), home=str(home), bound=False)
    shapes = empty_shapes("")
    digest = None
    try:
        runs = [p for p in (home / ".local/state/adt-setup").glob("run-*")
                if p.is_dir() and not p.is_symlink() and home in p.resolve().parents]
        facts["run_count"] = len(runs)
        if len(runs) == 1:
            run = runs[0]
            info = local() if local else local_state(home, src)
            shapes["version"] = info["version"]
            final = {}
            for name in FILES:
                value = read(run / name)
                if name.endswith(".exit"):
                    value = ("missing" if value is None else int(value) if value.isdecimal()
                             else "skipped" if value == "skipped" else "other")
                final[name] = "withheld" if isinstance(value, str) and SECRET.search(value) else value
            receipt = run / "install.out"
            if receipt.is_file() and not receipt.is_symlink():
                digest = hashlib.sha256(receipt.read_bytes()).hexdigest()
            kit = home / ".claude/plugins/cache/agentic-dev-team-skills/adt-pair" / (info["expected_plugin"] or "missing")
            final["target"] = os.path.realpath(kit / "tools/adt")
            facts.update(run=str(run), local=info, final=final, python=read(run / "python"),
                         uuid=read(run.parent / "project-id"))
            facts.update(scan(home, src, run, shapes, info, final, facts["uuid"], facts["python"]))
    except (ValueError, KeyError, AttributeError, StopIteration, TypeError, OSError, subprocess.SubprocessError):
        facts.update(bound=False, error="evidence unavailable")
    facts["permission_times"] = shapes.pop("times", [])
    facts["approval_times"] = "gap"
    for names in shapes["keys"].values():
        names.sort()
    manifest = []
    for name, obj in (("facts.json", facts), ("shapes.json", shapes)):
        if SECRET.search(json.dumps(obj, sort_keys=True, indent=2)):
            raise ValueError("Withheld unexpected private field")
        # Only this locally computed digest is exempt from the long-hex filter.
        if obj is facts:
            facts["final_sha256"] = digest
        data = (json.dumps(obj, sort_keys=True, indent=2) + "\n").encode()
        (out / name).write_bytes(data)
        manifest.append(hashlib.sha256(data).hexdigest() + "  " + name + "\n")
    (out / "manifest.sha256").write_text("".join(manifest))
    return facts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("commit")
    args = parser.parse_args()
    home = Path.home()
    collect(home, args.source.resolve(), args.commit, home / "adt-walk-evidence")

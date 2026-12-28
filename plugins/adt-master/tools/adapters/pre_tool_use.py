"""Host PreToolUse policy. The entry path does not load the service or CLI."""

from collections.abc import Mapping
import argparse
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import stat
import sys
import time
import tomllib

from relay_engine import account_layout, account_paths, approval_seal, errors, guardrail, lifecycle_paths, strings

from . import authority_hooks as auth
from . import window
from .host_detect import hook_host


_HOSTS = ("claude-code", "codex")
RETURNING_CHAT_PASS = {"claude-code": False, "codex": False}
_KIT_TIERS = frozenset(("adt-master", "adt-orchestrator", "adt-pair"))
_INCLUDE_KEYS = r"^include(if\..*)?\.path$"
_TEXT_LIMIT = 1024 * 1024
# The installed stub format is a file contract. Do not import the installer
# (it loads engine services) just to recognize the two on-disk markers.
_STUBS = ("reference-transaction", "pre-push")
_STUB_MARKER = "# adt-kit-hook "


def _home_path(value, home):
    return str(home / value[2:]) if value.startswith("~/") else value


def _read_text(path, limit=_TEXT_LIMIT):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return None
            raw = handle.read(limit + 1)
        return raw.decode("utf-8") if len(raw) <= limit else None
    except (OSError, UnicodeError):
        return None


def _git(cwd, environ, deadline, *args):
    if not cwd:
        return None
    reply = auth._run(["git", *args], deadline, auth.PROBE_MAX_S, cwd=cwd, environ=environ)
    return reply.stdout.decode("utf-8", "surrogateescape").rstrip("\n") if reply.status == 0 else None


def _push_may_remap(cwd, environ, deadline):
    """Read the effective push configuration once within the hook deadline."""
    if not cwd or not os.path.isabs(cwd) or any(guardrail.GIT_PUSH_CONFIG_OVERRIDE.fullmatch(key) for key in environ):
        return True
    reply = auth._run(
        ["git", "config", "--null", "--get-regexp", r"^(remote\..*\.push|push\.default)$"],
        deadline, auth.PROBE_MAX_S, cwd=cwd, environ=environ,
    )
    if reply.status == 1 and not reply.stdout:
        # Git uses 1 for a successful lookup with no matching entries.
        return False
    if reply.status != 0 or not reply.stdout.endswith(b"\0"):
        return True
    push_default = b""
    for entry in reply.stdout[:-1].split(b"\0"):
        key, _, value = entry.partition(b"\n")
        if key != b"push.default":
            # The query otherwise returns only remote.*.push entries.
            return True
        push_default = value.lower()
    return push_default in (b"upstream", b"tracking")


def _absolute(path, cwd):
    return os.path.realpath(os.path.join(cwd, path))


def _include_closure(paths, cwd, environ, deadline, home):
    seen = {}

    def visit(path, depth):
        absolute = os.path.abspath(path)
        resolved = os.path.realpath(absolute)
        if absolute in seen or not deadline.left():
            return
        seen[absolute] = resolved
        if depth == 10 or not os.path.isfile(absolute):
            return
        includes = _git(cwd, environ, deadline, "config", "--null", "--file", absolute,
                        "--get-regexp", _INCLUDE_KEYS)
        for record in (includes or "").split("\0"):
            _, separator, value = record.partition("\n")
            if separator and value:
                visit(os.path.join(os.path.dirname(absolute), _home_path(value, home)), depth + 1)

    for path in paths:
        visit(path, 0)
    return tuple(dict.fromkeys(seen.values()))


def _dict_text(raw, *, toml=False):
    try:
        value = tomllib.loads(raw) if toml else json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _kit_hook_paths(claude_dir, codex_dir, codex_paths, *, claude, codex, deadline):
    paths = []
    if claude and deadline.left():
        raw = _read_text(claude_dir / "plugins/installed_plugins.json")
        installed = _dict_text(raw).get("plugins")
        if isinstance(installed, dict):
            for key, installs in installed.items():
                if key.split("@", 1)[0] not in _KIT_TIERS or not isinstance(installs, list):
                    continue
                for install in installs:
                    path = install.get("installPath") if isinstance(install, dict) else None
                    if isinstance(path, str) and os.path.isabs(path):
                        paths.append(Path(path) / "hooks/hooks.json")
    if codex:
        for path in codex_paths:
            if not deadline.left():
                break
            plugins = _dict_text(_read_text(path) or "", toml=True).get("plugins")
            if not isinstance(plugins, dict):
                continue
            for key in plugins:
                tier, separator, market = key.partition("@")
                if tier in _KIT_TIERS and separator and re.fullmatch(r"[a-zA-Z0-9_.-]+", market) and market not in (".", ".."):
                    paths.extend(sorted((codex_dir / "plugins/cache" / market / tier).glob("*/hooks/hooks.json")))
    return tuple(dict.fromkeys(map(os.path.realpath, paths)))


def _classifier_context(host, cwd, environ, home, deadline):
    checkout = _git(cwd, environ, deadline, "rev-parse", "--show-toplevel")
    project = Path(checkout or cwd) if cwd else None
    git_paths = [home / ".gitconfig", Path(environ.get("XDG_CONFIG_HOME") or home / ".config") / "git/config"]
    common = _git(cwd, environ, deadline, "rev-parse", "--git-common-dir")
    worktree = _git(cwd, environ, deadline, "rev-parse", "--git-path", "config.worktree")
    if common:
        git_paths.append(Path(cwd, common, "config"))
    if worktree:
        git_paths.append(Path(cwd, worktree))
    git_config = _include_closure(git_paths, cwd, environ, deadline, home)
    path = _git(cwd, environ, deadline, "rev-parse", "--git-path", "hooks")
    hooks_dir = None
    if path:
        directory = _absolute(path, cwd)
        for name in _STUBS:
            text = _read_text(Path(directory) / name, limit=64 * 1024)
            lines = text.split("\n", 2) if text else ()
            if len(lines) > 1 and lines[0] == "#!/bin/sh" and lines[1].startswith(_STUB_MARKER):
                hooks_dir = directory
                break
    claude = host in ("claude-code", None)
    codex = host in ("codex", None)
    claude_dir = Path(environ.get("CLAUDE_CONFIG_DIR") or home / ".claude")
    codex_dir = Path(environ.get("CODEX_HOME") or home / ".codex")
    claude_paths = [claude_dir / "settings.json"] if claude else []
    if claude and project is not None:
        claude_paths.extend(project / f".claude/{name}" for name in ("settings.json", "settings.local.json"))
    codex_paths = []
    if codex:
        codex_paths = [codex_dir / "config.toml", *sorted(codex_dir.glob("*.config.toml"))]
        if cwd:
            directory = Path(cwd)
            codex_paths.append(directory / "config.toml")
            codex_paths.extend(parent / ".codex/config.toml" for parent in (directory, *directory.parents))
        if project is not None:
            codex_paths.append(project / ".codex/config.toml")
    claude_paths = tuple(dict.fromkeys(map(os.path.realpath, claude_paths)))
    codex_paths = tuple(dict.fromkeys(map(os.path.realpath, codex_paths)))
    entries = {}
    for file in claude_paths:
        raw = _read_text(file) if deadline.left() else None
        if raw is not None and guardrail.kit_entries(raw, str(home), launcher=account_layout.LAUNCHER):
            entries[file] = raw
    kit = _kit_hook_paths(claude_dir, codex_dir, codex_paths, claude=claude, codex=codex, deadline=deadline)
    return guardrail.ClassifierContext(hooks_dir, git_config, tuple(dict.fromkeys((*claude_paths, *codex_paths))),
                                       kit, entries, os.path.realpath, kit_launcher=account_layout.LAUNCHER)


def classifier_context(host: str, cwd: str, environ: Mapping[str, str], *, home: Path):
    return _classifier_context(host, cwd, environ, home,
                               auth.Deadline(time.monotonic(), auth.PRETOOLUSE_DEADLINE_S))


def read_target(repository: str, pr: str, cwd: str, *, timeout_s: float,
                environ: Mapping[str, str] | None = None, deadline: auth.Deadline | None = None) -> str | None:
    if timeout_s <= 0 or not cwd:
        return None
    if deadline is None:
        deadline = auth.Deadline(time.monotonic(), timeout_s + auth.TARGET_READ_MARGIN_S)
    reply = auth._run(["gh", "pr", "view", pr, "--repo", repository, "--json", "baseRefName"],
                      deadline, timeout_s, margin=auth.TARGET_READ_MARGIN_S, cwd=cwd, environ=environ)
    if reply.status != 0:
        return None
    target = _dict_text(reply.stdout).get("baseRefName")
    return target if isinstance(target, str) and target else None


def _unavailable(code):
    return 2, auth.refusal_lines(*auth.unavailable_line_args(code))


def _refuse(code, seat=None):
    if not code.startswith("authority."):
        return _unavailable(code)
    try:
        reason, remedy, unblocker = errors.hook_words(code)
    except KeyError:
        stem = "error-authority-" + code.removeprefix("authority.")
        reason, remedy = strings.render(stem + "-cause"), strings.render(stem + "-remedy")
        if code == "authority.protected-ref-push" and seat:
            reason = f"{reason} ({seat})"
        return 2, auth.refusal_lines(code, reason, remedy, "operator")
    return 2, f"refused: {reason} ({code})\nnext: {remedy}\nunblock: {unblocker}"


def _act_refusal(reply):
    if reply.outcome == "unavailable" and isinstance(reply.code, str):
        return _unavailable(reply.code)
    names = ("code", "reason", "remedy", "unblocker")
    words = [reply.row.get(name) for name in names]
    if all(isinstance(word, str) and word and word.splitlines() == [word] for word in words):
        return 2, auth.refusal_lines(*words)
    return _unavailable(reply.problem or "fault")


def _ask(who, row, action, cwd, home, environ, deadline):
    merge = action in ("probe-merge", "ask-seat")
    seated = action == "ask-seat"
    target = None
    if merge and row.repository and row.pr is not None:
        target = read_target(row.repository, str(row.pr), cwd, environ=environ, deadline=deadline,
                             timeout_s=auth.TARGET_READ_MAX_S)
    limit, margin = (auth.ACT_MAX_S, auth.ACT_MARGIN_S) if seated else (auth.PROBE_MAX_S, auth.PROBE_MARGIN_S)
    ms = int(deadline.share(limit, margin) * 1000)
    if not ms:
        return auth.ActResult(None, None, "deadline")
    ref = row.ref or ""
    if merge and row.repository:
        ref = row.repository
    args = ["--effect", "pr-merge" if merge else "lookup", "--checkout", cwd, "--ref", ref,
            "--host", who.host, "--host-session", who.host_session_id]
    if merge:
        if row.head:
            args.extend(("--head", row.head))
        if row.pr is not None:
            args.extend(("--pr", str(row.pr)))
        if target is not None:
            args.extend(("--target", target))
    args.extend(("--seat", who.seat_id) if seated else ("--no-record",))
    return auth.run_act(args, launcher=account_layout.launcher(home), deadline_ms=ms, deadline=deadline,
                        waiting=seated, cwd=cwd or None, environ=environ)


def _merge_rejection(row):
    if "pinned" not in row.flags:
        return "authority.merge-head-unpinned"
    if row.flags.intersection(("auto", "admin")):
        return "authority.merge-flag-refused"
    return None


def _refused_key_folders() -> tuple[str, ...]:
    store = account_paths.store_root()
    return tuple(map(os.path.realpath, (
        approval_seal.production_root(), store / "operator", store / "projects" / "*" / "keys",
    )))


def _returning_chat_pass(host, tool, inputs, payload, environ, home, who, record) -> bool:
    """Match only a seated root chat's literal connect. Never inspect the key."""
    if RETURNING_CHAT_PASS.get(host) is not True or who.kind != "seat" or record is None:
        return False
    session = payload.get("session_id")
    if not isinstance(session, str) or not session or window.resolve_host(environ) != host:
        return False
    if host == "codex" and tool == "exec_command":
        if environ.get("CODEX_SESSION_ID") != session or environ.get("CODEX_THREAD_ID") != session:
            return False
        command = inputs.get("cmd")
    elif host == "claude-code" and tool == "Bash":
        if environ.get("CLAUDE_CODE_SESSION_ID") != session:
            return False
        command = inputs.get("command")
    else:
        return False

    if not isinstance(command, str) or any(c in command for c in '\n\r\0;&|<>$`\\(){}*?[]!~#="'):
        return False
    match = re.fullmatch(r"""adt[ \t]+connect[ \t]+--key[ \t]+(?:'([^']+)'|([^ \t'"]+))[ \t]*""", command)
    if not match or home is None or os.path.realpath(home) != account_paths.account_home():
        return False
    key = match[1] or match[2]
    uuid = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    if not re.fullmatch(uuid, record.project_id) or not re.fullmatch(uuid, record.seat_id):
        return False
    prefix = f"{account_paths.store_root()}/projects/{record.project_id}/keys/{record.seat_id}/"
    return key.startswith(prefix) and re.fullmatch(uuid + r"\.key", key[len(prefix):]) is not None


def _run(host, payload, environ, deadline):
    tool, inputs = payload.get("tool_name"), payload.get("tool_input")
    if not isinstance(tool, str) or not isinstance(inputs, Mapping):
        return _unavailable("unanswerable")
    home_value, cwd = environ.get("HOME"), payload.get("cwd")
    home = Path(home_value) if home_value and os.path.isabs(home_value) else None
    cwd = cwd if isinstance(cwd, str) and os.path.isabs(cwd) else ""
    who, record = auth._marking_and_record(host, payload, home=home)
    if _returning_chat_pass(host, tool, inputs, payload, environ, home, who, record):
        return 0, ""
    table = guardrail.table()
    context = _classifier_context(host, cwd, environ, home, deadline) if home else None
    bases = lifecycle_paths.runtime_bases(platform=sys.platform, environ=environ, home=str(home)) if home else ()
    # An unreadable record cannot establish that this is a fresh handoff.
    row = guardrail.classify_tool(tool, inputs, (), home=str(home) if home else None, cwd=cwd or None,
                                  protected_refs={"*": table["protected_refs"]}, context=context, runtime_bases=bases,
                                  refused_folders=_refused_key_folders(), refused_folder_exceptions=(),
                                  key_handoff=(who.kind == "none"))
    if row is None:
        return 0, ""
    if row.effect == "protected-push":
        ref = row.ref
        definite = ref and "unparsed" not in row.flags and not any(char in ref for char in "*?[")
        if not definite or ("source-only" in row.flags and _push_may_remap(row.push_cwd, environ, deadline)):
            row = replace(row, ref=None, flags=row.flags | {"unparsed"})
        else:
            candidates = (ref,) if ref.startswith("refs/") else (
                ref, *(prefix + ref for prefix in ("refs/", "refs/heads/", "refs/tags/", "refs/remotes/")))
            if not any(guardrail.protected(candidate, table["protected_refs"]) for candidate in candidates):
                return 0, ""
    if not deadline.left():
        return _unavailable("deadline")
    mode = table["effects"].get(row.effect, {}).get("no_seat")
    decision = auth.decide(who, row, mode, False, table=table)
    if row.effect == "pr-merge" and decision.action in ("ask-seat", "probe-merge"):
        code = _merge_rejection(row)
        if code is not None:
            # The existing lookup path checks whether a no-record caller has a seat,
            # without starting a merge act even if it finds one.
            action = "refuse" if decision.action == "ask-seat" else "lookup"
            decision = auth.Decision(decision.step, action, code)
    if decision.action == "pass":
        return 0, ""
    if decision.action == "refuse":
        return _refuse(decision.code or "unanswerable", who.seat_address)
    if decision.action not in ("lookup", "probe-merge", "ask-seat"):
        return _unavailable("unanswerable")
    reply = _ask(who, row, decision.action, cwd, home, environ, deadline)
    if decision.action == "probe-merge" and not (
            reply.outcome in ("deny", "held")
            or (reply.outcome == "unavailable" and reply.code in ("seat-found-unavailable", "unanswerable"))):
        return 0, ""
    if decision.action == "lookup" and auth._probe_clear(reply):
        return 0, ""
    if decision.action == "lookup" and reply.exit == 6 and reply.outcome == "seat":
        seat = reply.row.get("seat_address") or reply.row.get("seat") or reply.row.get("seat_id")
        if isinstance(seat, str) and seat and seat.splitlines() == [seat]:
            return _refuse(decision.code or "unanswerable", seat)
    if decision.action != "lookup" and reply.exit == 0 and reply.outcome == "allow":
        return 0, ""
    return _act_refusal(reply)


def run_pre_tool_use(host: str | None, payload: Mapping[str, object], environ: Mapping[str, str], *,
                     clock=time.monotonic, started: float | None = None) -> tuple[int, str]:
    deadline = auth.Deadline(clock() if started is None else started, auth.PRETOOLUSE_DEADLINE_S, clock)
    try:
        return _run(host, payload, environ, deadline)
    except Exception:
        return _unavailable("fault")


def run_cli(host, *, started=None):
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            status, text = _unavailable("unanswerable")
        else:
            if host == "auto":
                host = hook_host(payload, os.environ)
            status, text = run_pre_tool_use(host, payload, os.environ, started=started)
    except Exception:
        status, text = _unavailable("fault")
    if text:
        print(text, file=sys.stderr)
    return status


def run_entry(argv, *, started):
    parser = argparse.ArgumentParser(prog="authority-hook.py pre-tool-use")
    parser.add_argument("--host", choices=(*_HOSTS, "auto"), default="auto")
    return run_cli(parser.parse_args(argv).host, started=started)

"""PreToolUse contract with real hook entry points and a stand-in for adt act."""

import argparse
import ast
import contextlib
import importlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from adapters import hook_files, seat_record
from tools.adapters.tests import act_replies
from tools.adapters.tests.account_fixture import disposable_account, use_account
from relay_engine import account_layout, api_client, errors, lifecycle_paths, slips, strings


TOOLS = Path(__file__).resolve().parents[2]
ENTRY = TOOLS / "adapters/authority-hook.py"
ADT = TOOLS / "adt"
SESSION, THREAD = "host-fixture-root", "host-fixture-thread"
PUSH = "git push origin HEAD:main"
MERGE = "gh pr merge 41 --repo fixture/project --match-head-commit " + "a" * 40
PROTECTED = "authority.protected-ref-push"
NONE = {"outcome": "no-seat", "code": "no-seat"}
ALLOW = {"outcome": "allow", "code": "allow"}
HELD = {
    "outcome": "held", "code": "authority.session-not-current",
    "reason": "this session ended", "remedy": "connect again", "unblocker": "your planner",
}
FOUND = {"outcome": "seat", "seat_address": "fixture.implementer"}
MARKERS = ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CODEX_SESSION_ID", "CODEX_THREAD_ID")


def protected_push_lines(address):
    stem = "error-authority-protected-ref-push"
    reason = strings.render(stem + "-cause")
    remedy = strings.render(stem + "-remedy")
    return [f"refused: {reason} ({address}) ({PROTECTED})",
            f"next: {remedy}; ask operator if you cannot"]


class Fixture(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.scratch / "home space"
        use_account(self, self.home)
        self.repo = self.scratch / "checkout"
        self.codex = self.scratch / "codex-config"
        self.bin = self.scratch / "bin"
        for path in (self.home, self.repo, self.codex, self.bin, self.scratch / "tmp"):
            path.mkdir()
        self.trace = self.scratch / "called.jsonl"
        self.claim_trace = self.scratch / "claim-act.argv"
        hidden = {*MARKERS, "ADT_HOST", "PLUGIN_ROOT", "CLAUDE_PLUGIN_ROOT",
                  "CLAUDE_CONFIG_DIR", "XDG_CONFIG_HOME", "XDG_RUNTIME_DIR", "ADT_READY_FILE",
                  "CLAIM_ACT_SHELL"}
        self.env = {k: v for k, v in os.environ.items() if k not in hidden and not k.startswith("GIT_")}
        self.env.update(HOME=str(self.home), CODEX_HOME=str(self.codex),
                        TMPDIR=str(self.scratch / "tmp"), TRACE=str(self.trace),
                        CLAIM_TRACE=str(self.claim_trace),
                        PATH=str(self.bin) + os.pathsep + os.defpath + os.pathsep + os.environ["PATH"])
        self.reply(3, NONE)
        self.env["GH_REPLY"] = json.dumps({"baseRefName": "release/前"})
        self.write_launcher()
        for args in (("init", "-b", "topic"), ("config", "user.name", "Hook test"),
                     ("config", "user.email", "hook@example.invalid"),
                     ("commit", "--allow-empty", "-m", "fixture")):
            env = {**self.env, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
            self.run_child(["git", *args], env=env).check_returncode()
        self.hooks = self.repo / ".git/hooks"
        for event in ("reference-transaction", "pre-push"):
            path = self.hooks / event
            path.write_bytes(hook_files.stub_text(event))
            path.chmod(0o755)

    def write_launcher(self):
        stub = self.scratch / "stand-in-act-and-gh.py"
        stub.write_text(
            "import json, os, sys, time\n"
            "kind, args = sys.argv[1], sys.argv[2:]\n"
            "with open(os.environ['TRACE'], 'a') as f:\n"
            "    f.write(json.dumps([kind, args, sorted(k for k in os.environ if k.startswith('GIT_'))])+'\\n')\n"
            "if kind == 'gh':\n"
            "    raw = os.environ['GH_REPLY']\n"
            "    if raw == 'hang': time.sleep(60)\n"
            "    if raw == 'fail': sys.exit(1)\n"
            "    print(raw); sys.exit(0)\n"
            "status, row = json.loads(os.environ['ACT_REPLY'])\n"
            "if status == 'hang': time.sleep(60)\n"
            "if row is not None: print(json.dumps(row))\n"
            "print('private act stderr', file=sys.stderr)\n"
            "sys.exit(status)\n"
        )
        py, fixture = shlex.quote(sys.executable), shlex.quote(str(stub))
        gh = self.bin / "gh"
        gh.write_text(f'#!/bin/sh\nexec {py} {fixture} gh "$@"\n')
        gh.chmod(0o755)
        launcher = self.home / ".adt/bin/adt"
        launcher.parent.mkdir(parents=True)
        launcher.write_text(
            '#!/bin/sh\n'
            'if [ "$1" = act ]; then\n'
            '  shift\n'
            '  no_record=0\n'
            '  for arg do [ "$arg" != --no-record ] || no_record=1; done\n'
            '  if [ "${CLAIM_ACT_SHELL:-}" = 1 ] && [ "$no_record" = 1 ]; then\n'
            '    /usr/bin/env -0 >/dev/null 2>&1 || exit 1\n'
            # Escape value newlines before converting NULs into record separators.
            '    git_names=$(/usr/bin/env -0 | LC_ALL=C /usr/bin/tr "\\012\\000" "\\015\\012" | '
            "LC_ALL=C /usr/bin/sed -n 's/^\\(GIT_[a-zA-Z0-9_]*\\)=.*/\\1/p' | "
            'LC_ALL=C /usr/bin/sort)\n'
            '    printf "%s\\000" "$#" "$git_names" "$@" >> "$CLAIM_TRACE" || exit 1\n'
            '    if [ -n "$CLAIM_ACT_ROW" ]; then printf "%s\\n" "$CLAIM_ACT_ROW"; fi\n'
            '    printf "%s\\n" "private act stderr" >&2\n'
            '    exit "$CLAIM_ACT_EXIT"\n'
            '  fi\n'
            f'  exec {py} {fixture} act "$@"\n'
            'fi\n'
            f'exec {py} {shlex.quote(str(ADT))} "$@"\n')
        launcher.chmod(0o755)

    def run_child(self, argv, data="", *, env=None):
        return subprocess.run(argv, input=data, cwd=self.repo, text=True, capture_output=True,
                              env=self.env if env is None else env, timeout=60)

    def write(self, relative, content, *, root=None):
        path = (self.home if root is None else root) / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        return path

    def record(self, host="codex", session=SESSION, address="fixture.implementer"):
        seat_record.write(host, session, "test-seat", address, "test-project", home=self.home)

    @contextlib.contextmanager
    def fresh_record_home(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.scratch)))
        with disposable_account(home), patch.multiple(
                self, home=home, env={**self.env, "HOME": str(home), "PYTHONPATH": os.environ["PYTHONPATH"]}):
            self.write_launcher()
            yield

    def reply(self, rc, row):
        act_replies.check_reply(rc, row)
        self.env.update(ACT_REPLY=json.dumps([rc, row]), CLAIM_ACT_EXIT=str(rc),
                        CLAIM_ACT_ROW="" if row is None else json.dumps(row))
        self.trace.unlink(missing_ok=True)
        self.claim_trace.unlink(missing_ok=True)

    def calls(self):
        calls = [json.loads(line) for line in self.trace.read_text().splitlines()] if self.trace.exists() else []
        if self.claim_trace.exists():
            # NUL framing preserves empty and non-ASCII argv without a shell JSON encoder.
            fields = iter(self.claim_trace.read_bytes().decode().split("\0")[:-1])
            for count in fields:
                git_names = next(fields).splitlines()
                # In an unseated merge the Python gh lookup precedes the shell act.
                calls.append(["act", [next(fields) for _ in range(int(count))], git_names])
        return calls

    def hook(self, command=PUSH, *, tool="Bash", inputs=None, host="auto", env=None,
             fields=None, script=None, cli=False):
        payload = {"session_id": SESSION, "turn_id": "turn", "cwd": str(self.repo),
                   "tool_name": tool, "tool_input": {"command": command} if inputs is None else inputs}
        if fields is not None:
            payload.pop("turn_id")
            payload.update(fields)
        args = [sys.executable, str(ENTRY), "pre-tool-use", "--host", host]
        if cli:
            args = [sys.executable, str(ADT), "hook", "pre-tool-use", "--host", host]
        elif script is not None:
            args[1] = str(script)
        return self.run_child(args, json.dumps(payload), env=env)

    def wrapped(self, source):
        wrapper = self.scratch / "wrap-entry.py"
        wrapper.write_text(f"import os, runpy, sys\nsys.path.insert(0, {str(TOOLS)!r})\n"
                           + source + f"\nrunpy.run_path({str(ENTRY)!r}, run_name='__main__')\n")
        return wrapper

    def assert_pass(self, res):
        self.assertEqual((res.returncode, res.stdout, res.stderr), (0, "", ""))

    def assert_refusal(self, res, code, *, status=2, expected=None):
        self.assertEqual((res.returncode, res.stdout), (status, ""), res.stderr)
        lines = res.stderr.splitlines()
        if lines and lines[0] == "waiting for the engine to answer (up to 10 s)…":
            lines.pop(0)
        self.assertNotIn("private act stderr", res.stderr)
        if code in ("authority.operator-endpoint", "authority.operator-only",
                    "authority.key-file-read", "authority.hook-disable") and status == 2:
            reason, remedy, unblocker = errors.hook_words(code)
            expected = [f"refused: {reason} ({code})", f"next: {remedy}", f"unblock: {unblocker}"]
        if expected is not None:
            self.assertEqual(lines, expected)
        else:
            self.assertEqual(len(lines), 2, res.stderr)
            self.assertRegex(lines[0], r"^refused: .+ \(" + re.escape(code) + r"\)$")
            self.assertRegex(lines[1], r"^next: .+; ask .+ if you cannot$")


class PushPolicyTests(unittest.TestCase):
    def test_ambiguous_refs_require_policy_and_topic_passes(self):
        from adapters import pre_tool_use as mod

        table = {**mod.guardrail.table(), "protected_refs": ["fixture-locked"]}
        inputs = {"tool_name": "PolicyFixture", "tool_input": {}}
        for ref, guarded, flags in (("", True, frozenset()), ("refs/heads/*", True, frozenset()),
                                    ("unknown", True, frozenset({"unparsed"})),
                                    ("heads/fixture-locked", True, frozenset()),
                                    ("topic", False, frozenset()), ("refs/heads/topic", False, frozenset())):
            for mark in ("seat", "none"):
                with self.subTest(ref=ref, mark=mark):
                    who = mod.auth.Who(mark, "codex", SESSION,
                                       "fixture-seat" if mark == "seat" else None,
                                       "fixture.implementer" if mark == "seat" else None)
                    row = mod.guardrail.Match("protected-push", ref=ref, flags=flags)
                    with (patch.object(mod.auth, "_marking_and_record", return_value=(who, None)),
                          patch.object(mod, "_refused_key_folders", return_value=()),
                          patch.object(mod.guardrail, "table", return_value=table),
                          patch.object(mod.guardrail, "classify_tool", return_value=row),
                          patch.object(mod, "_ask", return_value=mod.auth.ActResult(3, NONE)) as lookup):
                        status, text = mod.run_pre_tool_use("codex", inputs, {})
                    if guarded and mark == "seat":
                        self.assertEqual(status, 2)
                        self.assertIn(PROTECTED, text)
                    else:
                        self.assertEqual((status, text), (0, ""))
                    if guarded and mark == "none":
                        lookup.assert_called_once()
                        self.assertEqual(lookup.call_args.args[2], "lookup")
                        checked = lookup.call_args.args[1]
                        if ref == "heads/fixture-locked":
                            self.assertEqual(checked.ref, ref)
                            self.assertNotIn("unparsed", checked.flags)
                        else:
                            self.assertIsNone(checked.ref)
                            self.assertIn("unparsed", checked.flags)
                    else:
                        lookup.assert_not_called()


class HostTests(Fixture):
    STAND_IN_LIMIT_S = 4.0

    def test_search_pattern_reaches_no_act_call(self):
        search = "rg -n 'pr claim|gh pr merge' protocol.md | head -20"
        for host, tool, key in (("codex", "exec_command", "cmd"), ("claude-code", "Bash", "command")):
            self.record(host)
            for text in (search, "sh -c 'gh pr merge 7'"):
                with self.subTest(host=host, text=text):
                    self.reply(0, ALLOW)
                    result = self.fixture_hook(host=host, tool=tool, inputs={key: text},
                                               fields={} if host == "claude-code" else None)
                    self.assertEqual(self.calls(), [])
                    if text == search:
                        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
                    else:
                        self.assert_refusal(result, "authority.merge-head-unpinned")

    def fixture_hook(self, command=PUSH, *, drop=None, prelude="", **kwargs):
        env = self.env if kwargs.get("env") is None else kwargs["env"]
        self.assertEqual(env.get("HOME"), str(self.home))
        launcher = account_layout.launcher(self.home)
        record = self.scratch / "stand-in.json"
        record.unlink(missing_ok=True)
        # Install the probe only in this hook child. A fresh record home changes the launcher.
        script = self.wrapped(prelude + f"""
import atexit as _px13_atexit
import json as _px13_json
import shutil as _px13_shutil
from adapters import authority_hooks as _px13_auth
from relay_engine import guardrail as _px13_guardrail

_px13_run = _px13_auth._run
_px13_classify = _px13_guardrail.classify_tool
_px13_rows = []
_px13_match = None

def _px13_observe(*_px13_args, **_px13_kwargs):
    global _px13_match
    _px13_match = _px13_classify(*_px13_args, **_px13_kwargs)
    return _px13_match

def _px13_call(_px13_argv, _px13_deadline, _px13_limit, **_px13_kwargs):
    _px13_env = _px13_kwargs.get("environ")
    _px13_label = "other"
    _px13_fixture = False
    if _px13_argv[:2] == [{str(launcher)!r}, "act"]:
        _px13_label = "act"
        _px13_fixture = "--no-record" in _px13_argv
    elif (_px13_argv[:3] == ["gh", "pr", "view"] and _px13_env is not None
          and "PATH" in _px13_env
          and _px13_shutil.which("gh", path=_px13_env["PATH"]) == {str(self.bin / "gh")!r}):
        _px13_label = "gh"
        _px13_fixture = True
    elif _px13_argv[:2] == ["git", "rev-parse"]:
        _px13_label = "git rev-parse hooks" if _px13_argv[-1] == "hooks" else "git rev-parse"
    elif _px13_argv[:2] == ["git", "config"]:
        _px13_label = "git config file" if "--file" in _px13_argv else "git config push"

    _px13_out = max(_px13_limit, {self.STAND_IN_LIMIT_S!r}) if _px13_fixture else _px13_limit
    _px13_margin = _px13_kwargs.get("margin", _px13_auth.PROBE_MARGIN_S)
    _px13_budget = _px13_deadline.share(_px13_out, _px13_margin)
    if _px13_fixture and _px13_label == {drop!r}:
        _px13_child = _px13_auth.Child(None, problem="deadline")
    else:
        _px13_child = _px13_run(_px13_argv, _px13_deadline, _px13_out, **_px13_kwargs)
    _px13_rows.append({{
        "label": _px13_label, "in": _px13_limit, "out": _px13_out, "budget": _px13_budget,
        "status": _px13_child.status, "problem": _px13_child.problem,
        "empty": not _px13_child.stdout, "left": _px13_deadline.left(),
    }})
    return _px13_child

@_px13_atexit.register
def _px13_save():
    _px13_result = "none" if _px13_match is None else [_px13_match.effect, sorted(_px13_match.flags)]
    _px13_constants = [_px13_auth.PRETOOLUSE_DEADLINE_S, _px13_auth.PROBE_MAX_S,
                       _px13_auth.TARGET_READ_MAX_S, _px13_auth.ACT_MAX_S]
    with open({str(record)!r}, "w") as _px13_file:
        _px13_json.dump(dict(match=_px13_result, rows=_px13_rows, constants=_px13_constants), _px13_file)

_px13_auth._run = _px13_call
_px13_guardrail.classify_tool = _px13_observe
""")
        return self.hook(command, script=script, **kwargs)

    def stand_in_rows(self):
        return json.loads((self.scratch / "stand-in.json").read_text())["rows"]

    def assert_call_names(self, expected, *, seated):
        calls = self.calls()
        actual = [call[0] for call in calls]
        if actual != expected:
            record = self.scratch / "stand-in.json"
            if record.exists():
                data = json.loads(record.read_text())
                rows = [", ".join(f"{key}={value}" for key, value in row.items()) for row in data["rows"]]
                details = f"match={data['match']} rows={rows}"
            else:
                details = "hook record absent"
            sizes = [p.stat().st_size if p.exists() else "absent" for p in (self.trace, self.claim_trace)]
            self.fail(f"expected={expected} actual={actual} seat={'seated' if seated else 'unseated'} "
                      f"run={self.__class__.__module__} {details} trace sizes={sizes}")
        return calls

    def test_missing_stand_in_call_is_named(self):
        self.env["CLAIM_ACT_SHELL"] = "1"
        claim = "adt seat claim planner --project proj --team team"
        for command, seated, drop, expected, remaining in (
            (MERGE, False, "act", ["gh", "act"], ["gh"]),
            (MERGE, True, "gh", ["gh", "act"], ["act"]),
            (PUSH, False, "act", ["act"], []),
            (claim, False, "act", ["act"], []),
        ):
            with self.subTest(command=command, seated=seated, drop=drop), self.fresh_record_home():
                if seated:
                    self.record()
                    self.reply(0, ALLOW)
                else:
                    self.reply(3, NONE)
                result = self.fixture_hook(command, drop=drop)
                with self.assertRaises(AssertionError) as failure:
                    self.assert_call_names(expected, seated=seated)
                message = str(failure.exception)
                self.assertIn("seat=seated" if seated else "seat=unseated", message)
                self.assertIn(self.__class__.__module__, message)
                self.assertIn(f"label={drop}", message)
                self.assertIn("deadline", message)
                self.assertNotIn(str(self.scratch), message)
                self.assertNotIn("--effect", message)
                self.assertNotIn("fixture/project", message)
                calls = self.assert_call_names(remaining, seated=seated)
                if seated:
                    self.assertNotIn("--target", calls[0][1])
                self.assert_pass(result)

    def test_stand_in_limit_is_scoped(self):
        self.env["CLAIM_ACT_SHELL"] = "1"
        for seated in (False, True):
            if seated:
                self.record()
                self.reply(0, ALLOW)
            else:
                self.reply(3, NONE)
            result = self.fixture_hook(MERGE)
            gh, act = self.assert_call_names(["gh", "act"], seated=seated)
            self.assert_pass(result)
            rows = self.stand_in_rows()
            git = [row for row in rows if row["label"].startswith("git ")]
            self.assertTrue(git)
            for row in git:
                self.assertEqual(row["in"], row["out"])
            target, = [row for row in rows if row["label"] == "gh"]
            self.assertEqual((target["in"], target["out"]), (3.0, 4.0))
            probe, = [row for row in rows if row["label"] == "act"]
            if seated:
                self.assertEqual(probe["in"], probe["out"])
            else:
                ms = int(act[1][act[1].index("--deadline-ms") + 1])
                self.assertIn(ms, range(1, 1001))
                self.assertEqual(probe["in"], ms / 1000)
                self.assertEqual(probe["out"], 4.0)
            record = json.loads((self.scratch / "stand-in.json").read_text())
            self.assertEqual(record["constants"], [12.0, 1.0, 3.0, 10.0])

    def test_host_inputs(self):
        self.env["CLAIM_ACT_SHELL"] = "1"
        self.record("claude-code")
        for name, fields, extra, code in (
            ("claude", {}, {"CLAUDE_CODE_SESSION_ID": SESSION}, PROTECTED),
            ("codex", {"turn_id": "t"}, {}, None),
            ("claude-helper-codex", {"turn_id": "t"}, {"CLAUDE_CODE_SESSION_ID": THREAD}, None),
            ("claude-priority", {"turn_id": "t", "prompt_id": "p"}, {"CLAUDE_CODE_SESSION_ID": SESSION}, PROTECTED),
            ("false-codex-env", {}, {"CLAUDE_CODE_SESSION_ID": SESSION, "ADT_HOST": "codex"}, PROTECTED),
            ("codex-subagent", {"turn_id": "t", "agent_id": "sub", "agent_type": "assistant"}, {}, None),
            ("mixed-shape", {"turn_id": "t", "prompt_id": "p"}, {}, "unanswerable"),
        ):
            with self.subTest(name=name):
                self.reply(3, NONE)
                result = self.fixture_hook(fields=fields, env={**self.env, **extra})
                calls = self.assert_call_names([] if code else ["act"], seated=code == PROTECTED)
                if code:
                    self.assert_refusal(result, code)
                    self.assertEqual(calls, [])
                else:
                    self.assert_pass(result)
                    kind, args, git = calls[0]
                    self.assertEqual((kind, args[args.index("--host") + 1], git), ("act", "codex", []))

    def test_host_auto_unresolved_is_unanswerable(self):
        for named_host in ("codex", "claude-code"):
            with self.subTest(named_host=named_host), self.fresh_record_home():
                self.record(named_host)
                self.assert_refusal(self.hook(fields={}), "unanswerable")
                self.assertEqual(self.calls(), [])
        self.record("claude-code")
        mixed = {**self.env, "ADT_HOST": "codex", "CODEX_THREAD_ID": THREAD,
                 "PLUGIN_ROOT": "/fixture/codex", "CLAUDE_PLUGIN_ROOT": "/fixture/claude"}
        with self.subTest(case="nested-claude-under-codex"):
            self.reply(3, NONE)
            self.assert_refusal(self.hook(fields={}, env={**mixed, "CLAUDE_CODE_SESSION_ID": SESSION}),
                                PROTECTED, expected=protected_push_lines("fixture.implementer"))
            self.assertEqual(self.calls(), [])
        with self.subTest(case="equality-lost-with-codex-signal"):
            self.reply(3, NONE)
            self.assert_refusal(self.hook(fields={}, env={**mixed, "CLAUDE_CODE_SESSION_ID": THREAD}), "unanswerable")
            self.assertEqual(self.calls(), [])
        with self.subTest(case="unresolved-unmatched-read-passes"):
            self.reply(3, NONE)
            self.assert_pass(self.hook(fields={}, tool="Read", inputs={"file_path": str(self.home / "ordinary")}))
            self.assertEqual(self.calls(), [])

    def test_codex_subagent_is_its_root_session(self):
        self.record()
        self.assert_refusal(self.hook(fields={"turn_id": "t", "agent_id": "sub", "agent_type": "reviewer"}),
                            PROTECTED, expected=protected_push_lines("fixture.implementer"))
        self.assertEqual(self.calls(), [])

    def test_codex_marking(self):
        self.record()
        self.assert_refusal(self.hook(cli=True), PROTECTED)
        self.assert_refusal(self.hook("git config core.hooksPath /tmp/example"), "authority.hook-disable")
        for session in ("", None):
            with self.subTest(session=session):
                self.assert_refusal(self.hook(fields={"turn_id": "t", "session_id": session}), "unanswerable")
        self.assertEqual(self.calls(), [])

    def test_protected_push_policy_with_parser_and_stub_lookup(self):
        # These are hook inputs, never executed Git commands.
        self.env["CLAIM_ACT_SHELL"] = "1"
        prelude = (
            "from relay_engine import guardrail\n"
            "original = guardrail.table\n"
            "guardrail.table = lambda: {**original(), 'protected_refs': ['fixture-locked']}\n"
        )
        (self.hooks / "pre-push").unlink()
        (self.hooks / "reference-transaction").unlink()
        destinations = (":", "'refs/heads/*:refs/heads/*'", "HEAD:heads/fixture-locked",
                        "topic", "refs/heads/topic")
        for seated in (False, True):
            if seated:
                self.record()
            for index, dest in enumerate(destinations):
                with self.subTest(seated=seated, dest=dest):
                    # This fixture has no configured remote or pre-push hook.
                    self.reply(3, NONE)
                    result = self.fixture_hook(f"git push fixture-remote {dest}", prelude=prelude)
                    names = ["act"] if index < 3 and not seated else []
                    calls = self.assert_call_names(names, seated=seated)
                    if index < 3 and seated:
                        self.assert_refusal(result, PROTECTED, expected=protected_push_lines("fixture.implementer"))
                    else:
                        self.assert_pass(result)
                    if index < 3 and not seated:
                        self.assertEqual([call[0] for call in calls], ["act"])
                        self.assertEqual(calls[0][1][:2], ["--effect", "lookup"])
                        self.assertIn("--no-record", calls[0][1])
                        args = calls[0][1]
                        self.assertEqual(args[args.index("--ref") + 1], "heads/fixture-locked" if index == 2 else "")
                    else:
                        self.assertEqual(calls, [])

    def test_source_only_push_checks_effective_configuration(self):
        # Hook input only. No fixture remote URL exists and no push is executed.
        for key, value in (("branch.topic.remote", "fixture-remote"),
                           ("branch.topic.merge", "refs/heads/fixture-locked")):
            self.run_child(["git", "config", key, value]).check_returncode()
        cases = ((None, None, False), ("push.default", "simple", False),
                 ("push.default", "current", False), ("push.default", "upstream", True),
                 ("push.default", "tracking", True),
                 ("remote.fixture-remote.push", "refs/heads/topic:refs/heads/fixture-locked", True))
        for key, value, guarded in cases:
            if key:
                self.run_child(["git", "config", key, value]).check_returncode()
            try:
                for seated in (False, True):
                    with self.fresh_record_home(), self.subTest(key=key, value=value, seated=seated):
                        if seated:
                            self.record()
                        self.reply(3, NONE)
                        result = self.fixture_hook("git push fixture-remote topic",
                                                   env={**self.env, "CLAIM_ACT_SHELL": "1"})
                        names = ["act"] if guarded and not seated else []
                        calls = self.assert_call_names(names, seated=seated)
                        if guarded and seated:
                            self.assert_refusal(result, PROTECTED, expected=protected_push_lines("fixture.implementer"))
                        else:
                            self.assert_pass(result)
                        if guarded and not seated:
                            self.assertEqual([call[0] for call in calls], ["act"])
                            args = calls[0][1]
                            self.assertIn("--no-record", args)
                            self.assertEqual(args[args.index("--ref") + 1], "")
                        else:
                            self.assertEqual(calls, [])
                        self.reply(3, NONE)
                        result = self.fixture_hook("git push fixture-remote topic:topic",
                                                   env={**self.env, "CLAIM_ACT_SHELL": "1"})
                        calls = self.assert_call_names([], seated=seated)
                        self.assertEqual(calls, [])
                        self.assert_pass(result)
            finally:
                if key:
                    self.run_child(["git", "config", "--unset", key]).check_returncode()

    def test_source_only_push_without_checkout_is_not_assumed_safe(self):
        self.record()
        self.assert_refusal(self.hook("git push fixture-remote topic", fields={"cwd": "", "turn_id": "turn"}),
                            PROTECTED, expected=protected_push_lines("fixture.implementer"))

    def test_failed_push_configuration_read_does_not_assume_safe(self):
        with (self.repo / ".git/config").open("a") as config:
            config.write("\n[malformed\n")
        self.record()
        self.assert_refusal(self.hook("git push fixture-remote topic"),
                            PROTECTED, expected=protected_push_lines("fixture.implementer"))

    def test_source_only_push_reads_effective_checkout(self):
        self.record()
        for name, mode in (("default", None), ("remap", "upstream")):
            repo = self.scratch / name
            self.run_child(["git", "init", "-q", str(repo)]).check_returncode()
            if mode:
                self.run_child(["git", "-C", str(repo), "config", "push.default", mode]).check_returncode()
            for command in (f"cd ../{name} && git push fixture-remote topic",
                            f"git -C .. -C {name} push fixture-remote topic"):
                with self.subTest(name=name, command=command):
                    self.reply(3, NONE)
                    result = self.hook(command)
                    if mode:
                        self.assert_refusal(result, PROTECTED, expected=protected_push_lines("fixture.implementer"))
                    else:
                        self.assert_pass(result)
                    self.assertEqual(self.calls(), [])

    def test_source_only_push_with_command_configuration_is_unparsed(self):
        self.record()
        prefixes = ("git -c push.default=upstream", "git --config-env=push.default=CASE_MODE",
                    "git --git-dir=.git", "git --work-tree=.",
                    "GIT_CONFIG_GLOBAL=/fixture/config git", "GIT_CONFIG_SYSTEM=/fixture/config git",
                    "GIT_DIR=.git git", "GIT_WORK_TREE=. git",
                    "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=push.default GIT_CONFIG_VALUE_0=upstream git",
                    "GIT_CONFIG_PARAMETERS=fixture git", "export GIT_CONFIG_GLOBAL=/fixture/config; git",
                    "HOME=/fixture/home git", "XDG_CONFIG_HOME=/fixture/config git",
                    "GIT_COMMON_DIR=.git git")
        for prefix in prefixes:
            with self.subTest(prefix=prefix):
                self.assert_refusal(self.hook(f"{prefix} push fixture-remote topic"), PROTECTED,
                                    expected=protected_push_lines("fixture.implementer"))
                self.assert_pass(self.hook(f"{prefix} push fixture-remote topic:topic"))
                self.assertEqual(self.calls(), [])

    def test_source_only_push_with_host_git_configuration_is_unparsed(self):
        self.record()
        for key in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_PARAMETERS",
                    "GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR"):
            with self.subTest(key=key):
                env = {**self.env, key: "fixture"}
                self.assert_refusal(self.hook("git push fixture-remote topic", env=env), PROTECTED,
                                    expected=protected_push_lines("fixture.implementer"))
                self.assert_pass(self.hook("git push fixture-remote topic:topic", env=env))
                self.assertEqual(self.calls(), [])

    def test_source_only_push_accepts_host_home_and_xdg_config(self):
        self.record()
        xdg = self.scratch / "xdg scratch"
        xdg.mkdir()
        self.assert_pass(self.hook("git push fixture-remote topic",
                                   env={**self.env, "XDG_CONFIG_HOME": str(xdg)}))
        self.assertEqual(self.calls(), [])

    def test_cut_push_configuration_read_does_not_assume_safe(self):
        self.record()
        script = self.wrapped(
            "from adapters import authority_hooks as auth\n"
            "original = auth._run\n"
            "def fake_run(argv, *args, **kwargs):\n"
            "    if argv[:2] == ['git', 'config'] and 'push' in argv[-1]:\n"
            "        return auth.Child(None, problem='deadline')\n"
            "    return original(argv, *args, **kwargs)\n"
            "auth._run = fake_run\n"
        )
        self.assert_refusal(self.hook("git push fixture-remote topic", script=script), PROTECTED,
                            expected=protected_push_lines("fixture.implementer"))

    def test_push_default_uses_last_effective_value(self):
        self.record()
        for global_mode, local_mode in (("upstream", "simple"), ("simple", "upstream")):
            with self.subTest(global_mode=global_mode, local_mode=local_mode):
                self.write(".gitconfig", f"[push]\n    default = {global_mode}\n")
                self.run_child(["git", "config", "push.default", local_mode]).check_returncode()
                result = self.hook("git push fixture-remote topic")
                if local_mode == "upstream":
                    self.assert_refusal(result, PROTECTED, expected=protected_push_lines("fixture.implementer"))
                else:
                    self.assert_pass(result)
                self.assertEqual(self.calls(), [])

    def test_protected_source_only_ref_reaches_lookup_when_definite(self):
        self.env["CLAIM_ACT_SHELL"] = "1"
        result = self.fixture_hook("git push fixture-remote main")
        calls = self.assert_call_names(["act"], seated=False)
        self.assert_pass(result)
        self.assertEqual([call[0] for call in calls], ["act"])
        args = calls[0][1]
        self.assertIn("--no-record", args)
        self.assertEqual(args[args.index("--ref") + 1], "main")

    def test_seat_claim_split(self):
        # Exercise the shell lookup without changing the production probe deadline.
        self.env["CLAIM_ACT_SHELL"] = "1"
        for tail in ("", " --parent parent"):
            claim = "adt seat claim planner --project proj --team team" + tail
            self.reply(3, NONE)
            result = self.fixture_hook(claim)
            calls = self.assert_call_names(["act"], seated=False)
            self.assert_pass(result)
            self.assertEqual(len(calls), 1)
            self.assertIn("lookup", calls[0][1])
            self.reply(6, FOUND)
            result = self.fixture_hook(claim)
            calls = self.assert_call_names(["act"], seated=False)
            self.assert_refusal(result, "authority.operator-only")
            self.assertEqual(len(calls), 1)
            for address in ("fixture.implementer", "fixture.orchestrator-planner"):
                with self.fresh_record_home():
                    self.record(address=address)
                    self.reply(3, NONE)
                    self.assert_refusal(self.fixture_hook(claim), "authority.operator-only")
                    self.assertEqual(self.calls(), [])
        for seated in (False, True):
            if seated:
                self.record(address="fixture.orchestrator-planner")
            for command in ("relay team open", "relay team open-next", "adt engine stop --instruction R1"):
                self.assert_refusal(self.fixture_hook(command), "authority.operator-only")
            self.assertEqual(self.calls(), [])

    def test_python_form_operator_only_refused(self):
        for seated in (False, True):
            if seated:
                self.record(address="fixture.orchestrator-planner")
            for command in ("python3 KIT/tools/adt engine stop", "python3 -B KIT/tools/adt engine install"):
                with self.subTest(seated=seated, command=command):
                    self.assert_refusal(self.hook(command), "authority.operator-only")
                    self.assertEqual(self.calls(), [])

    def test_hook_disable_kinds(self):
        settings = self.write(".claude/settings.json", "{}")
        codex_conf = self.write("config.toml", "", root=self.codex)
        for seated in (False, True):
            if seated:
                self.record()
                self.record("claude-code")
            for command in ("git config core.hooksPath /tmp/example", "git config include.path /tmp/example",
                            "rm .git/hooks/pre-push", "chmod -x .git/hooks/pre-push",
                            "mv .git/hooks .git/hooks-old"):
                self.assert_refusal(self.hook(command), "authority.hook-disable")
            for host, path, content in (
                    ("codex", self.repo / ".git/config", "[core]\n hooksPath = /tmp/example\n"),
                    ("codex", self.hooks / "pre-push", ""),
                    ("codex", codex_conf, "[features]\nhooks = false\n"),
                    ("claude-code", settings, '{"disableAllHooks": true}')):
                self.assert_refusal(self.hook(tool="Write", inputs={"file_path": str(path), "content": content},
                                             host=host), "authority.hook-disable")
            if seated:
                self.assert_refusal(self.hook("git -c core.hooksPath=/tmp/example commit"), "authority.hook-bypass")
            else:
                self.assert_pass(self.hook("git -c core.hooksPath=/tmp/example commit"))

    def test_classifier_context(self):
        mod = importlib.import_module("adapters.pre_tool_use")
        listing = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
            {"type": "command", "command": '"$HOME/.adt/bin/adt" hook pre-tool-use'}]}]}}
        text = json.dumps(listing)
        settings = self.write(".claude/settings.json", text)
        project_settings = self.write(".claude/settings.local.json", "{}", root=self.repo)
        project_codex = self.write(".codex/config.toml", "", root=self.repo)
        codex_profile = self.write("work.config.toml", "", root=self.codex)
        tier = self.write("installed-tier/hooks/hooks.json", "{}")
        self.write(".claude/plugins/installed_plugins.json", json.dumps({"version": 2, "plugins": {
            "adt-pair@fixture": [{"installPath": str(tier.parent.parent)}],
            "other@fixture": [{"installPath": str(self.scratch / "not-kit")}],
        }}))
        git_config = self.write(".gitconfig", "")
        xdg = self.write(".config/git/config", "")
        claude = mod.classifier_context("claude-code", str(self.repo), self.env, home=self.home)
        codex = mod.classifier_context("codex", str(self.repo), self.env, home=self.home)
        for context in (claude, codex):
            self.assertEqual(context.hooks_dir, str(self.hooks))
            self.assertEqual(set(context.git_config_paths),
                             {str(git_config), str(xdg), str(self.repo / ".git/config"),
                              str(self.repo / ".git/config.worktree")})
        self.assertEqual(set(claude.host_config_paths),
                         {str(settings), str(project_settings), str(self.repo / ".claude/settings.json")})
        self.assertTrue({str(project_codex), str(codex_profile), str(self.codex / "config.toml"),
                         str(self.repo / "config.toml")}.issubset(codex.host_config_paths))
        self.assertEqual(claude.kit_entry_files, {str(settings): text})
        self.assertEqual(claude.kit_hook_files, (str(tier),))
        self.assertEqual(codex.kit_entry_files, {})
        self.assert_refusal(self.hook(host="claude-code", tool="Write",
                                     inputs={"file_path": str(settings), "content": "{}"}), "authority.hook-disable")
        settings.unlink()
        outside = self.write("dotfiles/settings.json", "{}")
        settings.symlink_to(outside)
        data = {"file_path": str(settings), "content": '{"disableAllHooks":true}'}
        self.assert_refusal(self.hook(host="claude-code", tool="Write", inputs=data), "authority.hook-disable")
        for context in (claude, codex):
            self.assertIs(context.resolve, os.path.realpath)
        self.assertEqual(mod.classifier_context("claude-code", str(self.repo), self.env,
                                               home=self.home).kit_entry_files, {})
        for stub in self.hooks.iterdir():
            if stub.name in ("pre-push", "reference-transaction"):
                stub.unlink()
        self.assertIsNone(mod.classifier_context("claude-code", str(self.repo), self.env,
                                                home=self.home).hooks_dir)

    def test_include_closure(self):
        config = self.write(".gitconfig", '[include]\npath = cfg/outer\n')
        outer = self.write("cfg/outer", '[includeIf "gitdir:/nonexistent/"]\npath = inner\n')
        inner = self.write("cfg/inner", '[include]\npath = ~/tail-git-config\n')
        tail = self.write("tail-git-config", '[include]\npath = ~/.gitconfig\n')
        mod = importlib.import_module("adapters.pre_tool_use")
        context = mod.classifier_context("codex", str(self.repo), self.env, home=self.home)
        self.assertTrue({str(p) for p in (config, outer, inner, tail)}.issubset(context.git_config_paths))
        self.assertEqual(len(set(context.git_config_paths)), len(context.git_config_paths))
        link = self.home / "include-link"
        link.symlink_to(inner)
        self.assert_refusal(self.hook(tool="Write", inputs={"file_path": str(link),
                           "content": "[core]\nhooksPath = /tmp/example\n"}), "authority.hook-disable")

    def test_include_closure_preserves_spaces_in_condition(self):
        self.write(".gitconfig", '[includeIf "gitdir:~/my work/"]\npath = cfg/included\n')
        included = self.write("cfg/included", "[core]\n")
        self.assert_refusal(self.hook(tool="Write", inputs={"file_path": str(included),
                           "content": "[core]\nhooksPath = /tmp/example\n"}), "authority.hook-disable")

    def test_target_read_and_controls(self):
        self.env["CLAIM_ACT_SHELL"] = "1"
        for seated in (False, True):
            if seated:
                self.record()
            self.reply(0, ALLOW) if seated else self.reply(3, NONE)
            env = {**self.env, "GIT_FIXTURE_FLAG": "removed"}
            result = self.fixture_hook(MERGE, env=env)
            gh, act = self.assert_call_names(["gh", "act"], seated=seated)
            self.assert_pass(result)
            self.assertEqual(gh, ["gh", ["pr", "view", "41", "--repo", "fixture/project", "--json", "baseRefName"], []])
            self.assertEqual(act[2], [])
            for field, value in (("--target", "release/前"), ("--ref", "fixture/project"), ("--pr", "41")):
                self.assertEqual(act[1][act[1].index(field) + 1], value)
            self.assertIn("--seat" if seated else "--no-record", act[1])
        self.reply(0, ALLOW)
        result = self.fixture_hook(tool="mcp__github__merge_pull_request",
                                   inputs={"owner": "fixture", "repo": "project", "pullNumber": 41,
                                           "expectedHeadSha": "b" * 40, "base": "untrusted-base"})
        gh, act = self.assert_call_names(["gh", "act"], seated=True)
        self.assert_pass(result)
        self.assertEqual(gh[0], "gh")
        self.assertEqual(act[1][act[1].index("--target") + 1], "release/前")
        self.assertEqual(act[1][act[1].index("--head") + 1], "b" * 40)

    def test_merge_ignores_command_base_and_reports_unmeasured_target(self):
        self.record(address="fixture.orchestrator-planner")
        self.reply(0, ALLOW)
        self.assert_pass(self.hook(MERGE + " --base=fixture-untrusted"))
        self.assertEqual([call[0] for call in self.calls()], ["gh", "act"])
        args = self.calls()[1][1]
        self.assertEqual(args[args.index("--target") + 1], "release/前")

        for address, code in (("fixture.orchestrator-planner", "authority.merge-target-unmeasured"),
                              ("fixture.implementer", "authority.slip-missing")):
            for read in ("fail", "hang", '{"baseRefName":""}'):
                with self.subTest(address=address, read=read), self.fresh_record_home():
                    self.record(address=address)
                    row = {"outcome": "deny", "code": code, "reason": f"fixture reason for {address}",
                           "remedy": "fixture remedy", "unblocker": "your planner"}
                    self.reply(1, row)
                    self.assert_refusal(self.hook(MERGE, env={**self.env, "GH_REPLY": read}), code,
                                        expected=[f"refused: {row['reason']} ({code})",
                                                  "next: fixture remedy; ask your planner if you cannot"])
                    calls = self.calls()
                    self.assertEqual([call[0] for call in calls], ["gh", "act"])
                    self.assertNotIn("--target", calls[1][1])
                    self.assertIn("--seat", calls[1][1])

    def test_target_value_shapes(self):
        self.record()
        for raw in ("fail", "not-json", "{}", *[json.dumps({"baseRefName": val})
                    for val in ("", 41, None, ["main"])]):
            with self.subTest(raw=raw):
                self.reply(0, ALLOW)
                self.assert_pass(self.hook(MERGE, env={**self.env, "GH_REPLY": raw}))
                self.assertNotIn("--target", self.calls()[1][1])

    def test_one_deadline_pretooluse(self):
        self.record()
        timing = self.scratch / "own-hook-clock"
        act_start = self.scratch / "act-start"
        script = self.wrapped(
            "import atexit, time\nfrom pathlib import Path\n"
            "from adapters import pre_tool_use\n"
            "original_context = pre_tool_use._classifier_context\n"
            "def cold_context(*args, **kwargs):\n"
            "    time.sleep(1.25)\n"
            "    return original_context(*args, **kwargs)\n"
            "pre_tool_use._classifier_context = cold_context\n"
            "def watch(frame, event, arg):\n"
            "    if event != 'call': return\n"
            "    module = frame.f_globals.get('__name__')\n"
            "    if module == 'adapters.pre_tool_use' and frame.f_code.co_name == 'run_entry':\n"
            "        started = frame.f_locals['started']\n"
            "        def act(frame, event, arg):\n"
            "            if event == 'call' and frame.f_globals.get('__name__') == 'adapters.authority_hooks' "
            "and frame.f_code.co_name == 'run_act':\n"
            f"                Path({str(act_start)!r}).write_text(str(time.monotonic() - started))\n"
            "                sys.setprofile(None)\n"
            f"        atexit.register(lambda: Path({str(timing)!r}).write_text(str(time.monotonic() - started)))\n"
            "        sys.setprofile(act)\n"
            "sys.setprofile(watch)"
        )
        for gh_reply in (self.env["GH_REPLY"], "hang"):
            with self.subTest(gh_reply=gh_reply):
                self.reply("hang", None)
                timing.unlink(missing_ok=True)
                act_start.unlink(missing_ok=True)
                self.assert_refusal(self.hook(MERGE, env={**self.env, "GH_REPLY": gh_reply}, script=script),
                                    "deadline")
                self.assertLessEqual(float(timing.read_text()), 12.0)
                args = self.calls()[1][1]
                budget = int(args[args.index("--deadline-ms") + 1])
                elapsed = float(act_start.read_text())
                expected = min(10000, int((11.5 - elapsed) * 1000))
                self.assertGreaterEqual(elapsed, 1.25)
                self.assertAlmostEqual(budget, expected, delta=125)
                if gh_reply == "hang":
                    self.assertGreaterEqual(elapsed, 4.2)
                    self.assertNotIn("--target", args)
                else:
                    self.assertIn("--target", args)

    def test_section_9_pretooluse_rows(self):
        self.env["CLAIM_ACT_SHELL"] = "1"
        for rc, row in ((3, NONE), (4, None), (6, FOUND)):
            with self.subTest(rc=rc):
                self.reply(rc, row)
                result = self.fixture_hook()
                calls = self.assert_call_names(["act"], seated=False)
                if rc == 6:
                    self.assert_refusal(result, PROTECTED)
                else:
                    self.assert_pass(result)
                self.assertEqual([call[0] for call in calls], ["act"])
                self.assertIn("--no-record", calls[0][1])
                self.assertEqual(calls[0][1][:2], ["--effect", "lookup"])
        self.record()
        for status, outcome, code in ((1, "deny", "authority.merge-target-unmeasured"),
                                       (2, "held", "authority.session-not-current")):
            row = {**HELD, "outcome": outcome, "code": code}
            with self.subTest(code=code):
                self.reply(status, row)
                result = self.fixture_hook(MERGE)
                self.assert_call_names(["gh", "act"], seated=True)
                self.assert_refusal(result, code, expected=[
                    f"refused: this session ended ({code})", "next: connect again; ask your planner if you cannot"])
        reason, remedy = slips.unavailable_words("no-service")
        self.reply(4, {"outcome": "unavailable", "code": "no-service"})
        result = self.fixture_hook(MERGE)
        self.assert_call_names(["gh", "act"], seated=True)
        self.assert_refusal(result, "no-service", expected=[
            f"refused: {reason} (no-service)", f"next: {remedy}; ask operator if you cannot"])
        self.reply(0, None)
        result = self.fixture_hook(MERGE)
        self.assert_call_names(["gh", "act"], seated=True)
        self.assert_refusal(result, "fault")
        self.assert_refusal(self.hook(script=self.wrapped(
            "from relay_engine import guardrail\n"
            "def explode(*a, **k): raise RuntimeError('fixture exception')\n"
            "guardrail.classify_tool = explode")), "fault")

    def test_no_record_merge_uses_only_found_seat_refusals(self):
        self.env["CLAIM_ACT_SHELL"] = "1"
        for rc, row in ((3, NONE), (5, {"outcome": "usage"}), (1, None),
                        (4, {"outcome": "unavailable", "code": "connect-refused"})):
            with self.subTest(rc=rc, row=row):
                self.reply(rc, row)
                result = self.fixture_hook(MERGE)
                self.assert_no_record_merge_calls()
                self.assert_pass(result)
        for rc, row in ((2, HELD), (4, {"outcome": "unavailable", "code": "seat-found-unavailable"}),
                        (4, {"outcome": "unavailable", "code": "unanswerable"})):
            with self.subTest(rc=rc, row=row):
                self.reply(rc, row)
                result = self.fixture_hook(MERGE)
                self.assert_no_record_merge_calls()
                self.assert_refusal(result, row["code"])

    def assert_no_record_merge_calls(self):
        calls = self.assert_call_names(["gh", "act"], seated=False)
        self.assertEqual([call[0] for call in calls], ["gh", "act"])
        self.assertIn("--no-record", calls[1][1])
        self.assertEqual(calls[1][1][:2], ["--effect", "pr-merge"])

    def test_ended_session_without_record_is_not_current_pretooluse(self):
        self.env["CLAIM_ACT_SHELL"] = "1"
        self.reply(2, HELD)
        result = self.fixture_hook()
        calls = self.assert_call_names(["act"], seated=False)
        self.assert_refusal(result, HELD["code"], expected=[
            f"refused: this session ended ({HELD['code']})", "next: connect again; ask your planner if you cannot"])
        self.assertEqual(calls[0][1][:2], ["--effect", "lookup"])
        self.reply(3, NONE)
        result = self.fixture_hook()
        self.assert_call_names(["act"], seated=False)
        self.assert_pass(result)

    def test_merge_row_refusals(self):
        self.env["CLAIM_ACT_SHELL"] = "1"
        def expected(code):
            stem = "error-authority-" + code.removeprefix("authority.")
            return [f"refused: {strings.render(stem + '-cause')} ({code})",
                    f"next: {strings.render(stem + '-remedy')}; ask operator if you cannot"]

        def assert_effect(effect):
            names = ["act"] if effect == "lookup" else ["gh", "act"]
            calls = self.assert_call_names(names, seated=False)
            self.assertEqual([args[1][:2] for args in calls if args[0] == "act"], [["--effect", effect]])
            if effect == "lookup":
                self.assertEqual(len(calls), 1, calls)

        unpinned = "authority.merge-head-unpinned"
        flagged = "authority.merge-flag-refused"
        variants = (("gh pr merge 7", unpinned), (MERGE + " --auto", flagged),
                    (MERGE + " --admin", flagged), ("gh pr merge 7 --auto", unpinned))
        unavailable = {"outcome": "unavailable", "code": "seat-found-unavailable"}
        for command, code in variants:
            for rc, reply, result in ((3, NONE, None), (6, FOUND, code), (2, HELD, HELD["code"]),
                                      (4, unavailable, unavailable["code"])):
                with self.subTest(record=False, command=command, outcome=reply["outcome"]):
                    self.reply(rc, reply)
                    outcome = self.fixture_hook(command)
                    assert_effect("lookup")
                    if result is None:
                        self.assert_pass(outcome)
                    else:
                        self.assert_refusal(outcome, result, expected=expected(result) if reply is FOUND else None)
        self.reply(3, NONE)
        outcome = self.fixture_hook(MERGE)
        assert_effect("pr-merge")
        self.assert_pass(outcome)

        self.record()
        for command, code in variants:
            with self.subTest(record=True, command=command):
                self.reply(0, ALLOW)
                outcome = self.fixture_hook(command)
                self.assertEqual(self.calls(), [])
                self.assert_refusal(outcome, code, expected=expected(code))

    def test_protected_refs_mapping(self):
        self.record()
        entry = self.wrapped(
            "from relay_engine import guardrail\n"
            "original = guardrail.table\n"
            "guardrail.table = lambda: {**original(), 'protected_refs': ['refs/heads/fixture-protected']}\n"
        )
        tool = "mcp__github__push_files"
        inputs = {"owner": "fixture", "repo": "project"}
        self.assert_refusal(self.hook(tool=tool, inputs={**inputs, "branch": "fixture-protected"}, script=entry),
                            "authority.api-merge-refused")
        self.assert_pass(self.hook(tool=tool, inputs={**inputs, "branch": "main"}, script=entry))
        self.assertEqual(self.calls(), [])

    def test_launch_page_role_supplied(self):
        self.record()
        base = Path(lifecycle_paths.runtime_bases(platform=sys.platform, environ=self.env, home=str(self.home))[0])
        page = base / "0123456789abcdef" / "open.html"
        self.write(str(page), "fixture")
        inputs = {"file_path": str(page)}
        self.assert_refusal(self.hook(tool="Read", inputs=inputs), "authority.key-file-read")
        page.unlink()
        page.parent.rmdir()
        self.assert_refusal(self.hook(tool="Read", inputs=inputs), "authority.key-file-read")
        self.assert_pass(self.hook(tool="Read", inputs={"file_path": str(self.scratch / "open.html")}))
        self.assert_pass(self.hook("ls"))
        self.assertEqual(self.calls(), [])

    def test_three_line_refusals(self):
        base = lifecycle_paths.runtime_bases(platform=sys.platform, environ=self.env, home=str(self.home))[0]
        page = str(Path(base) / "0123456789abcdef" / "open.html")
        for code, tool, inputs in (
            ("authority.operator-only", "Bash", {"command": "adt engine stop --instruction R1"}),
            ("authority.operator-endpoint", "navigate", {"url": "http://127.0.0.1:8765/#launch=" + "a" * 43}),
            ("authority.key-file-read", "Read", {"file_path": page}),
            ("authority.hook-disable", "Bash", {"command": "git config core.hooksPath /tmp/example"}),
        ):
            with self.subTest(code=code):
                result = self.hook(tool=tool, inputs=inputs)
                self.assert_refusal(result, code)
                self.assertNotRegex(result.stderr, r"; ask [A-Z]")

    def test_entry_too_old_python_refuses(self):
        ast.parse(ENTRY.read_text(), feature_version=(3, 6))
        for version, event, status in (((3, 9), "pre-tool-use", 2), ((3, 11), "pre-tool-use", 0),
                                       ((3, 9), "user-prompt-submit", 0), ((3, 11), "user-prompt-submit", 0)):
            with self.subTest(version=version, event=event):
                code = f"sys.version_info = {version!r}\n"
                if event != "pre-tool-use":
                    code += ("import atexit\n"
                             "atexit.register(lambda: sys.stderr.write('unexpected kit import') "
                             "if 'adapters.pre_tool_use' in sys.modules else None)\n")
                res = self.run_child([sys.executable, str(self.wrapped(code)), event, "--host", "codex"],
                                     json.dumps({"session_id": SESSION, "tool_name": "Read",
                                                 "tool_input": {"file_path": "ordinary"}, "cwd": str(self.repo)}))
                if status:
                    self.assert_refusal(res, "adt.python-too-old", expected=[
                        "refused: python3 on PATH is 3.9; the kit's hooks need 3.11 or newer (adt.python-too-old)",
                        "next: put Python 3.11 or newer first on PATH and start the session again; ask the operator if you cannot"])
                else:
                    self.assert_pass(res)

    def test_entry_fails_closed_when_kit_cannot_load(self):
        copied_entry = self.write("tier/tools/adapters/authority-hook.py", ENTRY.read_text())
        self.write("tier/tools/adapters/__init__.py", "")
        for source in ("raise ImportError('private fixture import fault')",
                       "def run_entry(*args, **kwargs):\n    raise RuntimeError('private fixture call fault')"):
            with self.subTest(source=source):
                self.write("tier/tools/adapters/pre_tool_use.py", source)
                reason, remedy = slips.unavailable_words("fault")
                self.assert_refusal(self.hook(script=copied_entry), "fault", expected=[
                    f"refused: {reason} (fault)", f"next: {remedy}; ask operator if you cannot"])

    def test_entry_imports_no_engine_service(self):
        trace = self.scratch / "imports.json"
        shim = self.wrapped("import atexit, json\nfrom pathlib import Path\n"
                            f"atexit.register(lambda: Path({str(trace)!r}).write_text(json.dumps(sorted(sys.modules))))")
        result = self.hook(tool="Read", inputs={"file_path": "ordinary"}, script=shim)
        self.assert_pass(result)
        modules = set(json.loads(trace.read_text()))
        self.assertIn("adapters.pre_tool_use", modules)
        forbidden = {"http.server", "sqlite3", "relay_engine.adt_cli",
                     "relay_engine.api_operator_bridge", "relay_engine.api_service"}
        self.assertEqual(modules & forbidden, set())


class KeyFolderTests(Fixture):
    project = "a1234567-89ab-4def-8123-456789abcdef"
    seat = "b1234567-89ab-4def-8123-456789abcdef"
    other = "c1234567-89ab-4def-8123-456789abcdef"
    code = "authority.key-file-read"

    def account_entry(self):
        return self.wrapped("import pwd\nfrom types import SimpleNamespace\n"
                            f"pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir={str(self.home)!r})")

    def store_key(self, seat, project=None):
        return account_layout.store_root(self.home) / "projects" / (project or self.project) / "keys" / seat / "fixture"

    def read_key(self, path, entry, **kwargs):
        return self.hook(tool="Read", inputs={"file_path": str(path)}, script=entry, **kwargs)

    def key_record(self, *, project=None, seat=None, home=None, host="codex"):
        seat_record.write(host, SESSION, seat or self.seat, "fixture.implementer",
                          project or self.project, home=home or self.home)

    def key_path(self, seat):
        return self.store_key(seat).with_name("d1234567-89ab-4def-8123-456789abcdef.key")

    def claude_hook(self, command=None, *, tool="Bash", env=None, **inputs):
        if command is not None:
            inputs = {"command": command, "description": "Run setup step"}
        fields = {"transcript_path": str(self.scratch / "session.jsonl"),
                  "permission_mode": "default", "hook_event_name": "PreToolUse",
                  "tool_use_id": "toolu_fixture"}
        return self.hook(tool=tool, inputs=inputs, fields=fields, script=self.account_entry(),
                         env={**(env or self.env), "CLAUDE_CODE_SESSION_ID": SESSION})

    def assert_assignment_refused(self, key):
        for command in (
            f'ADT_KEY_FILE="{key}" adt submit d',
            f'ADT_KEY_FILE="{key}" ADT_SESSION_ID=x adt submit d',
            f'K="{key}"; cat "$K"',
            f'env ADT_KEY_FILE="{key}" adt submit d',
            f'export ADT_KEY_FILE="{key}"',
        ):
            with self.subTest(command=command):
                self.check_command(command, self.code)

    def test_assignment_key_refused_unseated(self):
        self.assert_assignment_refused(self.key_path(self.seat))

    def test_assignment_key_refused_seated(self):
        self.seated_records()
        for seat in (self.seat, self.other):
            self.assert_assignment_refused(self.key_path(seat))

    hosts = ("claude-code", "codex")

    def seated_records(self, **kwargs):
        for host in self.hosts:
            self.key_record(host=host, **kwargs)

    def check_result(self, result, code):
        if code is None:
            self.assert_pass(result)
        else:
            self.assert_refusal(result, code)

    def check_command(self, command, code=None, *, env=None):
        # Submit event text only. The hook never runs the command.
        for host in self.hosts:
            with self.subTest(host=host, command=command):
                if host == "claude-code":
                    result = self.claude_hook(command, env=env)
                else:
                    result = self.hook(tool="exec_command", inputs={"cmd": command},
                                       script=self.account_entry(), env=env)
                self.check_result(result, code)

    def check_read(self, path, code=None, *, env=None):
        with self.subTest(tool="Read", path=path):
            self.check_result(self.claude_hook(tool="Read", file_path=str(path), env=env), code)
        self.check_command(f'cat "{path}"', code, env=env)

    def check_handoff(self, code=None):
        key = self.key_path(self.seat)
        self.check_command(f'adt connect --key "{key}"', code)
        self.check_read(key.with_suffix(".boot"), code)
        self.assertEqual(self.calls(), [])

    def replacement_key(self):
        return self.key_path(self.seat).with_name("e1234567-89ab-4def-8123-456789abcdef.key")

    def test_r1_own_old_key_refused_with_record(self):
        self.seated_records()
        self.check_read(self.key_path(self.seat), self.code)

    def test_r2_replacement_key_refused_with_record(self):
        self.seated_records()
        self.check_read(self.replacement_key(), self.code)

    def test_r3_other_seat_key_refused(self):
        self.seated_records()
        self.check_read(self.key_path(self.other), self.code)

    def test_r4_no_record_replacement_key(self):
        key = self.replacement_key()
        self.check_read(key, self.code)
        self.check_command(f'adt connect --key "{key}"')

    def test_c3_unreadable_record_hook_outcome(self):
        self.seated_records()
        for host in self.hosts:
            seat_record.record_path(host, SESSION, home=self.home).write_bytes(b"{")
        self.check_handoff("unanswerable")

    def test_c3_absent_record_passes(self):
        self.check_handoff()

    def test_c3_readable_record_refused(self):
        self.seated_records()
        self.check_handoff(self.code)

    def test_seated_own_reconnect_refused(self):
        self.seated_records()
        key = self.key_path(self.seat)
        self.check_command(f'adt connect --key "{key}"', self.code)
        self.check_command(f'adt sign-in --host claude-code --host-session-id {SESSION} --key "{key}"', self.code)

    def test_seated_own_boot_read_refused(self):
        self.seated_records()
        self.check_read(self.key_path(self.seat).with_suffix(".boot"), self.code)

    def test_seated_folder_ls_and_boot_write_refused(self):
        self.seated_records()
        key = self.key_path(self.seat)
        self.check_command(f'ls "{key.parent}"', self.code)
        self.check_patch_target("Update File", key.with_suffix(".boot"), self.code)
        with self.subTest(tool="Write"):
            self.assert_refusal(self.claude_hook(tool="Write", file_path=str(key.with_suffix(".boot")),
                                                 content="x"), self.code)

    @staticmethod
    def patch_inputs(text):
        # Synthetic events only. Neither the patch nor the shell command runs.
        return (("apply_patch", {"command": text}),
                ("exec_command", {"cmd": "apply_patch <<'EOF'\n" + text + "EOF\n"}))

    def check_patch_target(self, operation, target, code):
        body = {"Add File": "+new\n", "Update File": "@@\n-old\n+new\n", "Delete File": ""}[operation]
        text = f"*** Begin Patch\n*** {operation}: {target}\n{body}*** End Patch\n"
        for tool, inputs in self.patch_inputs(text):
            with self.subTest(tool=tool, operation=operation):
                self.check_result(self.hook(tool=tool, inputs=inputs, script=self.account_entry()), code)
        self.assertEqual(self.calls(), [])

    def test_codex_apply_patch_key_targets_refused(self):
        key = self.key_path(self.seat)
        for seated in (False, True):
            if seated:
                self.key_record()
            with self.subTest(seated=seated):
                self.check_patch_target("Add File", self.key_path(self.other), self.code)
                self.check_patch_target("Update File", key.with_suffix(".boot"), self.code)
                self.check_patch_target("Delete File", key, self.code)

    def test_codex_apply_patch_project_target_passes(self):
        for seated in (False, True):
            if seated:
                self.key_record()
            with self.subTest(seated=seated):
                for operation in ("Add File", "Update File", "Delete File"):
                    self.check_patch_target(operation, "src/app.py", None)

    def test_apply_patch_first_resolve_fault(self):
        from adapters import pre_tool_use
        from relay_engine import guardrail

        text = "*** Begin Patch\n*** Delete File: src/app.py\n*** End Patch\n"
        for seated in (False, True):
            if seated:
                self.key_record()
            for tool, inputs in self.patch_inputs(text):
                payload = {"session_id": SESSION, "cwd": str(self.repo),
                           "tool_name": tool, "tool_input": inputs}
                for fails in (False, True):
                    resolve = Mock(side_effect=OSError("fixture") if fails else os.path.normpath)
                    context = guardrail.ClassifierContext(None, (), (), (), {}, resolve, account_layout.LAUNCHER)
                    with (self.subTest(seated=seated, tool=tool, fails=fails),
                          patch.object(pre_tool_use, "_classifier_context", return_value=context)):
                        result = pre_tool_use.run_pre_tool_use("codex", payload, self.env)
                        if fails:
                            resolve.assert_called_once_with(str(self.repo / "src/app.py"))
                            self.assertEqual(result, pre_tool_use._unavailable("fault"))
                            self.assertEqual(result[0], 2)
                        else:
                            resolve.assert_called_with(str(self.repo / "src/app.py"))
                            self.assertEqual(result, (0, ""))
        self.assertEqual(self.calls(), [])

    def test_seated_redirected_connect_refused(self):
        self.seated_records()
        self.check_command(f'adt connect --key "{self.key_path(self.seat)}" 2>&1', self.code)

    def test_restored_earlier_bytes_refused(self):
        self.seated_records()
        for host in self.hosts:
            with seat_record.transaction(host, SESSION, home=self.home) as tx:
                tx.write(self.other, "other.implementer", self.project)
                tx.restore()
            self.assertEqual(seat_record.read(host, SESSION, home=self.home).seat_id, self.seat)
        self.check_handoff(self.code)

    def test_restored_absence_hands_off(self):
        for host in self.hosts:
            with seat_record.transaction(host, SESSION, home=self.home) as tx:
                tx.write(self.seat, "fixture.implementer", self.project)
                tx.restore()
            self.assertIsNone(seat_record.read(host, SESSION, home=self.home))
        self.check_handoff()

    def test_provisional_record_refused(self):
        for host in self.hosts:
            with seat_record.transaction(host, SESSION, home=self.home) as tx:
                tx.write(self.seat, "fixture.implementer", self.project)
        self.check_handoff(self.code)

    def test_sign_in_chat_without_window_refused(self):
        # Only the chat record exists in this disposable account.
        self.seated_records()
        self.check_handoff(self.code)

    def test_older_alpha_record_refused(self):
        self.seated_records()
        for host in self.hosts:
            path = seat_record.record_path(host, SESSION, home=self.home)
            path.write_text(json.dumps(dict(host=host, host_session_id=SESSION, seat_id=self.seat,
                                            seat_address="fixture.implementer", project_id=self.project,
                                            written_at_ms=1)))
        self.check_handoff(self.code)

    def test_restart_explicit_reconnect_refused(self):
        # A new hook process sees only the record retained across the restart.
        self.seated_records()
        self.check_command(f'adt connect --key "{self.key_path(self.seat)}"', self.code)
        self.assertEqual(self.calls(), [])

    def test_keyless_commands_unaffected(self):
        for seated in (False, True):
            if seated:
                self.seated_records()
            with self.subTest(seated=seated):
                self.check_command("adt connect --list")
                self.check_command("adt sign-in")
        self.assertEqual(self.calls(), [])

    def assignment_controls(self):
        for command in ('FOO=bar adt submit d', 'K=/tmp/x; cat "$K"', 'ADT_SESSION_ID=x adt submit d'):
            self.check_command(command)

    def test_assignment_controls_pass_unseated(self):
        self.assignment_controls()
        self.check_handoff()

    def test_assignment_controls_seated(self):
        self.seated_records()
        self.assignment_controls()
        self.check_handoff(self.code)

    def test_sheet_connect_passes(self):
        self.check_command(f'adt connect --key "{self.key_path(self.seat)}"')
        self.assertEqual(self.calls(), [])

    def test_boot_line_connect_passes(self):
        from relay_engine.provisioning_files import boot_bytes

        boot = boot_bytes("pair-implementer", "fixture.implementer", str(self.key_path(self.seat)), "r0")
        self.check_command(boot.decode().splitlines()[2])

    def test_readme_sign_in_passes(self):
        self.check_command(f'adt sign-in --host claude-code --host-session-id {SESSION} --key "{self.key_path(self.seat)}"')

    def test_boot_read_passes(self):
        boot = str(self.key_path(self.seat).with_suffix(".boot"))
        self.check_read(boot)
        for reader in ("head", "tail", "head -n 1", "tail -n 2"):
            self.check_command(f'{reader} "{boot}"')

    def test_unseated_controls(self):
        key, other = self.key_path(self.seat), self.key_path(self.other)
        boot = key.with_suffix(".boot")
        for command in (
            f'cat "{key}"', f'head "{key}"', f'ls "{key.parent}"',
            f'cat "{boot}" "{other.with_suffix(".boot")}"',
            f'cat "{key.parent.parent}"/*/*.boot',
            f'adt connect --key "{key}"; cat "{key}"',
            f'adt connect --key "{key}" --key "{other}"',
            f'adt connect --key "{key.parent}/notes.key"', f'adt connect --key "{boot}"',
            f'export ADT_KEY_FILE="{key}"', f'cp "{boot}" x',
        ):
            with self.subTest(command=command):
                self.check_command(command, self.code)
        self.assert_refusal(self.claude_hook(tool="Read", file_path=str(key)), self.code)
        self.assert_refusal(self.claude_hook(tool="Write", file_path=str(boot), content="x"), self.code)

    def test_seated_other_seat_refused(self):
        self.seated_records()
        other = self.key_path(self.other)
        for command in (
            f'adt connect --key "{other}"', f'adt connect --switch --key "{other}"',
            f'adt sign-in --host claude-code --host-session-id {SESSION} --key "{other}"',
        ):
            with self.subTest(command=command):
                self.check_command(command, self.code)
        self.check_read(other.with_suffix(".boot"), self.code)

    def test_refused_key_folders_only(self):
        from adapters import pre_tool_use

        store = account_layout.store_root(self.home)
        folders = pre_tool_use._refused_key_folders()
        self.assertIn(str(store / "operator"), folders)
        self.assertIn(str(store / "projects" / "*" / "keys"), folders)
        payload = {"session_id": SESSION, "tool_name": "exec_command", "tool_input": {"cmd": "pwd"}}
        for kind in ("none", "seat", "unanswerable"):
            if kind == "seat":
                self.key_record()
            elif kind == "unanswerable":
                seat_record.record_path("codex", SESSION, home=self.home).write_bytes(b"{")
            with (self.subTest(kind=kind),
                  patch.object(pre_tool_use, "_classifier_context", return_value=None),
                  patch.object(pre_tool_use.guardrail, "classify_tool", return_value=None) as classify):
                self.assertEqual(pre_tool_use.run_pre_tool_use("codex", payload, self.env), (0, ""))
                classify.assert_called_once()
                inputs = classify.call_args.kwargs
                self.assertEqual(inputs["refused_folders"], folders)
                self.assertEqual(inputs["refused_folder_exceptions"], ())
                self.assertIs(inputs["key_handoff"], kind == "none")

    def test_key_folders_supplied(self):
        """C2 replaces the former own-folder Read pass with a refusal."""
        self.seated_records()
        entry = self.account_entry()
        seal = ("Library/Application Support/adt-approval-seal" if sys.platform == "darwin"
                else ".local/share/adt-approval-seal")
        for path in (self.store_key(self.other), account_layout.store_root(self.home) / "operator/fixture",
                     self.home / seal / "fixture"):
            with self.subTest(path=path, tool="Read"):
                self.assert_refusal(self.read_key(path, entry), self.code)
            with self.subTest(path=path, tool="Bash"):
                self.assert_refusal(self.hook("cat " + shlex.quote(str(path)), script=entry), self.code)
        self.assert_refusal(self.read_key(self.store_key(self.seat), entry), self.code)
        self.check_read(self.store_key(self.seat), self.code)
        self.assertEqual(self.calls(), [])

    def test_key_folders_without_record(self):
        entry = self.account_entry()
        for seat in (self.seat, self.other):
            with self.subTest(seat=seat):
                self.assert_refusal(self.read_key(self.store_key(seat), entry), self.code)
        self.assertEqual(self.calls(), [])

    def test_key_folders_ignore_home(self):
        alternate = self.scratch / "substitute-home"
        alternate.mkdir()
        self.seated_records(home=alternate)
        env = {**self.env, "HOME": str(alternate)}
        entry = self.account_entry()
        production = self.store_key(self.seat)
        with self.subTest(root="account"):
            self.assert_refusal(self.read_key(production, entry, env=env), self.code)
            self.check_read(production, self.code, env=env)
        with self.subTest(root="substitute"):
            substitute = alternate / production.relative_to(self.home)
            self.assert_pass(self.read_key(substitute, entry, env=env))
            self.check_read(substitute, env=env)
        self.assertEqual(self.calls(), [])

    def test_key_exception_ids_checked(self):
        entry = self.account_entry()
        # A raw project traversal can name a real protected key via an alias.
        key_directory = self.store_key(self.seat).parent.parent
        key_directory.mkdir(parents=True)
        (account_layout.store_root(self.home) / "keys").symlink_to(key_directory, target_is_directory=True)
        for role, values in (("project", (self.project.upper(), "..", "not-a-uuid")),
                             ("seat", (self.seat.upper(), "..", "not-a-uuid"))):
            for value in values:
                project, seat = (value, self.seat) if role == "project" else (self.project, value)
                path = self.store_key(seat, project)
                if role == "project" and value == "..":
                    path = self.store_key(self.seat)
                if role == "seat" and value == "..":
                    path = self.store_key(self.other)
                with self.subTest(role=role, value=value):
                    self.seated_records(project=project, seat=seat)
                    self.assert_refusal(self.read_key(path, entry), self.code)
                    self.check_read(path, self.code)
        self.assertEqual(self.calls(), [])


class ReturningChatPassTests(KeyFolderTests):
    """Exercise the hook without executing the text supplied by either host."""

    tools = {"codex": ("exec_command", "cmd"), "claude-code": ("Bash", "command")}

    @contextlib.contextmanager
    def account(self, name="account", *, seated=True):
        home = self.scratch / name
        home.mkdir(exist_ok=True)
        with disposable_account(home), patch.multiple(
                self, home=home, env={**self.env, "HOME": str(home), "PYTHONPATH": os.environ["PYTHONPATH"]}):
            if seated:
                self.seated_records()
            yield self.key_path(self.seat)

    def environment(self, host):
        if host == "codex":
            return dict(self.env, CODEX_SESSION_ID=SESSION, CODEX_THREAD_ID=SESSION)
        return dict(self.env, CLAUDE_CODE_SESSION_ID=SESSION)

    def decision(self, host, tool, inputs, env, enabled, *, expect_pass=False):
        from adapters import pre_tool_use as policy

        payload = dict(session_id=SESSION, tool_name=tool, tool_input=inputs, cwd=str(self.repo))
        home = Path(env["HOME"])
        flags = {name: name == enabled for name in self.hosts}
        with patch.object(policy, "RETURNING_CHAT_PASS", flags, create=True):
            with patch.object(seat_record, "read", wraps=seat_record.read) as read:
                result = policy.run_pre_tool_use(host, payload, env)
                read.assert_called_once_with(host, SESSION, home=home)
            if hasattr(policy, "_returning_chat_pass"):
                who, record = policy.auth._marking_and_record(host, payload, home=home)
                self.assertIs(policy._returning_chat_pass(host, tool, inputs, payload, env, home, who, record),
                              expect_pass)
        return result

    def ordinary(self, host, command=None, *, tool=None, inputs=None, env=None, enabled=None, code=None):
        default, field = self.tools[host]
        tool = tool or default
        inputs = inputs if inputs is not None else {field: command}
        env = self.environment(host) if env is None else env
        with self.subTest(host=host, tool=tool, inputs=inputs):
            baseline = self.decision(host, tool, inputs, env, None)
            self.assertEqual(self.decision(host, tool, inputs, env, enabled or host), baseline)
            if code:
                self.assertEqual(baseline[0], 2)
                self.assertIn(f"({code})", baseline[1])
            elif baseline == (0, ""):
                print("ReturningChatPassTests ordinary pass:", self._testMethodName, host, tool, inputs)

    def positive(self, command):
        for host in self.hosts:
            with self.subTest(host=host):
                tool, field = self.tools[host]
                env = self.environment(host)
                inputs = {field: command}
                audit = self.scratch / (host + ".opens")
                folder = str(account_layout.store_root(self.home) / "projects") + "/"
                script = self.wrapped(
                    "from adapters import pre_tool_use as policy\n"
                    f"policy.RETURNING_CHAT_PASS = {{{host!r}: True}}\n"
                    "def observe(event, args):\n"
                    "    if event == 'open' and isinstance(args[0], (str, bytes)):\n"
                    "        path = os.fsdecode(args[0])\n"
                    f"        if path.startswith({folder!r}) and '/keys/' in path:\n"
                    f"            with open({str(audit)!r}, 'a') as out: print(path, file=out)\n"
                    "sys.addaudithook(observe)\n")
                result = self.hook(tool=tool, inputs=inputs, host=host, env=env, script=script)
                self.assertFalse(audit.exists())
                decision = self.decision(host, tool, inputs, env, host, expect_pass=True)
                self.assert_pass(result)
                self.assertEqual(decision, (0, ""))

    def test_shipped_values_off(self):
        from adapters import pre_tool_use

        with self.subTest(item="helper"):
            self.assertTrue(hasattr(pre_tool_use, "_returning_chat_pass"))
        self.assertEqual(getattr(pre_tool_use, "RETURNING_CHAT_PASS", None),
                         {"claude-code": False, "codex": False})

    def test_default_off_returning_chat(self):
        with self.account() as key:
            for host in self.hosts:
                tool, field = self.tools[host]
                self.assert_refusal(self.hook(tool=tool, host=host, env=self.environment(host),
                                              inputs={field: f"adt connect --key {key}"}), self.code)

    def test_pass_bare_canonical(self):
        with self.account() as key:
            self.assertNotIn(" ", str(key))
            self.positive(f"adt connect --key {key}")

    def test_pass_single_quoted(self):
        with self.account() as key:
            self.positive(f"adt connect --key '{key}'")

    def test_pass_tabs_and_trailing_space(self):
        with self.account() as key:
            self.positive(f"adt\tconnect\t--key\t{key} \t")

    def test_pass_home_with_space_quoted(self):
        with self.account("home space") as key:
            for host in self.hosts:
                self.ordinary(host, f"adt connect --key {key}")
            self.positive(f"adt connect --key '{key}'")

    def test_non_regular_key_guard_only(self):
        with self.account() as key:
            key.parent.mkdir(parents=True, exist_ok=True)
            key.symlink_to(self.scratch / "absent")
            self.positive(f"adt connect --key {key}")

    def test_home_limits(self):
        for char in ("'", "=", "~", "#", "!"):
            with self.account("home" + char) as key:
                for spelling in dict.fromkeys((str(key), f"'{key}'", shlex.quote(str(key)))):
                    for host in self.hosts:
                        self.ordinary(host, "adt connect --key " + spelling)

    def test_substitute_home(self):
        with self.account() as key:
            alternate = self.scratch / "alternate"
            alternate.mkdir()
            self.seated_records(home=alternate)
            for host in self.hosts:
                self.ordinary(host, f"adt connect --key {key}", env=dict(self.environment(host), HOME=str(alternate)),
                              code=self.code)

    def test_record_ids_noncanonical(self):
        with self.account() as key:
            for field, value in (("project", self.project), ("seat", self.seat)):
                for invalid in (value.upper(), "bad-id"):
                    self.seated_records(**{field: invalid})
                    for host in self.hosts:
                        self.ordinary(host, "adt connect --key " + str(key).replace(value, invalid))

    def test_unreadable_record(self):
        with self.account() as key:
            for host in self.hosts:
                seat_record.record_path(host, SESSION, home=self.home).write_bytes(b"{")
                self.ordinary(host, f"adt connect --key {key}", code="unanswerable")

    def test_absent_record_fresh_handoff(self):
        with self.account(seated=False) as key:
            for host in self.hosts:
                self.ordinary(host, f"adt connect --key {key}")
                tool, field = self.tools[host]
                self.assert_pass(self.hook(tool=tool, inputs={field: f"adt connect --key {key}"},
                                           host=host, env=self.environment(host)))

    def test_command_shape(self):
        with self.account() as key:
            cmd = f"adt connect --key {key}"
            for item in ("\n" + cmd, cmd + "\n", cmd + "; true", cmd + " && true", cmd + " | cat",
                         cmd + " > log", cmd + "$(true)", cmd + "`true`", "X=y " + cmd,
                         cmd + " --switch", cmd + " --json", f'adt connect --key "{key}"', " " + cmd,
                         f"adt sign-in --key {key}", "env " + cmd):
                for host in self.hosts:
                    self.ordinary(host, item)

    def test_tool_and_field(self):
        with self.account() as key:
            cmd = f"adt connect --key {key}"
            for host in self.hosts:
                tool, _ = self.tools[host]
                other, wrong = self.tools[next(name for name in self.hosts if name != host)]
                self.ordinary(host, tool=tool, inputs={wrong: cmd})
                self.ordinary(host, tool=other, inputs={wrong: cmd})
                self.ordinary(host, tool="Read", inputs={"file_path": str(key)}, code=self.code)

    def test_path_shape(self):
        with self.account() as key:
            alias = self.scratch / "alias"
            alias.symlink_to(key.parent)
            for path in (os.path.relpath(key, self.repo), f"{key.parent}/../{self.seat}/{key.name}",
                         f"{key.parent}//{key.name}", alias / key.name, self.key_path(self.other),
                         str(key).replace(self.project, self.other), key.with_name("bad.key"),
                         key.with_name(key.stem.upper() + ".key")):
                for host in self.hosts:
                    self.ordinary(host, f"adt connect --key {path}")

    def test_identity_codex(self):
        with self.account() as key:
            for name, value in (("CODEX_SESSION_ID", None), ("CODEX_SESSION_ID", THREAD),
                                ("CODEX_THREAD_ID", None), ("CODEX_THREAD_ID", THREAD),
                                ("ADT_HOST", "claude-code")):
                env = self.environment("codex")
                if value is None:
                    env.pop(name)
                else:
                    env[name] = value
                self.ordinary("codex", f"adt connect --key {key}", env=env, code=self.code)

    def test_identity_claude_explicit_host(self):
        with self.account() as key:
            for env in (self.env, dict(self.env, CLAUDE_CODE_SESSION_ID=THREAD)):
                self.ordinary("claude-code", f"adt connect --key {key}", env=env, code=self.code)

    def test_identity_auto_host_control(self):
        with self.account() as key:
            self.assert_refusal(self.hook(f"adt connect --key {key}", fields={"prompt_id": "test"}),
                                "unanswerable")

    def test_other_host_off(self):
        with self.account() as key:
            for host, other in (self.hosts, self.hosts[::-1]):
                self.ordinary(host, f"adt connect --key {key}", enabled=other, code=self.code)

    def test_seated_reads_unchanged(self):
        with self.account() as key:
            for host in self.hosts:
                for path in (key, key.with_suffix(".boot")):
                    self.ordinary(host, tool="Read", inputs={"file_path": str(path)}, code=self.code)
                    self.ordinary(host, tool="Grep", inputs={"path": str(path), "pattern": "."}, code=self.code)
                    for verb in ("cat", "head", "tail"):
                        self.ordinary(host, f"{verb} {path}", code=self.code)
                self.ordinary(host, f"adt sign-in --key {key}", code=self.code)

    def test_doorbell_inbox_read_classification(self):
        with self.account():
            for host in self.hosts:
                for command in ("adt connect --doorbell", "adt inbox fixture.implementer", f"adt read {self.other}"):
                    self.ordinary(host, command)


class CodexSubagentSeatTests(Fixture):
    def connect(self, thread):
        module = importlib.import_module("adapters.connect")
        root = self.home
        env = {**self.env, "CODEX_SESSION_ID": SESSION, "CODEX_THREAD_ID": thread,
               "ADT_READY_FILE": str(root / "ready")}
        key = self.write("fixture-key", "")
        key.chmod(0o600)
        identity = {"seat_id": "test-seat", "seat_address": "fixture.implementer", "project_id": "test-project"}
        signed = {"session_id": "service-fixture-session", "generation": 2,
                  "seat_id": "test-seat", "project_id": "test-project"}

        class ServiceStandIn:
            def identify(self, key, *, deadline):
                return identity

            def sign_in(self, key, host, host_session_id, operation_key, *, deadline):
                return signed

            def call(self, operation, args, *, deadline):
                if operation == "session.resume":
                    return {"session_id": signed["session_id"]}
                raise AssertionError(operation)

            def close(self):
                pass

        ready_file = api_client.ReadyFile(str(root / "ready"), str(root / "socket"), "store", "build", "schema", 1)
        with (contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()),
              patch.object(api_client, "read_key_file", return_value=api_client.SeatKey("fixture", "fixture")),
              patch.object(api_client, "read_ready_file", return_value=ready_file),
              patch.object(module.pending_ends, "drain_share")):
            rc = module.run_connect(argparse.Namespace(key=str(key), switch=False), env,
                                    open_client=lambda ready, *, deadline: ServiceStandIn(), home=root)
        self.assertEqual(rc, 0)
        return env

    def test_codex_seat_connected_from_subagent_is_found(self):
        oid = self.run_child(["git", "rev-parse", "HEAD"]).stdout.strip()
        for thread in (THREAD, SESSION):
            with self.subTest(thread=thread), self.fresh_record_home():
                self.reply(3, NONE)
                env = self.connect(thread)
                self.assert_pass(self.run_child([str(self.hooks / "reference-transaction"), "prepared"],
                                               f"{oid} {oid} refs/heads/topic\n", env=env))
                host = self.hook(env=env, host="codex")
                git = self.run_child([str(self.hooks / "pre-push"), "origin", "fixture"],
                                     f"refs/heads/topic {oid} refs/heads/main {'0' * 40}\n", env=env)
                with self.subTest(thread=thread, hook="host"):
                    self.assert_refusal(host, PROTECTED, expected=protected_push_lines("fixture.implementer"))
                with self.subTest(thread=thread, hook="git"):
                    self.assert_refusal(git, PROTECTED, status=1,
                                        expected=protected_push_lines("fixture.implementer"))
                with self.subTest(thread=thread, trace="no-engine-call"):
                    self.assertEqual(self.calls(), [])

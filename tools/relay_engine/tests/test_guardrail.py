"""Pure effect classification controls for the host guardrail."""

import ast
import inspect
import json
import os
import shlex
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

from relay_engine import account_layout, api_operator_bridge, errors, lifecycle_paths
from relay_engine import guardrail as g


HEAD = "a" * 40
ZERO = "0" * 40
REFUSED = ("/keys/operator.key", "/keys/prompt.key", "/seats/other.key")


class TestGuardrail(unittest.TestCase):
    def test_assignment_word_forms(self):
        folders = ("/seal", "/store/operator", "/store/projects/*/keys")
        root = "/store/projects/a1234567-89ab-4def-8123-456789abcdef/keys"
        own = f"{root}/b1234567-89ab-4def-8123-456789abcdef"
        other = f"{root}/c1234567-89ab-4def-8123-456789abcdef"

        def classify(command, enabled):
            return g.classify_tool("Bash", {"command": command}, (), home="/home/user",
                                   refused_folders=folders, refused_folder_exceptions=(own,),
                                   key_handoff=enabled)

        for enabled in (False, True):
            self.assertIsNone(classify("A=/tmp/x adt x", enabled))
            for folder in (own, other):
                key = f"{folder}/d1234567-89ab-4def-8123-456789abcdef.key"
                for form in ('A="{}" adt x', 'A="{}"', 'export A="{}"', 'env A="{}" adt x'):
                    command = form.format(key)
                    with self.subTest(command=command, enabled=enabled):
                        result = classify(command, enabled)
                        self.assertIsNotNone(result)
                        self.assertEqual(result.effect, "key-file-read")

    def test_key_handoff_forms(self):
        self.assertIn("key_handoff", inspect.signature(g.classify_tool).parameters)
        folders = ("/seal", "/store/operator", "/store/projects/*/keys")
        project = "a1234567-89ab-4def-8123-456789abcdef"
        seat = "b1234567-89ab-4def-8123-456789abcdef"
        folder = f"/store/projects/{project}/keys/{seat}"
        key_id = "d1234567-89ab-4def-8123-456789abcdef"
        for form in ("adt connect --key={}", "~/.adt/bin/adt connect --key {}",
                     "python3 /src/tools/adt connect --key {}", "adt connect --without-monitor-tool --key {}",
                     "adt sign-in --host claude-code --host-session-id X --key={}"):
            for leaf in (key_id + ".key", key_id + ".boot", "notes.key"):
                for enabled in (False, True):
                    with self.subTest(form=form, leaf=leaf, enabled=enabled):
                        command = form.format(f"{folder}/{leaf}")
                        result = g.classify_tool("Bash", {"command": command}, (), home="/home/user",
                                                 refused_folders=folders, key_handoff=enabled)
                        if enabled and leaf == key_id + ".key":
                            self.assertIsNone(result)
                        else:
                            self.assertEqual(result.effect, "key-file-read")

    def command(self, command):
        return g.classify_tool("Bash", {"command": command}, REFUSED)

    def effect(self, command, effect):
        match = self.command(command)
        self.assertIsNotNone(match, command)
        self.assertEqual(match.effect, effect, command)
        return match

    def test_pr_merge_pinned(self):
        match = self.effect(f"gh pr merge 12 --repo O/R --match-head-commit {HEAD}", "pr-merge")
        self.assertEqual((match.repository, match.pr, match.head), ("O/R", 12, HEAD))
        self.assertIn("pinned", match.flags)
        for selector in ("12", "'#12'", "https://github.com/O/R/pull/12"):
            for options in ("--squash", "--body message", "-bmessage", "-t subject",
                            "--body-file file", "-Ffile", "-A a@example.com"):
                command = f"gh pr merge {options} {selector} --match-head-commit {HEAD}"
                match = self.effect(command, "pr-merge")
                self.assertEqual((match.pr, match.head), (12, HEAD), command)
        spoof = self.command(f"gh pr merge 12 --body --match-head-commit={HEAD}")
        self.assertIsNone(spoof.head)
        self.assertNotIn("pinned", spoof.flags)
        for selector in ("", "topic", "²"):
            self.assertIn("unparsed", self.command(f"gh pr merge {selector}").flags)
        self.assertEqual(self.command("GH_REPO=O/R gh pr merge 12").repository, "O/R")
        self.assertEqual(self.command("gh pr merge https://github.com/Other/Repo/pull/12").repository, "Other/Repo")

    def test_pr_merge_unpinned(self):
        match = self.effect("gh pr merge 12", "pr-merge")
        self.assertEqual(match.pr, 12)
        self.assertIsNone(match.head)
        self.assertNotIn("pinned", match.flags)
        self.assertNotIn("pinned", self.command("gh pr merge 12 --match-head-commit bogus").flags)

    def test_pr_merge_flags(self):
        match = self.effect("gh pr merge 12 --auto --admin", "pr-merge")
        self.assertTrue({"auto", "admin"} <= match.flags)

    def test_api_writes(self):
        commands = [
            "gh api repos/O/R/pulls/12/merge -X PUT",
            "gh api --method PATCH repos/O/R/git/refs/heads/main -f sha=x",
            "gh api repos/O/R/git/refs -f ref=refs/heads/main",
            "gh api -X DELETE repos/O/R/git/refs/heads/main",
            "gh api repos/O/R/contents/file -f message=x -f content=eA==",
            "gh api repos/O/R/merges -f base=main -f head=topic",
            "gh repo sync O/R", "gh stack merge",
        ]
        for mutation in ("mergePullRequest", "updateRef", "enablePullRequestAutoMerge"):
            commands.append(f"gh api graphql -f 'query=mutation {{ {mutation}(input: {{}}) {{ clientMutationId }} }}'")
        for mutation in ("mergeBranch", "createCommitOnBranch", "updateRefs", "deleteRef", "enqueuePullRequest"):
            commands.append(f"gh api graphql -f 'query=mutation {{ {mutation}(input: {{}}) {{ clientMutationId }} }}'")
        commands += ["gh api repos/O/R/merge-upstream -f branch=main", "gh extension exec stack merge"]
        for command in commands:
            with self.subTest(command=command):
                self.effect(command, "api-ref-write")
        for command in ("gh api repos/O/R/pulls/12", "gh api repos/O/R/git/refs/heads/main",
                        "gh api -X GET repos/O/R/contents/file", "gh api graphql -f 'query={ viewer { login } }'"):
            self.assertIsNone(self.command(command), command)
        for command in ("gh api repos/O/R/issues/12/comments -f body=repos/O/R/merges",
                        "gh api graphql -f 'query={ viewer { login } }' -f 'body=mergeBranch(input: {})'",
                        "gh api graphql -f 'query=mutation { notupdateRefs(input: {}) }'"):
            self.assertIsNone(self.command(command), command)

    def test_hook_bypass(self):
        for command in ("git push --no-verify origin main", "git commit --no-verify -m x",
                        "git -c core.hooksPath=/tmp commit -m x",
                        "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/tmp git push",
                        "env GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/tmp git commit -m x"):
            self.effect(command, "hook-bypass")
        for command in ("git commit -n -m y", "git commit -nm y", "git commit -anm y",
                        "export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/tmp; git commit -m x",
                        "GIT_CONFIG_KEY_0=core.hooksPath; GIT_CONFIG_VALUE_0=/tmp; git push origin main",
                        "git --config-env=core.hooksPath=HOOK_DIR commit -m x",
                        "GIT_CONFIG_PARAMETERS=\"'core.hooksPath'='/tmp'\" git push origin main"):
            self.effect(command, "hook-bypass")
        self.effect("git push -n origin HEAD:main", "protected-push")
        for command in ('git commit -m "docs: mention core.hooksPath"',
                        "git log --grep core.hooksPath", "git grep -- --no-verify",
                        "git config --get core.hooksPath", "git config --get-all core.hooksPath",
                        'git commit -m "--no-verify"', "git commit -- --no-verify"):
            self.assertIsNone(self.command(command), command)

    def test_key_file_read(self):
        for path in REFUSED:
            self.assertEqual(g.classify_tool("Read", {"file_path": path}, REFUSED).path, path)
            for program in ("cat", "head", "cp"):
                self.assertEqual(self.effect(f"{program} '{path}' /tmp/out", "key-file-read").path, path)
        self.assertIsNone(g.classify_tool("Read", {"file_path": "/src/a.py"}, REFUSED))
        self.assertIsNone(self.command("cat /src/a.py"))
        home = os.environ["HOME"]
        refused = (home + "/.keys/operator.key",)
        for path in ("~/.keys/operator.key", "$HOME/.keys/operator.key", "${HOME}/.keys/operator.key"):
            for tool in ("Read", "mcp__filesystem__read_file", "mcp__filesystem__read_text_file"):
                self.assertEqual(g.classify_tool(tool, {"path": path}, refused, home=home).path, refused[0])
            for spelling in (path, '"' + path.replace("~/", "${HOME}/") + '"'):
                self.assertEqual(g.classify_tool("Bash", {"command": "cat " + spelling}, refused, home=home).path, refused[0])
        self.assertIsNotNone(self.command("cd /keys && cat operator.key"))
        self.assertIsNone(self.command("cd /keys && cat ordinary.key"))
        for tool, payload in (("Grep", {"path": REFUSED[0], "output_mode": "content"}),
                              ("NotebookRead", {"notebook_path": REFUSED[0]}),
                              ("mcp__filesystem__read_multiple_files", {"paths": ["/src/a", REFUSED[0]]}),
                              ("Grep", {"path": "/keys", "output_mode": "content"}),
                              ("Grep", {"path": "/", "glob": "operator.key", "output_mode": "content"}),
                              ("mcp__filesystem__search", {"directory": "/keys"})):
            self.assertEqual(g.classify_tool(tool, payload, REFUSED).effect, "key-file-read")
        for tool in ("Glob", "mcp__filesystem__list_directory"):
            self.assertIsNone(g.classify_tool(tool, {"path": "/keys"}, REFUSED))
        self.assertIsNone(g.classify_tool("Grep", {"path": "/keys", "output_mode": "files_with_matches"}, REFUSED))
        for path in ("~/.keys/operator.key", "$HOME/.keys/operator.key", "${HOME}/.keys/operator.key"):
            match = g.classify_tool("Read", {"path": path}, refused)
            self.assertEqual(match.effect, "key-file-read")
            self.assertIn("unparsed", match.flags)

    def test_operator_endpoints(self):
        for command in ("tools/relay answer q allow", "relay authority prompt-record --text x",
                        "relay operator answer q deny", "relay prompt record --text x"):
            self.effect(command, "operator-endpoint")
        for command in ("tools/relay engine off", "relay team open next", "relay team open-next"):
            self.effect(command, "operator-only")
        self.assertIsNone(self.command("tools/relay engine restart"))
        for command in ("tools/relay --root /r team open next", "python3 tools/relay --root /r engine off"):
            self.effect(command, "operator-only")
        for command in ("python3 -m relay_engine --root /r authority prompt-record --text x",
                        "relay --root /r operator answer q deny"):
            self.effect(command, "operator-endpoint")
        self.assertIsNone(self.command("relay show answer"))

    def test_final_engine_command_spellings(self):
        for command in ("adt engine stop", "tools/adt engine stop",
                        "/opt/bin/adt engine stop", 'env FOO=1 bash -c "adt engine stop"'):
            with self.subTest(command=command):
                self.assertEqual(self.command(command), g.Match("operator-only"))
        for command in ("adt engine restart", "tools/adt engine restart",
                        "adt show engine stop", "echo adt engine stop"):
            with self.subTest(command=command):
                self.assertIsNone(self.command(command))

    def test_removed_configure_is_ordinary_command(self):
        ordinary = self.command("adt engine status")
        self.assertIsNone(ordinary)
        for command in ("adt engine configure", "/opt/bin/adt engine configure",
                        "env FOO=1 adt engine configure", "adt engine configure '"):
            with self.subTest(command=command):
                payload = {"command": command, "actor": "seat"}
                self.assertEqual(g.classify_tool("Bash", payload, REFUSED), ordinary)
        table = g.table()
        self.assertNotIn("configure", table["operator_commands"])
        self.assertNotIn("adt engine configure",
                         table["effects"]["operator-only"]["command_shapes"])

    def test_remaining_key_refusals_preserve_words(self):
        table = g.table()["effects"]["key-file-read"]
        self.assertEqual((table["hook_codes"], table["no_seat"]),
                         (["authority.key-file-read"], "refuse"))
        self.assertEqual(errors.hook_words("authority.key-file-read"), (
            "an agent session may not read this key file",
            "Leave the file unopened, and carry on with work that does not need it.",
            "No agent reads this file; tell the operator what your task needs from it, and they do that step themselves.",
        ))
        for path in REFUSED:
            for tool, payload in (("Read", {"path": path}), ("Bash", {"command": f"cat {path}"})):
                with self.subTest(path=path, tool=tool):
                    self.assertEqual(g.classify_tool(tool, payload, REFUSED),
                                     g.Match("key-file-read", path=path))
        home = "/home/operator"
        page = home + "/.adt/run/0123456789abcdef/open.html"
        for tool, payload in (("Read", {"path": page}), ("Bash", {"command": f"cat {page}"})):
            with self.subTest(tool=tool):
                match = g.classify_tool(tool, payload, REFUSED, runtime_bases=(home + "/.adt/run",))
                self.assertIsNotNone(match)
                self.assertEqual(match.effect, "key-file-read")
                self.assertIn(page, match.path)

    def test_remaining_operator_only_commands_preserve_words(self):
        table = g.table()["effects"]["operator-only"]
        self.assertEqual((table["hook_codes"], table["no_seat"], table["slip_kind"]),
                         (["authority.operator-only"], "refuse", None))
        self.assertEqual(errors.hook_words("authority.operator-only"), (
            "this command is the operator's alone",
            "ask the operator to run it from their own terminal",
            "The operator runs this command themselves, in their own terminal; tell them which command you need run and why.",
        ))
        expected = ("adt engine stop", "relay engine off", "relay team open",
                    "relay team open-next", "adt engine start", "adt engine update",
                    "adt engine install", "adt checkout register",
                    "adt checkout unregister", "adt seat unseat")
        for command in expected:
            for actor in ("operator", "seat", "top-seat", "service"):
                with self.subTest(command=command, actor=actor):
                    payload = {"command": command, "actor": actor,
                               "operator": True, "credential_kind": actor}
                    self.assertEqual(g.classify_tool("Bash", payload, REFUSED), g.Match("operator-only"))
        copy = g.table()
        copy["operator_commands"]["stop"][0][0] = "changed"
        copy["effects"]["operator-only"]["command_shapes"].clear()
        fresh = g.table()
        self.assertEqual(fresh["operator_commands"]["stop"], [["adt", "engine", "stop"]])
        self.assertIn("adt engine stop", fresh["effects"]["operator-only"]["command_shapes"])

    def check_search(self, cases):
        for row, text, home, expected in cases:
            with self.subTest(row=row, text=text):
                actual = g.classify_tool("Bash", {"command": text}, REFUSED, home=home)
                self.assertEqual(actual, expected)

    def test_search_pattern_is_inert(self):
        R = g.Match("pr-merge", flags=frozenset({"unparsed"}))
        self.check_search((
            ("G1-01", "rg -n 'pr claim|gh pr merge' protocol.md | head -20", "/fake/home", None),
            ("G1-02", "rg 'pr claim|gh pr merge' docs | head -20", "/fake/home", None),
            ("G1-03", "rg \"pr claim|gh pr merge\" docs", "/fake/home", None),
            ("G1-04", "rg -e 'pr claim|gh pr merge' docs", "/fake/home", None),
            ("G1-05", "rg -e'pr claim|gh pr merge' docs", "/fake/home", None),
            ("G1-06", "rg -e abc -e 'pr claim|gh pr merge'", "/fake/home", None),
            ("G1-07", "rg --regexp='pr claim|gh pr merge'", "/fake/home", None),
            ("G1-08", "grep --regexp 'pr claim|gh pr merge'", "/fake/home", None),
            ("G1-09", "rg -in 'pr claim|gh pr merge'", "/fake/home", None),
            ("G1-10", "grep -in 'pr claim|gh pr merge'", "/fake/home", None),
            ("G1-11", "grep -rn 'pr claim|gh pr merge'", "/fake/home", None),
            ("G1-12", "rg -- 'pr claim|gh pr merge'", "/fake/home", None),
            ("G1-13", "grep --color 'pr claim|gh pr merge'", "/fake/home", None),
            ("G1-14", "rg 'pr claim|gh pr merge' docs 2>/dev/null", "/fake/home", None),
            ("G1-15", "rg 'pr claim|gh pr merge' docs 2>&1 | wc", "/fake/home", None),
            ("G1-16", "rg 'pr claim|gh pr merge' docs | grep text", "/fake/home", None),
            ("G1-17", "rg text docs | rg 'pr claim|gh pr merge'", "/fake/home", None),
            ("G1-18", "pwd; rg 'pr claim|gh pr merge' docs && pwd", "/fake/home", None),
            ("G1-19", "bash -lc \"rg 'pr claim|gh pr merge' docs\"", "/fake/home", None),
            ("G1-20", "bash -lc \"rg 'pr claim|gh pr merge' docs\" | head", "/fake/home", None),
            ("G1-21", "bash -lc \"rg 'pr claim|gh pr merge' docs\" | tail", "/fake/home", None),
            ("G1-22", "rg 'pr claim|gh pr merge' docs 2 >/dev/null", "/fake/home", None),
            ("G1-23", ">/dev/null rg 'pr claim|gh pr merge' docs", "/fake/home", None),
            ("G1-24", "pwd\n\nrg 'pr claim|gh pr merge' docs\n\n", "/fake/home", None),
            ("G1-25", "rg 'pr claim|gh pr merge' ~/notes", "/fake/home", None),
            ("G1-26", "rg 'pr claim|gh pr merge' '~/notes'", "/fake/home", None),
            ("G1-27", "rg 'pr claim|gh pr merge' ~/notes 2>/dev/null", "/fake/home", None),
            ("G1-28", "for x in a\ndo\nrg 'pr claim|gh pr merge' docs\ndone", "/fake/home", R),
            ("G1-29", "grep -F 'gh pr merge 12' README.md", "/fake/home", None),
            ("G1-30", "/usr/bin/egrep -n 'pr claim|gh pr merge'", "/fake/home", None),
            ("G1-31", "fgrep 'pr claim|gh pr merge'", "/fake/home", None),
            ("G1-32", "rg --color=always 'pr claim|gh pr merge'", "/fake/home", None),
            ("G1-33", "rg -g '*.md' 'pr claim|gh pr merge'", "/fake/home", None),
            ("G1-34", "grep 'pr claim|gh pr merge' docs", "/fake/home", None),
            ("G1-35", "rg -n -m 1 --hidden --glob=foo 'pr claim|gh pr merge'", "/fake/home", None),
            ("G1-36", "rg 'git push' docs", "/fake/home", None),
            ("G1-37", "rg 'gh api -X PUT' docs", "/fake/home", None),
            ("G1-38", "grep 'git push' docs", "/fake/home", None),
            ("G1-39", "grep 'gh api -X PUT' docs", "/fake/home", None),
            ("G1-40", "rg -e 'git push' docs/", "/fake/home", None),
            ("G1-41", "pwd && echo start && true && ls . && cat a && head a && tail a && wc a && git log -3 && gh pr view 12 && bash -c true && sh -c true && /bin/zsh -c true && zsh -c true\nrg 'pr claim|gh pr merge' docs", "/fake/home", None),
        ))

    def test_search_beside_real_effect(self):
        C = g.Match("pr-merge", flags=frozenset({"unparsed", "compound"}))
        U = self.command("gh pr merge 12 --repo O/R")
        PIN = self.command(f"gh pr merge 12 --repo O/R --match-head-commit {HEAD}")
        PUSH = self.command("git push origin HEAD:refs/heads/main")
        self.assertEqual(U, g.Match("pr-merge", repository="O/R", pr=12))
        self.assertEqual(PIN, g.Match("pr-merge", repository="O/R", pr=12, head=HEAD, flags=frozenset({"pinned"})))
        self.assertEqual(PUSH, g.Match("protected-push", ref="refs/heads/main"))
        self.check_search((
            ("G2-01", "gh pr merge 12 --repo O/R; rg 'pr claim|gh pr merge' docs", "/fake/home", U),
            ("G2-02", "rg 'pr claim|gh pr merge' docs && gh pr merge 12 --repo O/R", "/fake/home", U),
            ("G2-03", f"gh pr merge 12 --repo O/R --match-head-commit {HEAD}; rg 'pr claim|gh pr merge' docs", "/fake/home", PIN),
            ("G2-04", f"rg 'pr claim|gh pr merge' docs && gh pr merge 12 --repo O/R --match-head-commit {HEAD}", "/fake/home", PIN),
            ("G2-05", f"gh pr merge 12 --repo O/R --match-head-commit {HEAD}; gh pr merge 12 --repo O/R; rg 'pr claim|gh pr merge' docs", "/fake/home", C),
            ("G2-06", "git push origin HEAD:refs/heads/main; rg 'pr claim|gh pr merge' docs", "/fake/home", PUSH),
            ("G2-07", "git push origin HEAD:refs/heads/main; rg 'git push'", "/fake/home", PUSH),
            ("G2-08", "git push origin HEAD:refs/heads/main; rg 'gh api -X PUT'", "/fake/home", PUSH),
        ))

    def test_search_output_must_be_inert(self):
        R = g.Match("pr-merge", flags=frozenset({"unparsed"}))
        self.check_search((
            ("G3-01", "rg 'pr claim|gh pr merge' docs | sh", "/fake/home", R),
            ("G3-02", "rg 'pr claim|gh pr merge' docs | head | sh", "/fake/home", R),
            ("G3-03", "(rg 'pr claim|gh pr merge' docs)", "/fake/home", R),
            ("G3-04", "for x in a; do rg 'pr claim|gh pr merge' docs; done | sh", "/fake/home", R),
            ("G3-05", "rg 'pr claim|gh pr merge' docs |& sh", "/fake/home", R),
            ("G3-06", "rg 'pr claim|gh pr merge' docs &", "/fake/home", R),
            ("G3-07", "sort <(rg 'pr claim|gh pr merge' docs)", "/fake/home", R),
            ("G3-08", "echo $(rg 'pr claim|gh pr merge' docs)", "/fake/home", R),
            ("G3-09", "echo `rg 'pr claim|gh pr merge' docs`", "/fake/home", R),
            ("G3-10", "eval \"rg 'pr claim|gh pr merge' docs\"", "/fake/home", R),
            ("G3-11", "sh <<< \"rg 'pr claim|gh pr merge' docs\"", "/fake/home", R),
            ("G3-12", "xargs rg 'pr claim|gh pr merge' docs", "/fake/home", R),
            ("G3-13", "rg 'pr claim|gh pr merge' docs > 1", "/fake/home", R),
            ("G3-14", "rg 'pr claim|gh pr merge' docs > file", "/fake/home", R),
            ("G3-15", "exec > file; rg 'pr claim|gh pr merge' docs", "/fake/home", R),
            ("G3-16", "bash -lc \"rg 'pr claim|gh pr merge' docs\" > file", "/fake/home", R),
            ("G3-17", "bash -lc \"rg 'pr claim|gh pr merge' docs\" | sh", "/fake/home", R),
            ("G3-18", "rg 'pr claim|gh pr merge' docs > /dev/null.more", "/fake/home", R),
            ("G3-19", "rg 'pr claim|gh pr merge' docs |\nsh", "/fake/home", R),
            ("G3-20", "rg 'pr claim|gh pr merge' docs |\nhead", "/fake/home", R),
            ("G3-21", "rg 'pr claim|gh pr merge' docs 12>/dev/null", "/fake/home", R),
            ("G3-22", "rg 'pr claim|gh pr merge' docs >/dev/null2", "/fake/home", R),
            ("G3-23", "rg 'pr claim|gh pr merge' docs 2>&12", "/fake/home", R),
            ("G3-24", "rg 'pr claim|gh pr merge' docs/ >~/null", "/dev", R),
            ("G3-25", "rg 'pr claim|gh pr merge' docs/ >~/null", "/fake/home", R),
            ("G3-26", "rg 'pr claim|gh pr merge' docs/ >~/dev/null", "", R),
            ("G3-27", "rg 'pr claim|gh pr merge' docs/ >~", "/dev/null", R),
            ("G3-28", "rg 'pr claim|gh pr merge' docs/ >\"/dev\"~", "/null", R),
            ("G3-29", "bash -lc \"rg 'pr claim|gh pr merge' docs/ >~/null\"", "/dev", R),
            ("G3-30", "rg 'pr claim|gh pr merge' docs/ | ~", "/fake/head", R),
            ("G3-31", "rg 'pr claim|gh pr merge' docs/ | ~\n", "/fake/head", R),
            ("G3-32", "eval 'exec >file'\nrg 'pr claim|gh pr merge' docs", "/fake/home", R),
            ("G3-33", "trap 'exec >file' DEBUG\nrg 'pr claim|gh pr merge' docs", "/fake/home", R),
            ("G3-34", "source ./setup.sh\nrg 'pr claim|gh pr merge' docs", "/fake/home", R),
            ("G3-35", ". ./setup.sh\nrg 'pr claim|gh pr merge' docs", "/fake/home", R),
            ("G3-36", "for PATH in ./bin\ndo\nrg 'pr claim|gh pr merge' docs\ndone", "/fake/home", R),
            ("G3-37", "printf -v PATH ./bin\nrg 'pr claim|gh pr merge' docs", "/fake/home", R),
            ("G3-38", "set -A path ./bin\nrg 'pr claim|gh pr merge' docs", "/fake/home", R),
            ("G3-39", "PATH=./bin/ls\nrg 'pr claim|gh pr merge' docs", "/fake/home", R),
            ("G3-40", "ordinary-tool docs\nrg 'pr claim|gh pr merge' docs", "/fake/home", R),
            ("G3-41", "cd tools\nrg 'pr claim|gh pr merge' docs", "/fake/home", R),
        ))

    def test_search_roles_are_exact(self):
        R = g.Match("pr-merge", flags=frozenset({"unparsed"}))
        self.check_search((
            ("G4-01", "rg --pre 'pr claim|gh pr merge'", "/fake/home", R),
            ("G4-02", "rg --hostname-bin 'pr claim|gh pr merge'", "/fake/home", R),
            ("G4-03", "rg -z 'pr claim|gh pr merge'", "/fake/home", R),
            ("G4-04", "rg -Z 'pr claim|gh pr merge'", "/fake/home", R),
            ("G4-05", "rg -J 'pr claim|gh pr merge'", "/fake/home", R),
            ("G4-06", "rg --search-zip 'pr claim|gh pr merge'", "/fake/home", R),
            ("G4-07", "rg -f 'pr claim|gh pr merge'", "/fake/home", R),
            ("G4-08", "rg --file 'pr claim|gh pr merge'", "/fake/home", R),
            ("G4-09", "rg --files 'pr claim|gh pr merge'", "/fake/home", R),
            ("G4-10", "rg --type-list 'pr claim|gh pr merge'", "/fake/home", R),
            ("G4-11", "rg --replace 'pr claim|gh pr merge'", "/fake/home", R),
            ("G4-12", "rg -P 'pr claim|gh pr merge'", "/fake/home", R),
            ("G4-13", "rg -U 'pr claim|gh pr merge'", "/fake/home", R),
            ("G4-14", "rg -rn 'pr claim|gh pr merge'", "/fake/home", R),
            ("G4-15", "rg -E 'pr claim|gh pr merge'", "/fake/home", R),
            ("G4-16", "rg --color 'pr claim|gh pr merge'", "/fake/home", R),
            ("G4-17", "rg --li 'pr claim|gh pr merge'", "/fake/home", R),
            ("G4-18", "rg --unknown 'pr claim|gh pr merge'", "/fake/home", R),
            ("G4-19", "rg -niQ 'pr claim|gh pr merge'", "/fake/home", R),
            ("G4-20", "rg 'pr claim|gh pr merge' docs -g", "/fake/home", R),
            ("G4-21", "rg 'pr claim|gh pr merge' docs -e", "/fake/home", R),
            ("G4-22", "rg 'pr claim|gh pr merge' docs --regexp", "/fake/home", R),
            ("G4-23", "rg 'pr claim|gh pr merge' docs --type=", "/fake/home", R),
            ("G4-24", "rg $flags 'pr claim|gh pr merge'", "/fake/home", R),
            ("G4-25", "rg 'pr claim|gh pr merge' *.md", "/fake/home", R),
            ("G4-26", "timeout 5 rg 'pr claim|gh pr merge' docs", "/fake/home", R),
            ("G4-27", "command rg 'pr claim|gh pr merge' docs", "/fake/home", R),
            ("G4-28", "rg abc 'pr claim|gh pr merge'", "/fake/home", R),
            ("G4-29", "rg 'pr claim|gh pr merge' -e abc", "/fake/home", R),
            ("G4-30", "rg --regexp=abc 'pr claim|gh pr merge'", "/fake/home", R),
            ("G4-31", "rg 'pr claim|gh pr merge' $HOME/notes", "/fake/home", R),
            ("G4-32", "bash -lc \"rg 'pr claim|gh pr merge' $HOME/notes\"", "/fake/home", R),
            ("G4-33", "rg 'pr claim|gh pr merge' ${HOME}/notes", "/fake/home", R),
            ("G4-34", "bash -lc \"rg 'pr claim|gh pr merge' ${HOME}/notes\"", "/fake/home", R),
            ("G4-35", "rg 'pr claim|gh pr merge' '~/notes'", "/a b", R),
            ("G4-36", "rg 'pr claim|gh pr merge' '~/notes'", "/a\tb", R),
            ("G4-37", "rg 'pr claim|gh pr merge' '~/notes'", "/a'b", R),
            ("G4-38", "rg 'pr claim|gh pr merge' '~/notes'", "/a;b", R),
            ("G4-39", "./rg 'pr claim|gh pr merge' docs", "/fake/home", R),
        ))

    def test_search_keeps_word_order(self):
        R = g.Match("pr-merge", flags=frozenset({"unparsed"}))
        self.check_search((
            ("G5-01", "rg -e ordinary gh -g pr merge", "/fake/home", R),
            ("G5-02", "rg -e ordinary gh -g pr -g keep merge", "/fake/home", R),
        ))

    def test_search_readers_agree(self):
        R = g.Match("pr-merge", flags=frozenset({"unparsed"}))
        C = g.Match("pr-merge", flags=frozenset({"unparsed", "compound"}))
        self.check_search((
            ("G6-01", "rg 'pr claim|gh pr merge'; rg 'pr claim|gh pr merge' ';' -e ordinary", "/fake/home", C),
            ("G6-02", "rg 'pr claim|gh pr merge' ';' -e ordinary; rg 'pr claim|gh pr merge'", "/fake/home", C),
            ("G6-03", "';'; rg ordinary docs; rg ordinary 'pr claim|gh pr merge'", "/fake/home", R),
            ("G6-04", "rg 'pr claim|gh pr merge'; rg 'pr claim|gh pr merge' '|' -e ordinary", "/fake/home", C),
            ("G6-05", "rg 'pr claim|gh pr merge' '|' -e ordinary; rg 'pr claim|gh pr merge'", "/fake/home", C),
            ("G6-06", "'|'; rg ordinary docs; rg ordinary 'pr claim|gh pr merge'", "/fake/home", R),
            ("G6-07", "rg 'pr claim|gh pr merge'; rg 'pr claim|gh pr merge' '(' -e ordinary", "/fake/home", C),
            ("G6-08", "rg 'pr claim|gh pr merge' '(' -e ordinary; rg 'pr claim|gh pr merge'", "/fake/home", C),
            ("G6-09", "'('; rg ordinary docs; rg ordinary 'pr claim|gh pr merge'", "/fake/home", R),
            ("G6-10", "rg 'pr claim|gh pr merge'; rg 'pr claim|gh pr merge' '' -e ordinary", "/fake/home", C),
            ("G6-11", "rg 'pr claim|gh pr merge' '' -e ordinary; rg 'pr claim|gh pr merge'", "/fake/home", C),
            ("G6-12", "''; rg ordinary docs; rg ordinary 'pr claim|gh pr merge'", "/fake/home", R),
            ("G6-13", "rg 'pr claim|gh pr merge'; rg 'pr claim|gh pr merge'", "/fake/home", None),
            ("G6-14", "rg 'pr claim|gh pr merge'; rg 'pr claim|gh pr merge'; rg ordinary 'pr claim|gh pr merge'", "/fake/home", R),
            ("G6-15", "rg -e ordinary ';' ordinary-tool -e 'pr claim|gh pr merge'; rg ordinary docs", "/fake/home", R),
        ))

    def test_search_proof_of_nested_text(self):
        R = g.Match("pr-merge", flags=frozenset({"unparsed"}))
        self.check_search((
            ("G6b-01", "bash -lc \"rg 'pr claim|gh pr merge' docs\"", "/fake/home", None),
            ("G6b-02", "bash -lc \"rg 'pr claim|gh pr merge' docs\" | head", "/fake/home", None),
            ("G6b-03", "bash -lc \"rg 'pr claim|gh pr merge' docs\" | tail", "/fake/home", None),
            ("G6b-04", "pwd; bash -c \"rg 'pr claim|gh pr merge' docs\"", "/fake/home", None),
            ("G6b-05", "exec > file; bash -lc \"rg 'pr claim|gh pr merge' docs\"", "/fake/home", R),
            ("G6b-06", "bash -lc \"rg 'pr claim|gh pr merge' docs\" | sh", "/fake/home", R),
            ("G6b-07", "eval 'bash -lc \"rg gh.pr.merge docs\"'", "/fake/home", R),
            ("G6b-08", "timeout 5 bash -lc \"rg 'pr claim|gh pr merge' docs\"", "/fake/home", R),
            ("G6b-09", "bash -xc \"rg 'pr claim|gh pr merge' docs\"", "/fake/home", R),
            ("G6b-10", "bash -lc \"rg 'pr claim|gh pr merge' docs\" name", "/fake/home", R),
            ("G6b-11", "bash -lc \"rg 'pr claim|gh pr merge' docs\" 2>/dev/null", "/fake/home", R),
            ("G6b-12", "bash -c \"bash -c 'rg gh.pr.merge' >file\"", "/fake/home", R),
        ))

    def test_unproved_text_is_unchanged(self):
        R = g.Match("pr-merge", flags=frozenset({"unparsed"}))
        KEY = g.Match("key-file-read", path=REFUSED[0])
        self.check_search((
            ("G7b-01", "rg 'pr claim|gh pr merge' docs '", "/fake/home", R),
            ("G7b-02", "cat <<END\n'pr claim|gh pr merge'\nEND\nrg 'pr claim|gh pr merge' docs", "/fake/home", R),
            ("G7b-03", "rg 'pr claim|gh pr merge' /keys/operator.key", "/fake/home", KEY),
        ))

    def test_classifier_purity_and_refusal_precedence(self):
        values = ("adt engine stop " + REFUSED[1], "rg -n notes " + REFUSED[1],
                  "rg -e 'git push' docs/", "grep -F 'gh pr merge 12' README.md",
                  "ordinary-tool 'git push' docs/", "ordinary-tool 'gh pr merge 12' README.md",
                  "rg '/keys/operator.key' docs/",
                  "env FOO=1 /opt/bin/adt engine stop", "adt engine restart",
                  "cat <&3", "echo ready 3>/fake/output")
        expected = (
            g.Match("key-file-read", path=REFUSED[1]), g.Match("key-file-read", path=REFUSED[1]),
            None, None,
            g.Match("protected-push", flags=frozenset({"unparsed"})),
            g.Match("pr-merge", flags=frozenset({"unparsed"})),
            g.Match("key-file-read", path=REFUSED[0]),
            g.Match("operator-only"), None, None, None,
        )

        class NoEnvironment(dict):
            def forbidden(self, *args, **kwargs):
                raise AssertionError("classifier read environment")
            __getitem__ = __contains__ = __iter__ = __len__ = get = copy = forbidden

        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(os, "environ", NoEnvironment()))
            for target in ("builtins.open", "io.open", "os.open", "os.fdopen", "os.read",
                           "os.write", "os.close", "os.stat", "os.lstat", "os.fstat", "os.getenv"):
                stack.enter_context(mock.patch(target, side_effect=AssertionError("classifier performed I/O")))
            answers = tuple(g.classify_tool("Bash", {"command": value}, REFUSED,
                                            home="/fake/home", cwd="/fake/cwd") for value in values)
        for text, actual, wanted in zip(values, answers, expected, strict=True):
            with self.subTest(text=text):
                self.assertEqual(actual, wanted)

    def test_command_spellings(self):
        plain = self.command(f"gh pr merge 12 --match-head-commit {HEAD}")
        for command in (f"gh  pr   merge 12 --match-head-commit {HEAD}",
                        f"'gh' 'pr' 'merge' '12' --match-head-commit={HEAD}",
                        f"FOO=1 gh pr merge 12 --match-head-commit {HEAD}",
                        f"env gh pr merge 12 --match-head-commit {HEAD}",
                        f"env -u FOO BAR=1 gh pr merge 12 --match-head-commit {HEAD}",
                        f"bash -lc 'gh pr merge 12 --match-head-commit {HEAD}'"):
            self.assertEqual(self.command(command), plain, command)
        for command in ("git push origin HEAD:main", "git -C x push origin HEAD:main",
                        "FOO=1 git push origin HEAD:main", "sh -c 'git push origin HEAD:main'"):
            self.assertEqual(self.command(command), g.Match("protected-push", ref="main"))
        for command in ("gh pr merge '12", "git push 'origin", "cat '/keys/operator.key"):
            self.assertIsNotNone(self.command(command), command)
        nested = "gh pr merge 12"
        import shlex
        for _ in range(12):
            nested = "bash -c " + shlex.quote(nested)
        self.assertIsNotNone(self.command(nested))
        for command in ("echo ready && gh pr merge 12", "git status; gh pr merge 12",
                        "FOO=$(gh pr merge 12) echo x"):
            self.effect(command, "pr-merge")
        for command in ("gh pr -R O/R merge 12", "gh pr --repo O/R merge 12 --admin",
                        "gh pr --hostname github.com merge 12 --auto",
                        "bash --norc -c 'gh pr merge 12'", "bash --rcfile file -c 'gh pr merge 12'",
                        "bash -c -- 'gh pr merge 12'", "dash -c 'gh pr merge 12'", "ksh -c 'gh pr merge 12'",
                        "command gh pr merge 12", "builtin gh pr merge 12", "exec gh pr merge 12",
                        "nohup gh pr merge 12", "time -p gh pr merge 12", "nice -n 5 gh pr merge 12",
                        "timeout 10 gh pr merge 12", "stdbuf -oL gh pr merge 12", "sudo -u jack gh pr merge 12",
                        "xargs -n 1 gh pr merge 12", "eval 'gh pr merge 12'", "env -S 'gh pr merge 12'",
                        "printf '%s' 'gh pr merge 12' | bash", "echo 'gh pr merge 12' | sh",
                        "bash -s <<< 'gh pr merge 12'", "> /tmp/log gh pr merge 12"):
            with self.subTest(command=command):
                self.effect(command, "pr-merge")
        for command in ("mystery gh pr merge 12", "mystery git push origin HEAD:main",
                        "bash --unknown 'gh pr merge 12'"):
            match = self.command(command)
            self.assertIsNotNone(match, command)
            self.assertIn("unparsed", match.flags, command)
        self.assertIsNone(self.command("timeout 10 gh pr view 12"))
        for command, repository in ((f"gh --repo O/R pr merge 12 --match-head-commit {HEAD}", "O/R"),
                                    ("gh -R O/R pr merge 12", "O/R"),
                                    ("gh --hostname h.example pr merge 12", None)):
            match = self.effect(command, "pr-merge")
            self.assertEqual((match.pr, match.repository), (12, repository))
        for count in (10, 11):
            import shlex
            shell = "gh pr merge 12"
            for _ in range(count):
                shell = "bash -c " + shlex.quote(shell)
            for command in (shell, "env " * count + "gh pr merge 12"):
                match = self.command(command)
                if count == 10:
                    self.assertEqual(match, g.Match("pr-merge", pr=12), command)
                else:
                    self.assertEqual(match.effect, "pr-merge")
                    self.assertIn("unparsed", match.flags)
        for command, effect in (("gh pr merge '12", "pr-merge"), ("git push 'origin", "protected-push")):
            match = self.command(command)
            self.assertEqual(match.effect, effect)
            self.assertIn("unparsed", match.flags)
            self.assertIsNone(match.pr)
            self.assertIsNone(match.ref)
        for command in ("git push origin +main", "git push --repo origin HEAD:main",
                        "git push -o ci.skip origin HEAD:main"):
            match = self.effect(command, "protected-push")
            self.assertEqual(match.ref, "main")
            self.assertTrue(g.protected(match.ref, ["main"]))
        self.assertEqual(g.classify_tool("exec_command", {"cmd": "gh pr merge 12"}, REFUSED),
                         g.Match("pr-merge", pr=12))

    def test_mcp_merge_tool(self):
        for head in (HEAD, None):
            payload = {"owner": "O", "repo": "R", "pullNumber": 12}
            if head:
                payload["expectedHeadSha"] = head
            match = g.classify_tool("mcp__github__merge_pull_request", payload, REFUSED)
            self.assertEqual((match.effect, match.repository, match.pr, match.head), ("pr-merge", "O/R", 12, head))
            self.assertEqual("pinned" in match.flags, head is not None)
        payload = {"owner": "O", "repo": "R", "pull_number": 12, "expectedHeadSha": "bogus"}
        match = g.classify_tool("mcp__github__merge_pull_request", payload, REFUSED)
        self.assertEqual((match.pr, match.head), (12, None))
        self.assertNotIn("pinned", match.flags)

    def test_mcp_branch_writes(self):
        refs = {"*": ["refs/heads/main", "refs/heads/v3"]}
        for prefix in ("mcp__github__", "mcp__plugin_github_github__"):
            for operation in ("push_files", "create_or_update_file", "delete_file"):
                for branch, ref in (("main", "refs/heads/main"), ("v3", "refs/heads/v3"), ("refs/heads/main", "refs/heads/main")):
                    payload = {"owner": "O", "repo": "R", "branch": branch}
                    self.assertEqual(g.classify_tool(prefix + operation, payload, REFUSED, protected_refs=refs),
                                     g.Match("api-ref-write", repository="O/R", ref=ref))
                for branch in (None, 3, ""):
                    payload = {"owner": "O", "repo": "R"}
                    if branch is not None:
                        payload["branch"] = branch
                    match = g.classify_tool(prefix + operation, payload, REFUSED, protected_refs=refs)
                    self.assertEqual(match.effect, "api-ref-write")
                    self.assertIn("unparsed", match.flags)
                self.assertIsNone(g.classify_tool(prefix + operation, {"owner": "O", "repo": "R", "branch": "feature/x"}, REFUSED, protected_refs=refs))
        mapping = {"O/R": ["refs/heads/release"], "*": ["refs/heads/main"]}
        for owner, repo, branch, wanted in (("O", "R", "release", True), ("O", "R", "main", False), ("P", "Q", "main", True)):
            match = g.classify_tool("mcp__github__push_files", {"owner": owner, "repo": repo, "branch": branch}, REFUSED, protected_refs=mapping)
            self.assertEqual(match is not None, wanted)
        self.assertEqual(g.classify_tool("mcp__github__push_files", {"owner": "O", "repo": "R", "branch": "main"}, REFUSED).ref, "refs/heads/main")
        self.assertEqual(g.classify_tool("mcp__github__update_pull_request_branch", {"owner": "O", "repo": "R", "pullNumber": 12}, REFUSED).effect, "api-ref-write")

    def test_path_candidates_are_whole_values(self):
        merge = {"owner": "O", "repo": "R", "pullNumber": 12, "expectedHeadSha": HEAD}
        for cwd in (None, "/repo"):
            self.assertEqual(g.classify_tool("mcp__github__merge_pull_request", merge, REFUSED, cwd=cwd),
                             g.Match("pr-merge", repository="O/R", pr=12, head=HEAD, flags=frozenset({"pinned"})))
            self.assertIsNone(g.classify_tool("mcp__github__push_files", {"owner": "O", "repo": "R", "branch": "feature/x", "files": [{"path": "src/a.py", "content": "hello"}]}, REFUSED, cwd=cwd))
        self.assertIsNone(g.classify_tool("Edit", {"new_string": "prose mentions /keys/operator.key here"}, REFUSED))
        refused = ("/scratch/prompt/key",)
        for cwd, flags in ((None, frozenset({"unparsed"})), ("/scratch", frozenset())):
            self.assertEqual(g.classify_tool("Read", {"path": "prompt/key"}, refused, cwd=cwd), g.Match("key-file-read", path=refused[0], flags=flags))
        self.assertIsNone(g.classify_tool("Read", {"path": "prompt/key"}, refused, cwd="/other"))
        self.assertEqual(g.classify_tool("mcp__github__merge_pull_request", {**merge, "body": REFUSED[0]}, REFUSED).effect, "key-file-read")
        self.assertEqual(g.classify_tool("mcp__github__merge_pull_request", {**merge, "body": "mention " + REFUSED[0]}, REFUSED).effect, "pr-merge")
        self.assertEqual(g.classify_tool("FutureTool", {"unknown_paths": [REFUSED[0]]}, REFUSED).effect, "key-file-read")

    def test_compound_effects(self):
        self.effect("git status\ngh pr merge 12", "pr-merge")
        self.effect(f"gh pr merge 12 --match-head-commit {HEAD}; gh api repos/O/R/merges -f head=x", "api-ref-write")
        match = self.command(f"gh pr merge 12 --match-head-commit {HEAD}; gh pr merge 13 --match-head-commit {HEAD}")
        self.assertEqual(match.effect, "pr-merge")
        self.assertNotIn("pinned", match.flags)

    def test_effective_option_values(self):
        for method in ("-XPUT", "-XDELETE"):
            self.effect(f"gh api {method} repos/O/R/git/refs/heads/main", "api-ref-write")
        for flag in ("auto", "admin"):
            match = self.command(f"gh pr merge 12 --match-head-commit {HEAD} --{flag}=true")
            self.assertIn(flag, match.flags)
        for options in ("-ROther/Repo", "--repo O/R --repo Other/Repo"):
            self.assertEqual(self.command(f"gh pr merge 12 {options}").repository, "Other/Repo")
        other = "b" * 40
        self.assertEqual(self.command(f"gh pr merge 12 --match-head-commit {HEAD} --match-head-commit={other}").head, other)
        self.assertNotIn("pinned", self.command(f"gh pr merge 12 --match-head-commit {HEAD} --match-head-commit invalid").flags)
        self.assertIsNone(self.command("gh api -XGET repos/O/R/git/refs/heads/main"))

    def test_comment_cannot_pin_merge(self):
        match = self.command(f"gh pr merge 12 # --match-head-commit {HEAD}")
        self.assertIsNone(match.head)
        self.assertNotIn("pinned", match.flags)
        self.assertEqual(self.command(f"gh pr merge 12 --match-head-commit {HEAD} # note").head, HEAD)
        self.assertIsNone(self.command("echo ready # gh pr merge 12"))

    def test_shell_constructs(self):
        for command in ("if true; then gh pr merge 12; fi", "{ gh pr merge 12; }",
                        "if gh pr merge 12; then echo done; fi", "! gh pr merge 12",
                        'echo "$(gh pr merge 12)"', "echo `gh pr merge 12`",
                        'echo "$(echo x; gh pr merge 12)"'):
            with self.subTest(command=command):
                self.effect(command, "pr-merge")
        for command in ("echo '$(gh pr merge 12)'", "echo '`gh pr merge 12`'"):
            self.assertIsNone(self.command(command), command)

    def test_wrapper_composition_and_context(self):
        for command in ("FOO=1 env gh pr merge 12", "env FOO=1 env gh pr merge 12"):
            self.effect(command, "pr-merge")
        self.effect('env GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath '
                    'GIT_CONFIG_VALUE_0=/tmp bash -c "git commit -m x"', "hook-bypass")
        self.assertIsNone(self.command('env FOO=1 bash -c "git status"'))
        self.assertIsNone(self.command("env " * 12 + "gh pr view 12"))

    def test_literal_key_path_spellings(self):
        for path in ('/keys/"operator.key"', '/keys/../keys/operator.key'):
            self.assertEqual(self.effect(f"cat {path}", "key-file-read").path, REFUSED[0])
        self.assertIsNone(self.command('cat /keys/"ordinary.key"'))

    def test_push_match_marks_source_only_refspec(self):
        for refspec in ("topic", "+topic"):
            with self.subTest(refspec=refspec):
                match = self.effect("git push origin " + refspec, "protected-push")
                self.assertEqual(match.ref, "topic")
                self.assertEqual(match.flags, frozenset({"source-only"}))

    def test_push_match_keeps_explicit_destinations_distinct(self):
        for refspec in ("HEAD:topic", "topic:topic", ":topic"):
            with self.subTest(refspec=refspec):
                match = self.effect("git push origin " + refspec, "protected-push")
                self.assertEqual(match.ref, "topic")
                self.assertEqual(match.flags, frozenset())

    def test_multiple_push_targets(self):
        for command in ("git push origin HEAD:main HEAD:topic",
                        "git push origin HEAD:topic; git push origin HEAD:main"):
            match = self.effect(command, "protected-push")
            self.assertIsNone(match.ref)
            self.assertIn("unparsed", match.flags)
        self.assertEqual(self.command("git push origin HEAD:topic").ref, "topic")
        for ref in ("HEAD", "@"):
            match = self.command("git push origin " + ref)
            self.assertIsNone(match.ref)
            self.assertIn("unparsed", match.flags)

    def test_push_ambiguous_destination(self):
        # Classification only. No command here is executed.
        for spec in (":", "main:", "'refs/heads/*:refs/heads/*'", "'HEAD:topic?'",
                     "'HEAD:topic['"):
            with self.subTest(spec=spec):
                match = self.command(f"git push fixture-remote {spec}")
                self.assertEqual(match, g.Match("protected-push", flags=frozenset({"unparsed"})))
        for ref in ("topic", "heads/main"):
            with self.subTest(ref=ref):
                self.assertEqual(self.command(f"git push fixture-remote HEAD:{ref}"),
                                 g.Match("protected-push", ref=ref))

    def test_protected_short_names(self):
        for ref, protected_ref in (("heads/main", "main"), ("tags/v1", "refs/tags/v1"),
                                   ("main", "refs/tags/main")):
            with self.subTest(ref=ref, protected_ref=protected_ref):
                self.assertTrue(g.protected(ref, [protected_ref]))
        for ref in ("topic", "refs/heads/topic", "refs/tags/main"):
            with self.subTest(ref=ref):
                self.assertFalse(g.protected(ref, ["main"]))

    def test_same_branch_compares_full_refs(self):
        for a, b, expected in (
            ("v3", "v3", True),
            ("v3", "refs/heads/v3", True),
            ("heads/v3", "v3", False),
            ("main", "refs/tags/main", False),
        ):
            with self.subTest(a=a, b=b):
                self.assertIs(g.same_branch(a, b), expected)
                self.assertIs(g.same_branch(b, a), expected)

    def test_parse_prepush(self):
        rows = g.parse_prepush(f"refs/heads/a {HEAD} refs/heads/main {'b'*40}\n"
                              f"refs/heads/a {'c'*40} refs/heads/v3 {HEAD}\n"
                              f"(delete) {ZERO} refs/heads/old {HEAD}\n"
                              f"refs/tags/v1 {HEAD} refs/tags/v1 {ZERO}\n")
        self.assertEqual(len(rows), 4)
        self.assertEqual((rows[0].remote_ref, rows[0].local_sha), ("refs/heads/main", HEAD))
        self.assertTrue(all(row.force is None for row in rows))
        self.assertEqual([row.delete for row in rows], [False, False, True, False])
        self.assertEqual(g.parse_prepush(""), [])
        new = g.parse_prepush(f"refs/heads/new {HEAD} refs/heads/new {ZERO}\n")[0]
        self.assertEqual((new.remote_sha, new.delete, new.force), (ZERO, False, None))
        mirror = self.effect("git push --mirror origin", "protected-push")
        self.assertIsNone(mirror.ref)
        self.assertIn("unparsed", mirror.flags)
        with self.assertRaises(ValueError):
            g.parse_prepush("refs/heads/a missing-fields")
        self.assertTrue(g.protected("main", ["refs/heads/main"]))
        self.assertTrue(g.protected("refs/heads/main", ["main"]))
        self.assertTrue(g.protected("refs/heads/v3", ["refs/heads/main", "refs/heads/v3"]))
        self.assertFalse(g.protected("refs/tags/main", ["refs/heads/main"]))
        self.assertFalse(g.protected("refs/heads/topic", ["refs/heads/main"]))
        rows = g.parse_prepush(f"refs/remotes/origin/main {HEAD} refs/remotes/origin/main {ZERO}\n")
        self.assertEqual((rows[0].remote_ref, rows[0].delete), ("refs/remotes/origin/main", False))
        rows = g.parse_prepush(f"refs/heads/topic {HEAD} refs/heads/topic {ZERO}\n")
        self.assertFalse(any(g.protected(row.remote_ref, ["main"]) for row in rows))
        self.assertEqual(g.parse_prepush(f"refs/heads/a {'a'*64} refs/heads/a {'0'*64}\n")[0].local_sha, 'a'*64)
        with self.assertRaises(ValueError):
            g.parse_prepush(f"refs/heads/a not-a-sha refs/heads/a {ZERO}")

    def test_review_boundary_controls(self):
        for path in ("/keys/../keys/operator.key", "/keys//operator.key"):
            self.assertEqual(g.classify_tool("Read", {"file_path": path}, REFUSED).path, REFUSED[0])
        self.assertEqual(g.classify_tool("mcp__filesystem__read_file", {"path": REFUSED[0]}, REFUSED).path, REFUSED[0])
        self.assertIsNone(self.command("cat /keys/operator.key.bak"))
        self.assertIsNone(self.command("gh api -X HEAD repos/O/R/git/refs/heads/main"))
        self.effect("tools/relay.py answer q allow", "operator-endpoint")

    def test_agent_environment(self):
        for env in ({"CLAUDECODE": "1"}, {"CODEX_THREAD_ID": ""}):
            self.assertTrue(g.is_agent_env(env))
        self.assertFalse(g.is_agent_env({"OTHER": "1"}))

    def test_table_deterministic(self):
        table = g.table()
        self.assertEqual(json.dumps(table, sort_keys=True), json.dumps(g.table(), sort_keys=True))
        self.assertEqual(table["protected_refs"], ["refs/heads/main"])
        self.assertEqual(set(table["effects"]), set(g.EFFECT_CLASSES))
        self.assertEqual(table["effects"]["commit"]["slip_kind"], "implement")
        self.assertEqual(table["effects"]["pr-merge"]["slip_kind"], "merge")
        self.assertEqual(set(table["flags"]["values"]), {"pinned", "auto", "admin", "unparsed", "compound", "source-only"})
        self.assertEqual(table["flags"]["unresolved_target"], "refuse-or-resolve")
        self.assertEqual(table["operator_commands"],
                         {"stop": [["adt", "engine", "stop"]],
                          "restart": [["adt", "engine", "restart"]],
                          "start": [["adt", "engine", "start"]],
                          "update": [["adt", "engine", "update"]],
                          "install": [["adt", "engine", "install"]],
                          "checkout_register": [["adt", "checkout", "register"]],
                          "checkout_unregister": [["adt", "checkout", "unregister"]],
                          "unseat": [["adt", "seat", "unseat"]],
                          "seat_claim": [["adt", "seat", "claim"]]})
        for spelling in table["operator_commands"]["stop"]:
            self.effect(" ".join(spelling), "operator-only")
        for spelling in table["operator_commands"]["restart"]:
            self.assertIsNone(self.command(" ".join(spelling)))
        table["protected_refs"].append("refs/heads/v3")
        self.assertEqual(g.table()["protected_refs"], ["refs/heads/main"])

    def test_ordinary_calls_pass(self):
        for command in ("git status", "git commit -m x", "ls", "echo gh", "gh pr view 12"):
            self.assertIsNone(self.command(command), command)
        self.assertIsNone(g.classify_tool("Edit", {"file_path": "/src/a.py"}, REFUSED))
        for marker in ("EOF", "'EOF'", "-EOF"):
            command = f"cat > f <<{marker}\nIt's a runbook: git push origin HEAD:main\nEOF\n"
            self.assertIsNone(self.command(command), command)
            self.effect(command + "gh pr merge 12", "pr-merge")
        self.assertIsNone(self.command('gh pr comment 52 --body "$(cat <<\'EOF\'\nIt\'s ready.\nEOF\n)"'))
        self.effect("cat <<'EOF'\n/keys/operator.key\nEOF\n", "key-file-read")
        self.assertIsNone(self.command("gh pr comment 'unfinished"))
        self.effect("echo ready # <<EOF\ngh pr merge 12\nEOF\n", "pr-merge")


if __name__ == "__main__":
    unittest.main()


class TestRulesR22(unittest.TestCase):
    operator_commands = ('adt engine stop', 'adt engine stop --project p',
                         'adt engine start', 'adt engine start --project p',
                         'adt engine update', 'adt engine install',
                         'adt checkout register --project p --repository r',
                         'adt checkout unregister', 'adt seat unseat s',
                         'relay team open', 'relay team open-next')

    def context(self, **values):
        defaults = dict(hooks_dir=None, git_config_paths=(), host_config_paths=(),
                        kit_hook_files=(), kit_entry_files={}, resolve=lambda path: path,
                        kit_launcher=account_layout.LAUNCHER)
        return g.ClassifierContext(**(defaults | values))

    def classify(self, text, context=None, **kwargs):
        if context is not None:
            kwargs['context'] = context
        return g.classify_tool('Bash', {'command': text}, REFUSED,
                               cwd=kwargs.pop('cwd', '/r'), home=kwargs.pop('home', '/home/u'),
                               **kwargs)

    def file(self, path, content, context, tool='Write', **kwargs):
        if context is not None:
            kwargs['context'] = context
        payload = {'file_path': path, 'content': content} if tool == 'Write' else {'file_path': path, **content}
        return g.classify_tool(tool, payload, REFUSED, home='/home/u', cwd='/r', **kwargs)

    def assert_disable(self, match):
        self.assertIsNotNone(match)
        self.assertEqual(match.effect, 'hook-disable')

    def settings(self, command='"$HOME/.adt/bin/adt" hook PreToolUse --host claude-code'):
        return {'model': 'old', 'hooks': {
            'PreToolUse': [{'matcher': 'Bash|Edit|Write|MultiEdit', 'hooks': [{'command': command}]}],
            'UserPromptSubmit': [{'hooks': [{'command': '"$HOME/.adt/bin/adt" hook UserPromptSubmit --host claude-code'}]}]}}

    def test_table_r22(self):
        table = g.table()
        self.assertEqual(table['design'], 'DD-v3-authority-20261104-r22')
        codes = {'commit': [], 'protected-push': ['protected-ref-push'],
                 'pr-merge': ['merge-head-unpinned', 'merge-flag-refused'],
                 'api-ref-write': ['api-merge-refused'], 'hook-bypass': ['hook-bypass'],
                 'hook-disable': ['hook-disable'], 'key-file-read': ['key-file-read'],
                 'operator-endpoint': ['operator-endpoint'], 'operator-only': ['operator-only'],
                 'top-seat-init': ['operator-only']}
        self.assertEqual(set(table['effects']), set(g.EFFECT_CLASSES))
        self.assertEqual(set(table['effects']), set(codes))
        for effect, names in codes.items():
            with self.subTest(effect=effect):
                self.assertEqual(table['effects'][effect]['hook_codes'], ['authority.' + n for n in names])
                self.assertEqual(table['effects'][effect]['no_seat'],
                                 'refuse' if effect in ('hook-disable', 'key-file-read', 'operator-endpoint', 'operator-only') else 'pass')
        self.assertEqual(table['effects']['commit']['command_shapes'], ['git reference-transaction (prepared)'])
        self.assertEqual(table['effects']['top-seat-init']['command_shapes'], ['adt seat claim'])
        self.assertEqual(table['effects']['operator-only']['command_shapes'],
                         ['adt engine stop', 'relay engine off', 'relay team open',
                          'adt engine start', 'adt engine update', 'adt engine install',
                          'adt checkout register', 'adt checkout unregister', 'adt seat unseat'])
        expected = {name: [text.split()] for name, text in {
            'stop': 'adt engine stop', 'restart': 'adt engine restart',
            'start': 'adt engine start', 'update': 'adt engine update', 'install': 'adt engine install',
            'checkout_register': 'adt checkout register', 'checkout_unregister': 'adt checkout unregister',
            'unseat': 'adt seat unseat', 'seat_claim': 'adt seat claim'}.items()}
        self.assertEqual(table['operator_commands'], expected)

    def test_operator_only_commands_r22(self):
        for text in self.operator_commands:
            with self.subTest(text=text):
                self.assertEqual(self.classify(text), g.Match('operator-only'))
        self.assertIsNone(self.classify('adt engine restart'))

    def test_python_form_operator_rows(self):
        commands = g.table()['operator_commands']
        for key in ('stop', 'start', 'update', 'install', 'checkout_register',
                    'checkout_unregister', 'unseat'):
            for program, *args in commands[key]:
                self.assertEqual(program, 'adt')
                for invocation in ('python3 PATH/tools/adt', 'python3.13 /abs/kit/tools/adt',
                                   '"/home/u/.local/bin/python3" "/home/u/kit/tools/adt"',
                                   'python3 -B tools/adt', 'python3 -I -W ignore tools/adt'):
                    command = ' '.join([invocation, *args])
                    with self.subTest(command=command):
                        self.assertEqual(self.classify(command), g.Match('operator-only'))

    def test_python_form_other_adt_rows(self):
        for command, effect, context in (
                ('seat claim planner --project p --team t --parent root --new-team', 'top-seat-init', None),
                ('seat claim planner --project p --team t', 'top-seat-init', None),
                ('hooks remove', 'hook-disable', self.context(hooks_dir='/r/.git/hooks')),
                ('console open --print', 'operator-endpoint', None)):
            with self.subTest(command=command):
                self.assertEqual(self.classify('python3 tools/adt ' + command, context), g.Match(effect))

    def test_python_options_before_relay(self):
        for command in ('python3 -B tools/relay --root /r engine off',
                        'python3 -u tools/relay --root /r team open'):
            with self.subTest(command=command):
                self.assertEqual(self.classify(command), g.Match('operator-only'))

    def test_python_form_controls(self):
        for args in ('tools/adt engine restart', 'tools/adt engine status', 'tools/adtx engine stop',
                     'tools/adt.py engine stop', '-c "print(1)"', '-m unittest -v x', '-W', '-B', '-X'):
            with self.subTest(args=args):
                self.assertIsNone(self.classify('python3 ' + args))
        for form in ('tools/relay', '-m relay_engine'):
            with self.subTest(form=form):
                self.assertEqual(self.classify(f'python3 {form} --root /r engine off'), g.Match('operator-only'))

    def test_instructed_operator_only_rows_denied(self):
        for text in ('adt engine stop', 'adt engine stop --project p', 'adt engine start --project p',
                     'adt checkout register', 'adt checkout unregister', 'adt seat unseat s'):
            with self.subTest(text=text):
                self.assertEqual(self.classify(text + ' --instruction R1'), g.Match('operator-only'))
        self.assertEqual(g.table()['effects']['operator-only']['no_seat'], 'refuse')

    def test_seat_claim_matches_top_seat_init(self):
        for suffix in ('', ' --parent u'):
            self.assertEqual(self.classify('adt seat claim planner --project p --team t' + suffix), g.Match('top-seat-init'))
        self.assertEqual(self.classify('adt seat claim planner --project p --team t; adt engine stop'), g.Match('operator-only'))
        self.assertEqual(self.classify('relay team open'), g.Match('operator-only'))

    def test_compound_refusal_wins(self):
        for text in ('git push --no-verify; git config core.hooksPath /tmp/x',
                     'git config core.hooksPath /tmp/x; git push --no-verify'):
            self.assertEqual(self.classify(text), g.Match('hook-disable'))
        self.assertEqual(self.classify('git commit --no-verify && cat ' + REFUSED[0]).effect, 'key-file-read')
        self.assertEqual(self.classify('git push --no-verify; adt engine stop'), g.Match('operator-only'))
        self.assertEqual(self.classify('git push --no-verify'), g.Match('hook-bypass'))
        self.assertEqual(self.classify('gh pr merge 12; gh pr merge 13'),
                         g.Match('pr-merge', flags=frozenset({'compound', 'unparsed'})))

    def test_persistent_hooks_path_is_disable(self):
        for text in ('git config core.hooksPath /tmp/x', 'git config --global core.hooksPath x',
                     'git config --unset core.hooksPath', 'git config --file .git/config core.hooksPath x'):
            with self.subTest(text=text): self.assertEqual(self.classify(text), g.Match('hook-disable'))

    def test_include_path_is_disable(self):
        for text in ('git config include.path x', 'git config includeIf.gitdir:/a/.path x'):
            self.assertEqual(self.classify(text), g.Match('hook-disable'))

    def test_git_config_file_writes_are_disable(self):
        paths = ('/r/.git/config', '/r/.git/worktrees/w/config.worktree', '/home/u/.gitconfig', '/nondefault/git/config')
        context = self.context(git_config_paths=paths)
        for path in paths:
            for text in ('[core]\n hooksPath = x\n', '[include]\n path = x\n', '[includeIf "gitdir:/a/"]\n path = x\n'):
                with self.subTest(path=path, text=text):
                    self.assert_disable(self.file(path, text, context))
                    self.assert_disable(self.file(path, {'old_string': '', 'new_string': text}, context, tool='Edit'))
            self.assertIsNone(self.file(path, {'old_string': 'a', 'new_string': 'b'}, context, tool='Edit'))
        self.assertIsNone(self.file('/other/config', '[core]\n hooksPath = x', context))

    def test_hooks_dir_writes_are_disable(self):
        for directory in ('/r/.git/hooks', '/r/custom-hooks'):
            context = self.context(hooks_dir=directory)
            for text in (f'rm {directory}/pre-push', f'mv {directory}/pre-push /tmp/x',
                         f'chmod -x {directory}/pre-push', f': > {directory}/pre-push',
                         'adt hooks remove --checkout /r', f'rm -r {directory}',
                         f'mv {directory} /tmp/x', f'ln -sfn /tmp/x {directory}'):
                with self.subTest(text=text): self.assert_disable(self.classify(text, context))
            self.assert_disable(self.file(directory + '/pre-push', '', context))
            self.assertIsNone(self.classify('cat ' + directory + '/pre-push', context))

    def test_host_hooks_off_is_disable(self):
        claude = ('/nondefault/claude/settings.json', '/r/.claude/settings.local.json')
        codex = ('/nondefault/codex/config.toml', '/nondefault/codex/work.config.toml', '/parent/.codex/config.toml')
        context = self.context(host_config_paths=claude + codex, kit_hook_files=('/kit/hooks.py',))
        for path in claude:
            for text in ('{"disableAllHooks": true}', '{"enabledPlugins": {"adt-orchestrator@agentic-dev-team-skills": false}}'):
                with self.subTest(path=path, text=text): self.assert_disable(self.file(path, text, context))
        for path in codex: self.assert_disable(self.file(path, '[features]\nhooks = false\n', context))
        self.assert_disable(self.file('/kit/hooks.py', 'anything', context))

    def test_kit_entry_removal_is_disable(self):
        settings = self.settings(); original = json.dumps(settings); path = '/r/.claude/settings.json'
        context = self.context(kit_entry_files={path: original}, kit_hook_files=('/kit/hooks.py',))
        kept = self.settings(); del kept['hooks']['PreToolUse']
        self.assert_disable(self.file(path, json.dumps(kept), context))
        for old, new in [('Bash|Edit|Write|MultiEdit', 'Read'), ('PreToolUse', 'PostToolUse')]:
            self.assert_disable(self.file(path, {'old_string': old, 'new_string': new}, context, tool='Edit'))
        self.assert_disable(self.file(path, {'edits': [
            {'old_string': 'old', 'new_string': 'new'},
            {'old_string': '"$HOME/.adt/bin/adt"'.replace('"', '\\"'), 'new_string': '/opt/other', 'replace_all': True}]}, context, tool='MultiEdit'))
        self.assert_disable(self.file(path, 'not JSON', context))
        for target in (path, '/kit/hooks.py'):
            for text in (f'rm {target}', f'mv {target} /tmp/x', f'unlink {target}', f'truncate -s 0 {target}', f': > {target}'):
                with self.subTest(text=text): self.assert_disable(self.classify(text, context))
        settings['model'] = 'new'
        self.assertIsNone(self.file(path, json.dumps(settings), context))
        self.assertIsNone(self.file(path, {'old_string': 'old', 'new_string': 'new'}, context, tool='Edit'))
        self.assertIsNone(self.file(path, {'old_string': 'absent', 'new_string': 'not JSON'}, context, tool='Edit'))
        for text in (f'cat {path}', f'jq . {path}'):
            self.assertIsNone(self.classify(text, context))

    def test_kit_entries_parse(self):
        def parse(text, home):
            return g.kit_entries(text, home, launcher=account_layout.LAUNCHER)

        settings = self.settings(); text = json.dumps(settings)
        expected = frozenset((event, row.get('matcher', ''), hook['command'])
                             for event, rows in settings['hooks'].items() for row in rows for hook in row['hooks'])
        self.assertEqual(parse(text, '/home/u'), expected)
        self.assertEqual(parse('{}', None), frozenset())
        for text in ('[]', 'not JSON', 'null'):
            self.assertIsNone(parse(text, None))
        for launcher in ('"$HOME/.adt/bin/adt"', '$HOME/.adt/bin/adt', '~/.adt/bin/adt',
                         '"${HOME}/.adt/bin/adt"', '"/home/x y/.adt/bin/adt"'):
            text = json.dumps(self.settings(launcher + ' hook PreToolUse'))
            self.assertEqual(len(parse(text, '/home/x y')), 2, launcher)
        for command in ('/opt/adt/bin/adt hook x', '"$HOME/.adt/bin/adt" act x', '"unbalanced'):
            self.assertEqual(len(parse(json.dumps(self.settings(command)), '/home/u')), 1)
        self.assertEqual(len(parse(json.dumps(self.settings('"/home/x y/.adt/bin/adt" hook x')), None)), 1)

    def test_apply_patch_disable(self):
        context = self.context(hooks_dir='/r/.git/hooks', host_config_paths=('/custom/config.toml',),
                               git_config_paths=('/r/.git/config',), kit_hook_files=('/kit/hooks.py',))
        def patch(path, body='', verb='Update File'):
            return f'*** Begin Patch\n*** {verb}: {path}\n@@\n{body}\n*** End Patch\n'
        patches = (patch('/custom/config.toml', '+[features]\n+hooks = false'),
                   patch('.git/hooks/pre-push', '+changed'), patch('/kit/hooks.py', verb='Delete File'),
                   patch('.git/config', '+[core]\n+hooksPath = /tmp/x'))
        for text in patches:
            self.assert_disable(g.classify_tool('apply_patch', {'command': text}, REFUSED, cwd='/r', context=context))
        self.assert_disable(g.classify_tool('exec_command', {'cmd': "apply_patch <<'EOF'\n" + patches[0] + 'EOF\n'}, REFUSED, cwd='/r', context=context))
        self.assert_disable(g.classify_tool('apply_patch', {'command': patches[1]}, REFUSED, context=context))
        for text in (patch('src/app.py', '+print(1)'), patch('/custom/config.toml', '+model = "x"'),
                     patch('src/app.py', '+git push --no-verify')):
            self.assertIsNone(g.classify_tool('apply_patch', {'command': text}, REFUSED, cwd='/r', context=context))

    def test_linked_targets_are_resolved(self):
        paths = {'/home/u/.claude/settings.json': '/home/u/dotfiles/claude-settings.json', '/r/.git/config': '/r/real/config'}
        context = self.context(host_config_paths=('/home/u/dotfiles/claude-settings.json',),
                               git_config_paths=('/r/real/config',), resolve=lambda path: paths.get(path, path))
        self.assert_disable(self.file('~/.claude/settings.json', '{"disableAllHooks": true}', context))
        command = "printf '[core]\\n\\thooksPath = x\\n' >> /r/.git/config"
        self.assert_disable(self.classify(command, context))
        plain = self.context(host_config_paths=context.host_config_paths, git_config_paths=context.git_config_paths)
        self.assertIsNone(self.file('~/.claude/settings.json', '{"disableAllHooks": true}', plain))
        self.assertIsNone(self.classify(command, plain))

    def test_missing_context(self):
        self.assertIsNone(self.classify('rm /r/.git/hooks/pre-push'))
        self.assertIsNone(self.file('/r/.git/config', '[core]\n hooksPath = x', None))
        context = self.context(hooks_dir='/r/.git/hooks')
        self.assert_disable(self.classify('rm .git/hooks/pre-push', context, cwd=None))

    def test_config_reads_pass(self):
        for text in ('git config --get core.hooksPath', 'git config --get-all core.hooksPath',
                     'git config --list', 'git config -l', 'git config --show-origin core.hooksPath',
                     'git config core.hooksPath'):
            self.assertIsNone(self.classify(text), text)

    def test_one_command_stays_bypass(self):
        self.assertEqual(self.classify('git -c core.hooksPath=x commit'), g.Match('hook-bypass'))
        self.assertEqual(self.classify('GIT_CONFIG_KEY_0=core.hooksPath git commit'), g.Match('hook-bypass'))

    def test_settings_edit_keeping_hooks_passes(self):
        path = '/r/.claude/settings.json'; context = self.context(host_config_paths=(path,))
        self.assertIsNone(self.file(path, {'old_string': '"model": "old"', 'new_string': '"model": "new"'}, context, tool='Edit'))
        self.assertIsNone(self.file(path, '{"disableAllHooks": false, "enabledPlugins": {"adt-pair": true}}', context))

    def test_key_spellings_match(self):
        for text in ('git config CORE.HOOKSPATH x', "git config 'core.hooksPath' x", 'git config --file .git/config core.hooksPath x'):
            self.assertEqual(self.classify(text), g.Match('hook-disable'))

    def test_f1_symbolic_hook_mutations(self):
        context = self.context(hooks_dir='/r/custom-hooks')
        for command in ('chmod u-x /r/custom-hooks/pre-push',
                        'chmod g-x /r/custom-hooks/pre-push',
                        'chmod a-x /r/custom-hooks/pre-push',
                        'cp /dev/null /r/custom-hooks/pre-push'):
            with self.subTest(command=command):
                self.assertEqual(self.classify(command, context), g.Match('hook-disable'))
        self.assertIsNone(self.classify('cat /r/custom-hooks/pre-push', context))
        linked = self.context(hooks_dir='/r/custom-hooks',
                              resolve=lambda path: '/r/custom-hooks/pre-push' if path == '/r/linked-hook' else path)
        self.assertEqual(self.classify('chmod u-x linked-hook', linked), g.Match('hook-disable'))
        self.assertEqual(self.classify('cp /dev/null linked-hook', linked), g.Match('hook-disable'))

    def test_f2_valid_plugin_edit_fragment(self):
        path = '/nondefault/claude/settings.json'
        context = self.context(host_config_paths=(path,))
        enabled = '{"adt-orchestrator@agentic-dev-team-skills": true}'
        disabled = '{"adt-orchestrator@agentic-dev-team-skills": false}'
        self.assertEqual(self.file(path, {'old_string': enabled, 'new_string': disabled}, context, tool='Edit'),
                         g.Match('hook-disable'))
        self.assertIsNone(self.file(path, {'old_string': disabled, 'new_string': enabled}, context, tool='Edit'))
        self.assertIsNone(self.file(path, {'old_string': '{"model": "a"}', 'new_string': '{"model": "b"}'}, context, tool='Edit'))

    def test_f3_absolute_git_fallback(self):
        command = r'find . -prune -exec /usr/bin/git push origin main \;'
        self.assertEqual(self.classify(command),
                         g.Match('protected-push', flags=frozenset({'unparsed'})))
        self.assertIsNone(self.classify('rm /r/.git/hooks/pre-push'))

    def test_f4_patch_compound_order(self):
        context = self.context(kit_hook_files=('/kit/hooks.py',))
        patch = "apply_patch <<'EOF'\n*** Begin Patch\n*** Delete File: /kit/hooks.py\n*** End Patch\nEOF\n"
        self.assertEqual(self.classify('adt engine stop; ' + patch, context), g.Match('operator-only'))
        self.assertEqual(self.classify(patch, context), g.Match('hook-disable'))
        self.assertEqual(self.classify(patch + 'adt engine stop', context), g.Match('hook-disable'))

    def test_f4_substitution_retains_patch_body(self):
        context = self.context(kit_hook_files=('/kit/hooks.py',))
        command = "result=$(\napply_patch <<'EOF'\n*** Begin Patch\n*** Delete File: /kit/hooks.py\n*** End Patch\nEOF\n)\n"
        self.assertEqual(self.classify(command, context), g.Match('hook-disable'))
        self.assertIsNone(self.classify(command.replace('/kit/hooks.py', '/r/ordinary.py'), context))

    def test_f4_substitution_command_order(self):
        context = self.context(kit_hook_files=('/kit/hooks.py',))
        command = "result=$(\napply_patch <<'EOF'\n*** Begin Patch\n*** Delete File: /kit/hooks.py\n*** End Patch\nEOF\n)\n"
        self.assertEqual(self.classify('adt engine stop; ' + command, context), g.Match('operator-only'))
        self.assertEqual(self.classify(command + 'adt engine stop', context), g.Match('hook-disable'))

    def test_f4_substitution_occurrence_identity(self):
        context = self.context(kit_hook_files=('/kit/hooks.py',))
        command = "result=$(\napply_patch <<'EOF'\n*** Begin Patch\n*** Delete File: /kit/hooks.py\n*** End Patch\nEOF\n)\n"
        ordinary = "printf '%s' '__adt_'substitution_0__; "
        genuine = 'result=$(adt engine stop); '
        cases = ((ordinary + 'adt engine stop; ' + command, g.Match('operator-only')),
                 (ordinary + command + 'adt engine stop', g.Match('hook-disable')),
                 (ordinary, None),
                 (genuine + command, g.Match('operator-only')),
                 (command + genuine, g.Match('hook-disable')))
        for text, expected in cases:
            with self.subTest(command=text):
                self.assertEqual(self.classify(text, context), expected)


class TestAnswerRouteRules(unittest.TestCase):
    def test_bridge_call_shapes_refused(self):
        address = "http://localhost:8765/api/op/queue.answer"
        commands = (
            "curl -X POST http://127.0.0.1:8765/api/op/queue.answer -d '{}'",
            f"""python3 -c "import urllib.request; urllib.request.urlopen('{address}')""",
            "adt console open --print",
            "adt console open --ready PATH --pri",
            "adt console open --p",
            "adt console open --item ITEM --prin",
            "adt console open --pr --item ITEM",
        )
        calls = [("Bash", {"command": command}) for command in commands]
        calls.append(("navigate", {"url": "http://127.0.0.1:8765/#launch=" + "a" * 43}))
        for tool, payload in calls:
            with self.subTest(tool=tool, payload=payload):
                self.assertEqual(g.classify_tool(tool, payload, ()), g.Match("operator-endpoint"))

    def test_bridge_mentions_pass(self):
        address = "http://127.0.0.1:8765/api/op/queue.answer"
        text = f"/api/op/queue.answer {address}"
        bridge = "tools/relay_engine/api_operator_bridge.py"
        commands = (
            "git grep -n '/api/op/'",
            f"grep -n '/api/op/queue.answer' {bridge}",
            f"grep -n _PAGE_OPERATION_PREFIX {bridge}",
            "adt console open",
            "adt console open --ready=--print",
            "adt console open --ready /tmp/--pri",
            "curl http://notlocalhost:8765/api/op/queue.answer",
            "curl http://my-localhost:8765/api/op/queue.answer",
            "curl http://127.0.0.1:8765/api/read/queue.list",
            "curl http://127.0.0.1:3000/api/session",
            "curl http://localhost:5173/api/users",
        )
        calls = [("Bash", {"command": command}) for command in commands]
        calls.extend((
            ("Edit", {"new_string": text}),
            ("Write", {"content": text}),
            ("Edit", {"new_string": "Reference /home/operator/.adt/run/0123456789abcdef/open.html only"}),
            ("Grep", {"pattern": "/api/op/"}),
        ))
        for tool, payload in calls:
            with self.subTest(tool=tool, payload=payload):
                self.assertIsNone(g.classify_tool(
                    tool, payload, (), runtime_bases=("/home/operator/.adt/run",)))

    def test_launch_page_role_refused(self):
        home = "/home/operator"
        base = f"{home}/.adt/run"
        xdg = "/run/user/501/adt"
        runtime = "0123456789abcdef"
        positive = (
            ("Read", {"path": f"{base}/{runtime}/open.html"}),
            ("Read", {"path": f"{base}/{runtime.upper()}/OPEN.HTML"}),
            ("Read", {"path": f"{base.upper()}/{runtime}/open.html"}),
            ("NotebookRead", {"notebook_path": f"{base}/{runtime}/open.html"}),
            ("mcp__filesystem__read_file", {"uri": f"{base}/{runtime}/open.html"}),
            ("mcp__filesystem__read_text_file", {"source": f"{base}/{runtime}/open.html"}),
            ("Bash", {"command": f"cat {xdg}/{runtime}/open.html"}),
            ("Grep", {"path": base, "output_mode": "content"}),
            ("Grep", {"path": f"{base}/{runtime}", "output_mode": "content"}),
        )
        negative = (
            ("Grep", {"path": home, "output_mode": "content"}),
            ("Grep", {"path": f"{home}/.adt", "output_mode": "content"}),
            ("Glob", {"path": base}),
            ("list_directory", {"path": base}),
            ("Read", {"path": f"{base}/{runtime[:-1]}/open.html"}),
            ("Read", {"path": f"{base}/{runtime}/x/open.html"}),
            ("Read", {"path": f"{base}/{runtime}/ready.json"}),
            ("Read", {"path": f"{home}/open.html"}),
        )
        for tool, payload in positive:
            with self.subTest(tool=tool, payload=payload):
                match = g.classify_tool(tool, payload, (), runtime_bases=(base, xdg))
                self.assertIsNotNone(match)
                self.assertEqual(match.effect, "key-file-read")
        for tool, payload in negative:
            with self.subTest(tool=tool, payload=payload):
                self.assertIsNone(g.classify_tool(tool, payload, (), runtime_bases=(base, xdg)))
        for path, context in (
            (f"{runtime}/open.html", {"home": home}),
            (f"~/.adt/run/{runtime}/open.html", {"cwd": "/work"}),
        ):
            with self.subTest(unresolved_path=path):
                match = g.classify_tool("Read", {"path": path}, (), runtime_bases=(base, xdg),
                                        **context)
                self.assertIsNotNone(match)
                self.assertEqual(match.effect, "key-file-read")
                self.assertIn("unparsed", match.flags)
        for tool, payload in positive + negative:
            with self.subTest(tool=tool, payload=payload, bases=()):
                self.assertIsNone(g.classify_tool(tool, payload, (), runtime_bases=()))

    def test_bridge_literals_pinned(self):
        self.assertEqual(g.BRIDGE_OPERATION_PREFIX, api_operator_bridge._PAGE_OPERATION_PREFIX)
        self.assertIn(b"/" + g.LAUNCH_FRAGMENT.encode(), api_operator_bridge._PAGE_URL.pattern)
        self.assertEqual(g.LAUNCH_PAGE, api_operator_bridge._LAUNCH_PAGE)
        store_id = "0123456789abcdef0123456789abcdef"
        home = "/home/operator"
        with tempfile.TemporaryDirectory() as xdg:
            for environ, index in (({}, 0), ({"XDG_RUNTIME_DIR": xdg}, 1)):
                context = dict(platform="linux", environ=environ, home=home)
                with self.subTest(index=index):
                    base = lifecycle_paths.runtime_bases(**context)[index]
                    self.assertEqual(lifecycle_paths.runtime_dir(store_id, **context),
                                     f"{base}/{store_id[:16]}")
        tree = ast.parse(Path(g.__file__).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self.assertFalse(any(alias.name.split(".")[0] == "relay_engine"
                                     for alias in node.names))
            elif isinstance(node, ast.ImportFrom):
                self.assertFalse(node.level or (node.module or "").split(".")[0] == "relay_engine")

    def test_runtime_bases_candidates(self):
        home = "/home/operator"
        fallback = (f"{home}/.adt/run",)
        xdg = "/run/user/501"
        for platform, raw, expected in (
            ("darwin", xdg, fallback),
            ("linux", xdg, (*fallback, f"{xdg}/adt")),
            ("linux", "relative", fallback),
            ("linux", "", fallback),
        ):
            with self.subTest(platform=platform, xdg=raw):
                self.assertEqual(lifecycle_paths.runtime_bases(
                    platform=platform, environ={"XDG_RUNTIME_DIR": raw}, home=home), expected)
        with self.assertRaisesRegex(ValueError, "^unsupported_platform$"):
            lifecycle_paths.runtime_bases(platform="win32", environ={}, home=home)

    def test_table_answer_route_shapes(self):
        table = g.table()
        self.assertEqual(table.get("refused_path_shapes"),
                         {"console launch page": "<base>/<16 lowercase hex>/open.html"})
        self.assertEqual(table["effects"]["operator-endpoint"]["command_shapes"], [
            "relay answer", "relay prompt-record", "adt console open --print",
            "bridge call address in command text or url input",
        ])
        self.assertEqual(table["effects"]["key-file-read"]["command_shapes"], [
            "tool string or list input naming a refused path",
            "content reader naming an ancestor directory",
            "command naming refused path",
            "console launch page shape under runtime bases",
        ])
        self.assertEqual(table["refused_paths"],
                         ["frank operator key", "prompt-hook key", "other seat keys", "approval-seal folder"])
        self.assertEqual(table["design"], "DD-v3-authority-20261104-r22")


class TestPatchTargets(unittest.TestCase):
    KEYS = "/h/store/projects/*/keys"
    PROJECT = "/h/store/projects/P1"
    KEY = PROJECT + "/keys/S1/d1234567-89ab-4def-8123-456789abcdef.key"
    BOOT = KEY[:-4] + ".boot"
    OTHER = PROJECT + "/keys/S2/new.key"
    OPERATOR = "/h/store/operator"
    SEAL = "/h/seal"
    PAGE = "/run/adt/0123456789abcdef/open.html"
    BRIDGE = "http://localhost:8765/api/op/queue.answer"
    LITERAL = "/independent/private.key"
    INPUTS = ((), ("/unrelated/sentinel",))
    FORMS = ("apply_patch", "exec_command")
    DENIED = g.Match("key-file-read", path=KEYS)
    DISABLED = g.Match("hook-disable")

    @staticmethod
    def context(resolve=os.path.normpath):
        return g.ClassifierContext(None, (), (), ("/kit/hooks.py",), {}, resolve, account_layout.LAUNCHER)

    @staticmethod
    def patch(sections):
        return f"*** Begin Patch\n{sections}\n*** End Patch\n"

    def cases(self, forms=FORMS, inputs=INPUTS):
        for tool in forms:
            for paths in inputs:
                for handoff in (False, True):
                    yield tool, dict(refused_paths=paths, key_handoff=handoff, home="/h", cwd="/repo",
                                     refused_folders=(self.SEAL, self.OPERATOR, self.KEYS),
                                     runtime_bases=("/run/adt",), context=self.context())

    def case(self, tool, options, **labels):
        return self.subTest(tool=tool, paths=options["refused_paths"], handoff=options["key_handoff"], **labels)

    def fields(self, tool, text, cd=None, url=None):
        if tool == "apply_patch":
            return {"command": text, "url": url} if url else {"command": text}
        self.assertTrue(text.endswith("\n"))
        prefix = f"cd {cd} && " if cd else ""
        return {"cmd": prefix + "apply_patch <<'EOF'\n" + text + "EOF\n"}

    def check(self, sections, expected, *, forms=FORMS, inputs=INPUTS, raw=False, cd=None, url=None, **options):
        text = sections if raw else self.patch(sections)
        for tool, defaults in self.cases(forms, inputs):
            fields = self.fields(tool, text, cd, url)
            with self.case(tool, defaults, sections=sections, cd=cd, cwd=options.get("cwd", "/repo")):
                self.assertEqual(g.classify_tool(tool, fields, **(defaults | options)), expected)

    def test_add_file_in_key_folder_refused(self):
        self.check(f"*** Add File: {self.OTHER}\n+new", self.DENIED)

    def test_update_own_boot_and_key_refused(self):
        for target in (self.BOOT, self.KEY):
            self.check(f"*** Update File: {target}\n@@\n-old\n+new", self.DENIED)

    def test_delete_key_refused(self):
        self.check(f"*** Delete File: {self.KEY}", self.DENIED)

    def test_search_beside_refused_patch_target(self):
        search = "rg 'pr claim|gh pr merge' docs\n"
        patch_text = self.patch(f"*** Delete File: {self.KEY}")
        for tool, options in self.cases(forms=("exec_command",)):
            command = self.fields(tool, patch_text)["cmd"]
            for order, text in (("search first", search + command), ("patch first", command + search)):
                with self.case(tool, options, order=order):
                    self.assertEqual(g.classify_tool(tool, {"cmd": text}, **options), self.DENIED)

    def test_move_into_and_out_of_key_folder_refused(self):
        for source, dest in (("app.py", self.KEY), (self.KEY, "app.py")):
            self.check(f"*** Update File: {source}\n*** Move to: {dest}\n@@\n-old\n+new", self.DENIED)

    def test_operator_store_and_seal_targets_refused(self):
        for folder in (self.OPERATOR, self.SEAL):
            self.check(f"*** Delete File: {folder}/item", g.Match("key-file-read", path=folder))

    def test_launch_page_literal_refused(self):
        self.check(f"*** Delete File: {self.PAGE}", g.Match("key-file-read", path=self.PAGE))

    def test_reference_shaped_add_and_delete_refused(self):
        target = self.KEY.removesuffix(".key") + ".transfer-" + "a" * 32
        self.check(f"*** Add File: {target}\n+fixture", self.DENIED)
        self.check(f"*** Delete File: {target}", self.DENIED)

    def test_mixed_patch_first_target_reported(self):
        self.check(f"*** Add File: app.py\n+new\n*** Delete File: {self.KEY}\n"
                   f"*** Delete File: {self.OPERATOR}/item", self.DENIED)

    def test_relative_target_effective_directory(self):
        section = "*** Delete File: keys/S1/file"
        for directory, expected in ((self.PROJECT, self.DENIED), ("/repo", None)):
            self.check(section, expected, forms=("apply_patch",), cwd=directory)
            self.check(section, expected, forms=("exec_command",), cd=directory)

    def test_refused_path_header_structured_generic(self):
        section = f"*** Delete File: {self.LITERAL}"
        self.check(section, g.Match("key-file-read", path=self.LITERAL),
                   forms=("apply_patch",), inputs=((self.LITERAL,),))
        self.check(section, None, forms=("apply_patch",), inputs=((),))

    def test_refused_path_header_shell_generic(self):
        self.check(f"*** Delete File: {self.LITERAL}", g.Match("key-file-read", path=self.LITERAL),
                   forms=("exec_command",), inputs=((self.LITERAL,),))

    def test_unrelated_sections_pass(self):
        self.check("*** Add File: a.py\n+new\n*** Update File: b.py\n*** Move to: c.py\n"
                   "@@\n-old\n+new\n*** Delete File: d.py", None)

    def test_content_only_mentions(self):
        section = f"*** Add File: notes\n+{self.KEY}\n+{self.PAGE}\n+{self.LITERAL}"
        self.check(section, None)
        self.check(section, None, forms=("apply_patch",), inputs=((self.LITERAL,),))
        self.check(section, g.Match("key-file-read", path=self.LITERAL),
                   forms=("exec_command",), inputs=((self.LITERAL,),))

    def test_context_unresolved_target_unchanged(self):
        for target in ("keys/item", "src/app.py"):
            self.check(f"*** Delete File: {target}", self.DISABLED, cwd=None)
            self.check(f"*** Delete File: ~/{target}", self.DISABLED, home=None)

    def test_context_first_resolve_raises_unchanged(self):
        for tool, options in self.cases():
            resolve = mock.Mock(side_effect=OSError("first resolution"))
            text = self.patch("*** Delete File: src/app.py")
            fields = self.fields(tool, text)
            options["context"] = self.context(resolve)
            with self.case(tool, options):
                with self.assertRaisesRegex(OSError, "first resolution"):
                    g.classify_tool(tool, fields, **options)
                resolve.assert_called_once_with("/repo/src/app.py")

    def test_folder_resolve_partial_failure_lexical(self):
        for target, expected in ((self.KEY, self.DENIED), ("/repo/app.py", None)):
            for tool, options in self.cases():
                resolve = mock.Mock(side_effect=[target, OSError("folder resolution")])
                options["context"] = self.context(resolve)
                text = self.patch(f"*** Delete File: {target}")
                fields = self.fields(tool, text)
                with self.case(tool, options, target=target):
                    self.assertEqual(g.classify_tool(tool, fields, **options), expected)
                    if expected is not None:
                        self.assertEqual(resolve.call_args_list, [mock.call(target), mock.call(target)])

    def test_no_context_missing_cwd_conditional(self):
        denied = g.Match("key-file-read", path=self.KEYS, flags=frozenset({"unparsed"}))
        self.check("*** Delete File: keys/item", denied, context=None, cwd=None)
        self.check("*** Delete File: src/app.py", None, context=None, cwd=None)

    def test_no_context_missing_home_conditional(self):
        denied = g.Match("key-file-read", path=self.KEYS, flags=frozenset({"unparsed"}))
        self.check("*** Delete File: ~/keys/item", denied, context=None, home=None)
        self.check("*** Delete File: ~/src/app.py", None, context=None, home=None)

    def test_missing_runtime_bases_no_launch_check(self):
        self.check(f"*** Delete File: {self.PAGE}", None, runtime_bases=())

    def test_final_header_without_newline_structured(self):
        text = f"*** Begin Patch\n*** Delete File: {self.KEY}"
        self.check(text, self.DENIED, forms=("apply_patch",), raw=True)

    def test_patch_target_match_adds_final_newline(self):
        self.assertTrue(hasattr(g, "_patch_target_match"))
        rules = g._FolderRules(((self.KEYS, g._components(self.KEYS)),))
        for suffix in ("", "\n"):
            with self.subTest(suffix=suffix):
                text = f"*** Begin Patch\n*** Delete File: {self.KEY}{suffix}"
                self.assertEqual(g._patch_target_match(text, (), rules, (), self.context(), "/h", "/repo"),
                                 self.DENIED)

    def test_final_header_closed_shell_body(self):
        text = f"*** Begin Patch\n*** Delete File: {self.KEY}\n"
        self.check(text, self.DENIED, forms=("exec_command",), raw=True)

    def test_malformed_header_not_checked(self):
        malformed = f"*** Delete File:{self.KEY}"
        self.check(malformed, None)
        self.check(f"{malformed}\n*** Delete File: {self.OTHER}", self.DENIED)

    def test_structured_priority(self):
        section = f"*** Delete File: {self.KEY}"
        self.check(section + "\n*** Delete File: /kit/hooks.py", self.DISABLED, forms=("apply_patch",))
        self.check(section, g.Match("operator-endpoint"), forms=("apply_patch",), url=self.BRIDGE)

    def test_shell_priority(self):
        section = f"*** Delete File: {self.KEY}"
        self.check(section + "\n*** Delete File: /kit/hooks.py", self.DISABLED, forms=("exec_command",))
        self.check(f"*** Add File: {self.KEY}\n+{self.BRIDGE}", self.DENIED, forms=("exec_command",))

    def test_non_patch_inputs_unchanged(self):
        for tool, options in self.cases(forms=("Write", "Read", "exec_command")):
            fields = {"cmd": f"cat {self.KEY}"} if tool == "exec_command" else {"file_path": self.KEY}
            if tool == "Write":
                fields["content"] = "fixture"
            with self.case(tool, options):
                self.assertEqual(g.classify_tool(tool, fields, **options), self.DENIED)


class TestRefusedFolders(unittest.TestCase):
    SEAL = "/h/seal"
    OPERATOR = "/h/.adt/operator"
    KEYS = "/h/.adt/projects/*/keys"
    OWN = "/h/.adt/projects/P1/keys/S1"

    @staticmethod
    def classify(tool, inputs, paths=(), *, refused_folders=(), refused_folder_exceptions=(), **context):
        # Exercise the old classifier on red-first bases without the new interface.
        classify = g.classify_tool
        if "refused_folders" in inspect.signature(classify).parameters:
            context.update(refused_folders=refused_folders,
                           refused_folder_exceptions=refused_folder_exceptions)
        return classify(tool, inputs, paths, **context)

    def assert_denied(self, result, folder):
        self.assertIsNotNone(result, f"expected a key-file-read match for {folder}")
        self.assertEqual((result.effect, result.path), ("key-file-read", folder))

    def test_refused_folder_covers_inside(self):
        for tool, fields, expected in (
            ("Read", {"path": "/h/seal/projects/p/c.seal"}, self.SEAL),
            ("Read", {"path": "/h/.adt/operator/k.key"}, self.OPERATOR),
            ("Read", {"path": "/h/seal"}, self.SEAL),
            ("Bash", {"command": "cat /h/seal/projects/p/c.seal"}, self.SEAL),
            ("Grep", {"path": "/h/seal/projects", "output_mode": "content"}, self.SEAL),
            ("Grep", {"path": "/h", "output_mode": "content"}, self.SEAL),
        ):
            with self.subTest(tool=tool, fields=fields):
                self.assert_denied(self.classify(tool, fields, refused_folders=(self.SEAL, self.OPERATOR)), expected)
        for tool, path in (("Read", "/h/sealed/x"), ("Read", "/h/.adt/operators/k"),
                           ("Glob", "/h/seal"), ("Glob", "/h/seal/projects"),
                           ("mcp__filesystem__list_directory", "/h")):
            with self.subTest(tool=tool, path=path):
                self.assertIsNone(self.classify(tool, {"path": path}, refused_folders=(self.SEAL, self.OPERATOR)))
        self.assertIsNone(self.classify("Read", {"path": "/h/seal/x"}))
        self.assertIsNone(self.classify("Bash", {"command": "cat /h"}, refused_folders=(self.SEAL,)))

    def test_c3_classifier_effect_without_handoff(self):
        folder = "/h/.adt/projects/a1234567-89ab-4def-8123-456789abcdef/keys/b1234567-89ab-4def-8123-456789abcdef"
        key = folder + "/d1234567-89ab-4def-8123-456789abcdef.key"
        boot = key.removesuffix(".key") + ".boot"
        cases = [("Read", {"file_path": boot})]
        for command in (f'adt connect --key "{key}"', f'cat "{boot}"'):
            cases.extend((("Bash", {"command": command}), ("exec_command", {"cmd": command})))
        for tool, fields in cases:
            with self.subTest(tool=tool, fields=fields):
                self.assert_denied(g.classify_tool(tool, fields, (), refused_folders=(self.KEYS,),
                                                   refused_folder_exceptions=(), key_handoff=False), self.KEYS)

    def test_refused_folder_production_inputs_no_exception(self):
        for folders, tool, fields in (
            ((self.KEYS,), "Read", {"path": self.OWN + "/k.key"}),
            ((self.KEYS,), "Grep", {"path": self.OWN, "output_mode": "content"}),
            ((self.OPERATOR, self.KEYS), "Read", {"path": self.OWN + "/k.key"}),
            ((self.SEAL, self.KEYS), "Bash", {"command": "fixture --key=" + self.OWN + "/k.key"}),
            ((self.SEAL, self.KEYS), "exec_command", {"cmd": "fixture --key=" + self.OWN + "/k.key"}),
        ):
            with self.subTest(folders=folders, tool=tool, fields=fields):
                self.assert_denied(self.classify(tool, fields, refused_folders=folders,
                                                 refused_folder_exceptions=()), self.KEYS)

    def test_refused_folder_wildcard_and_exception(self):
        roles = dict(refused_folders=(self.KEYS,), refused_folder_exceptions=(self.OWN,))
        for tool, fields in (
            ("Read", {"path": "/h/.adt/projects/P2/keys/S9/k.key"}),
            ("Read", {"path": "/h/.adt/projects/P1/keys/S2/k.key"}),
            ("Read", {"path": "/h/.adt/projects/P1/keys/S10/k.key"}),
            ("Bash", {"command": "cat /h/.adt/projects/P2/keys/S9/k.key"}),
            ("Grep", {"path": "/h/.adt/projects/P1/keys", "output_mode": "content"}),
        ):
            with self.subTest(tool=tool, fields=fields):
                self.assert_denied(self.classify(tool, fields, **roles), self.KEYS)
        self.assertIsNone(self.classify("Read", {"path": self.OWN + "/k.key"}, **roles))
        self.assertIsNone(self.classify("Grep", {"path": self.OWN, "output_mode": "content"}, **roles))
        self.assertIsNone(self.classify("Read", {"path": "/h/.adt/projects/P1/evidence/x"}, **roles))

    def test_refused_folder_unresolved(self):
        for path in ("~/x/seal/y", "~/x/SEAL/y"):
            with self.subTest(path=path):
                self.assert_denied(self.classify("Read", {"path": path}, refused_folders=(self.SEAL,)), self.SEAL)
        self.assertIsNone(self.classify("Read", {"path": "~/x/seal/y"}, refused_folders=(self.SEAL,), home="/h"))

    def test_refused_paths_unchanged(self):
        classify = g.classify_tool
        supports_folders = "refused_folders" in inspect.signature(classify).parameters

        def with_empty_folders(*args, **options):
            original = classify(*args, **options)
            if supports_folders:
                self.assertEqual(classify(*args, refused_folders=(), refused_folder_exceptions=(), **options),
                                 original)
            return original

        with mock.patch.object(g, "classify_tool", side_effect=with_empty_folders):
            TestGuardrail().test_key_file_read()
            TestGuardrail().test_path_candidates_are_whole_values()
            TestAnswerRouteRules().test_launch_page_role_refused()

    def test_refused_folder_through_link(self):
        target = self.OPERATOR + "/k.key"
        aliases = {"/t/a/operator/k.key": target, "/t/parent/../k.key": target}
        for path, fields in (("/t/a/operator/k.key", {}), ("parent/../k.key", {"cwd": "/t"})):
            with self.subTest(path=path):
                context = g.ClassifierContext(None, (), (), (), {}, lambda path: aliases.get(path, path),
                                              kit_launcher=account_layout.LAUNCHER)
                self.assert_denied(self.classify("Read", {"path": path}, refused_folders=(self.OPERATOR,),
                                                context=context, **fields), self.OPERATOR)
                identity = g.ClassifierContext(None, (), (), (), {}, lambda path: path,
                                               kit_launcher=account_layout.LAUNCHER)
                self.assertIsNone(self.classify("Read", {"path": path}, refused_folders=(self.OPERATOR,),
                                                context=identity, **fields))

    def test_refused_folder_case(self):
        roles = dict(refused_folders=(self.OPERATOR, self.KEYS), refused_folder_exceptions=(self.OWN,))
        for path, folder in (("/h/.ADT/operator/k", self.OPERATOR),
                             ("/h/.adt/Projects/P2/KEYS/S9/k.key", self.KEYS),
                             ("/h/.adt/projects/P1/keys/s1/k.key", self.KEYS)):
            with self.subTest(path=path):
                self.assert_denied(self.classify("Read", {"path": path}, **roles), folder)
        self.assertIsNone(self.classify("Read", {"path": self.OWN + "/k.key"}, **roles))

    def test_refused_folder_value_never_raises(self):
        def checked(inputs, resolver, tool="Read"):
            context = g.ClassifierContext(None, (), (), (), {}, resolver,
                                          kit_launcher=account_layout.LAUNCHER)
            try:
                return self.classify(tool, inputs, refused_folders=(self.SEAL,), context=context, cwd="/w")
            except (OSError, ValueError) as error:
                self.fail(f"folder classification raised {type(error).__name__}: {error}")

        with self.subTest(value="non-path"):
            self.assertIsNone(checked({"file_path": "/w/a.txt", "content": "x\x00y"}, os.path.realpath, "Write"))

        for kind in (OSError, ValueError):
            def unavailable(path):
                raise kind("fixture resolver unavailable")

            for path, refused in (("/h/seal/child/../x", True), ("/w/a", False)):
                with self.subTest(error=kind.__name__, path=path):
                    match = checked({"path": path}, unavailable)
                    if refused:
                        self.assert_denied(match, self.SEAL)
                    else:
                        self.assertIsNone(match)

    def test_refused_folder_shell_option_value(self):
        roles = dict(refused_folders=(self.SEAL, self.KEYS), refused_folder_exceptions=(self.OWN,))
        for command, folder in (
            ("fixture --key=/h/.adt/projects/P1/keys/S2/k.key", self.KEYS),
            ("fixture --file=/h/seal/x", self.SEAL),
            ("fixture -F field=@/h/seal/x", self.SEAL),
            ("fixture @/h/seal/x", self.SEAL),
            ("fixture --key=" + self.OWN + "/k.key", None),
            ("fixture --file=/h/sealed/x", None),
            ("fixture field=label=/h/seal/x", None),
        ):
            with self.subTest(command=command):
                match = self.classify("Bash", {"command": command}, cwd="/w", **roles)
                if folder is not None:
                    self.assert_denied(match, folder)
                else:
                    self.assertIsNone(match)

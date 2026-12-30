"""Connect against real local records and a typed service stand-in."""
import argparse
from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout
from dataclasses import replace
from itertools import repeat
import importlib
import importlib.util
import io
import json
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from adapters import resolver, seat_record, window_record
from tools.adapters.tests.account_fixture import disposable_account, use_account
from relay_engine import api_client


# This guard only bounds a hung child; the test checks its exit signal and files.
KILLED_CONNECT_CHILD_TIMEOUT_SECONDS = 60

HOST = "codex"
HOST_SESSION = "root-session"
THREAD = "stable-thread"
WINDOW = "cx-" + THREAD
IDENTITY = {"seat_id": "seat-b", "seat_address": "lane-b.implementer", "project_id": "project-b"}
SIGNED = {"session_id": "session-b", "generation": 2, "seat_id": "seat-b", "project_id": "project-b"}
WINDOW_MISMATCH = ("adt connect: this window's record names a different project or seat than this key. "
                   "This command did not connect. Tell the operator.\n")
RETIRED = api_client.ApiErrorValue("E_API_AUTH", "auth", {"kind": "credential_rejected"}, "sign_in_first")
D1 = "adt connect: this Codex gives no session id (CODEX_SESSION_ID); connect is not possible from it"
NO_MONITOR = ("doorbell: unavailable — this host has no monitor tool. Check with adt inbox "
              "lane-b.implementer@PROJECT and read each relay with adt read <relay_id>. "
              "PROJECT is the project name in your boot file or in your first message, not the project ID. "
              "The operator may also paste a pointer.")
CLAUDE_HINT = ('If your role skill is not loaded, load it now. It starts the doorbell. '
               'Until you see "relay-monitor: armed for lane-b.implementer" with your own address, '
               'check with adt inbox and read each relay with adt read <relay_id>.')


def codex_success(count="0 deliverable now", *, root=Path(__file__).resolve().parents[3]):
    return (
        f"connected as lane-b.implementer in project-b: {count}; doorbell not confirmed\n"
        "To start the doorbell, call the monitor tool with action list. Only if no watch runs "
        f"relay-monitor.py follow --host codex --session {THREAD}, call the monitor tool with action start, "
        f'command {shlex.quote(sys.executable)} "{root}/tools/adapters/relay-monitor.py" '
        f'follow --host codex --session {THREAD} --plugin-root "{root}", '
        'and description "Relay arrivals for the seat bound to this session".\n'
        'Until you see "relay-monitor: armed for lane-b.implementer" with your own address, '
        'check with adt inbox lane-b.implementer@PROJECT and read each relay with adt read <relay_id>. '
        'PROJECT is the project name in your boot file or in your first message, not the project ID.\n'
        'If the monitor tool is absent, make no call against it. No doorbell starts in this chat. '
        'Check with adt inbox lane-b.implementer@PROJECT and read each relay with adt read <relay_id>. '
        'Do not run adt connect again.\n'
    )


W3_PLAIN = {
    ("ended", "done"): "adt connect: this window's record could not be written; that session was ended and this window's seat record is as it was; run adt connect again",
    ("not_established", "done"): "adt connect: this window's record could not be written; ending that session failed or got no answer, so it may still be signed in; this window's seat record is as it was; run adt connect again",
    ("ended", "failed"): "adt connect: this window's record could not be written; that session was ended, but the seat record for this window could not be put back; run adt connect again",
    ("not_established", "failed"): "adt connect: this window's record could not be written; ending that session failed or got no answer, so it may still be signed in, and the seat record for this window could not be put back; run adt connect again",
}
W3_SWITCH = {
    "ended": "adt connect: this window's record could not be written while switching; that session was ended, so this window is not connected; run the same adt connect --switch command again",
    "not_established": "adt connect: this window's record could not be written while switching; ending that session failed or got no answer, so it may still be signed in; this window is not connected; run the same adt connect --switch command again",
}


class ConnectTests(unittest.TestCase):
    INCOMPLETE_LIST = ("adt connect: The list may be incomplete. Some relays from other projects are unavailable. "
                       "Run adt connect --list again later.\n")

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        use_account(self, self.home)
        self.key = self.home / "key-b"
        self.key.touch(mode=0o600)
        self.ready = str(self.home / "ready")
        self.env = {"CODEX_THREAD_ID": THREAD, "CODEX_SESSION_ID": HOST_SESSION,
                    "CLAUDE_CODE_SESSION_ID": "inherited-do-not-use", "ADT_READY_FILE": self.ready}
        self.trace = []
        self.key_reads = []
        self.key_files = None

    def module(self):
        name = "adapters.connect"
        self.assertIsNotNone(importlib.util.find_spec(name), "connect is absent")
        return importlib.import_module(name)

    def record(self):
        return seat_record.read(HOST, HOST_SESSION, home=self.home)

    def _run_list(self, rows, *, pages=None, acks=(), resume=SIGNED, connected=True, fail_output=False):
        module = self.module()
        if connected and window_record.read(WINDOW, home=self.home) is None:
            self.assertEqual(self.run_connect()[0], 0)
        before = window_record.read(WINDOW, home=self.home)

        class Output(io.StringIO):
            def write(inner, data):
                if fail_output:
                    raise BrokenPipeError()
                return super().write(data)

        out, err = Output(), io.StringIO()
        trace = []
        holder = None
        responses = iter(pages if pages is not None else [{"rows": rows, "more": "0"}])
        acknowledgements = iter(acks)

        class Client:
            def call(self, operation, args, *, deadline):
                nonlocal holder
                trace.append((operation, dict(args), out.getvalue()))
                if operation == "session.resume":
                    return resume
                if operation == "delivery.list":
                    holder = args["holder_id"]
                    return next(responses)
                if operation == "delivery.acknowledge":
                    result = next(acknowledgements, {"outcome": "first"})
                    if isinstance(result, Exception):
                        raise result
                    return result
                raise AssertionError(operation)

            def close(self):
                trace.append(("closed", {}, out.getvalue()))

        def open_client(ready, *, deadline):
            self.assertEqual(ready.path, self.ready)
            return Client()

        def drain_share(**kwargs):
            self.assertEqual(kwargs["ready_path"], self.ready)
            self.assertLessEqual(kwargs["share_s"], 2.0)
            trace.append(("replay", {}, out.getvalue()))

        with (
            redirect_stdout(out), redirect_stderr(err),
            patch.object(api_client, "read_key_file", return_value=api_client.SeatKey("id-b", "scratch-key")),
            patch.object(api_client, "read_ready_file", side_effect=lambda path: api_client.ReadyFile(
                path, str(self.home / "socket"), "store", "build", "schema", 1)),
            patch.object(module.pending_ends, "drain_share", side_effect=drain_share),
        ):
            rc = module.run_list(argparse.Namespace(switch=False), self.env,
                                 open_client=open_client, home=self.home)
        self.assertEqual(window_record.read(WINDOW, home=self.home), before)
        return rc, out.getvalue(), err.getvalue(), trace, holder

    def test_connect_list_acknowledges_printed_rows(self):
        from adapters.delivery_lines import arrival_line

        from tools.adapters.tests.test_delivery_lines import ROW, TAIL

        senders = [(ROW["sender"], ROW["sender"]), ("operator", "operator"),
                   ("system", "system"), (None, "a closed team")]
        rows = [{**ROW, "sender": sender, "path": "/legacy/relay.md",
                 "relay_id": "relay-01" if i == 0 else f"relay-0{i + 1}"}
                for i, (sender, _) in enumerate(senders)]
        rc, out, err, trace, holder = self._run_list(rows)
        self.assertEqual((rc, err), (0, ""))
        lines = out.splitlines()
        self.assertEqual(lines, [arrival_line(row) for row in rows])
        for row, line, (_, label) in zip(rows, lines, senders, strict=True):
            tail = TAIL.replace(ROW["relay_id"], row["relay_id"])
            self.assertEqual(line, f"relay: {row['relay_id']} from {label}: Review ready" + tail)
            self.assertNotIn(row["path"], line)
        self.assertEqual([event[0] for event in trace], [
            "session.resume", "delivery.list", *["delivery.acknowledge"] * len(rows), "replay", "closed",
        ])
        self.assertEqual(trace[1][1]["claim"], "true")
        self.assertEqual(trace[1][1]["holder_kind"], "list")
        for index, row in enumerate(rows):
            _, args, printed = trace[index + 2]
            self.assertEqual(args, {"relay_id": row["relay_id"], "holder_id": holder})
            self.assertEqual(printed.splitlines(), lines[:index + 1])

    def test_connect_list_never_signs_in(self):
        rc, out, err, trace, _ = self._run_list([])
        self.assertEqual((rc, out, err), (0, "", ""))
        self.assertEqual([event[0] for event in trace], ["session.resume", "delivery.list", "replay", "closed"])
        self.assertEqual(trace[0][1]["session_id"], SIGNED["session_id"])

    def test_connect_list_ack_retry_preserves_row_and_holder(self):
        row = {"relay_id": "r", "sender": None, "subject": "Review"}
        transient = api_client.ApiErrorValue("E_API_UNAVAILABLE", "temporary",
                                            {"kind": "runtime_not_ready"}, "retry")
        for first, reconnect in ((transient, False), (api_client.EndpointUnavailable("unknown"), True)):
            with self.subTest(reconnect=reconnect):
                rc, out, err, trace, holder = self._run_list([row], acks=(first,))
                self.assertEqual((rc, err), (0, ""))
                self.assertEqual(len(out.splitlines()), 1)
                acks = [(args, printed) for op, args, printed in trace if op == "delivery.acknowledge"]
                self.assertEqual(acks, [({"relay_id": "r", "holder_id": holder}, out)] * 2)
                self.assertEqual(sum(op == "session.resume" for op, _, _ in trace), 1 + reconnect)
                self.assertEqual(sum(op == "delivery.list" for op, _, _ in trace), 1)

    def test_connect_list_broken_stdout_does_not_acknowledge(self):
        row = {"relay_id": "r", "sender": None, "subject": "Review"}
        rc, out, _, trace, _ = self._run_list([row], fail_output=True)
        self.assertEqual((rc, out), (1, ""))
        self.assertEqual([op for op, _, _ in trace], ["session.resume", "delivery.list", "closed"])

    def test_connect_list_pages_until_more_is_zero(self):
        rows = [{"relay_id": relay, "sender": None, "subject": "Review"} for relay in ("a", "b")]
        pages = [{"rows": [row], "more": str(more)} for row, more in zip(rows, (1, 0), strict=True)]
        rc, out, err, trace, holder = self._run_list(rows, pages=pages)
        self.assertEqual((rc, err, len(out.splitlines())), (0, "", 2))
        self.assertEqual([args["holder_id"] for op, args, _ in trace if op == "delivery.list"], [holder, holder])
        self.assertEqual([args["relay_id"] for op, args, _ in trace if op == "delivery.acknowledge"], ["a", "b"])

    def test_connect_list_pages_on_foreign_more(self):
        from adapters.delivery_lines import arrival_line
        rows = [{"relay_id": "a", "sender": None, "subject": "Review", "source_project": "alpha"},
                {"relay_id": "b", "sender": "beta.planner", "subject": "More", "source_project": "beta"}]
        pages = [{"rows": [rows[0]], "more": "0", "foreign_more": "true"},
                 {"rows": [rows[1]], "more": "0", "foreign_more": "false"}]
        rc, out, err, trace, holder = self._run_list(rows, pages=pages)
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(out.splitlines(), [arrival_line(row) for row in rows])
        self.assertEqual([args["holder_id"] for op, args, _ in trace if op == "delivery.list"], [holder, holder])
        self.assertEqual([args["relay_id"] for op, args, _ in trace if op == "delivery.acknowledge"], ["a", "b"])

    def test_connect_list_reports_incomplete_when_nothing_advances(self):
        page = {"rows": [], "more": "0", "foreign_more": "true"}
        rc, out, err, trace, _ = self._run_list([], pages=[page])
        self.assertEqual((rc, out), (0, ""))
        self.assertEqual(err, self.INCOMPLETE_LIST)
        self.assertEqual([event[0] for event in trace], ["session.resume", "delivery.list", "replay", "closed"])

    def test_connect_list_stops_when_nothing_advances_despite_foreign_more(self):
        rows = [{"relay_id": "a", "sender": None, "subject": "Review", "source_project": "alpha"}]
        pages = [{"rows": rows, "more": "0", "foreign_more": "true"},
                 {"rows": rows, "more": "0", "foreign_more": "true"}]
        refusal = api_client.ApiErrorValue("E_API_CONFLICT", "conflict", {"kind": "claim_not_held"}, "retry")
        rc, out, err, trace, _ = self._run_list(rows, pages=pages, acks=(refusal,))
        self.assertEqual((rc, err, len(out.splitlines())), (0, self.INCOMPLETE_LIST, 1))
        self.assertEqual(sum(op == "delivery.list" for op, _, _ in trace), 1)

    def test_connect_list_refuses_unconnected_without_wire_calls(self):
        disconnected = window_record.WindowRecord(WINDOW, HOST, HOST_SESSION, SIGNED["seat_id"],
                                                   IDENTITY["seat_address"], SIGNED["project_id"], str(self.key),
                                                   SIGNED["session_id"], SIGNED["generation"], self.ready, False, 1)
        window_record.write(disconnected, home=self.home)
        rc, out, err, trace, _ = self._run_list([], connected=False)
        self.assertEqual((rc, out, trace), (1, "", []))
        self.assertIn("this window is not connected", err)

    def test_connect_list_refuses_changed_resumed_window_without_claim(self):
        for attr, value in (("session_id", "other"), ("generation", 3), ("seat_id", "other"),
                            ("project_id", "other")):
            with self.subTest(attribute=attr):
                rc, out, err, trace, _ = self._run_list([], resume={**SIGNED, attr: value})
                self.assertEqual((rc, out), (1, ""))
                self.assertIn("this window's session changed", err)
                self.assertEqual([op for op, _, _ in trace], ["session.resume", "closed"])

    def test_connect_list_filters_only_final_row_refusals(self):
        rows = [{"relay_id": relay, "sender": None, "subject": "Review"} for relay in ("a", "b")]
        cases = (("claim_not_held", 0, 2), ("not_a_recipient", 0, 2), ("session_not_current", 1, 1))
        for kind, expected_rc, expected_acks in cases:
            with self.subTest(kind=kind):
                refusal = api_client.ApiErrorValue("E_API_AUTH", "auth", {"kind": kind}, "sign_in")
                rc, out, _, trace, _ = self._run_list(rows, acks=(refusal,))
                self.assertEqual((rc, len(out.splitlines())), (expected_rc, expected_acks))
                self.assertEqual([args["relay_id"] for op, args, _ in trace if op == "delivery.acknowledge"],
                                 [row["relay_id"] for row in rows[:expected_acks]])

    def _list_during_doorbell_rearm(self, *, expired):
        from adapters.delivery_lines import arrival_line
        from relay_engine.tests import test_api_delivery

        service = test_api_delivery.TestDelivery("test_list_with_and_without_claim")
        self.addCleanup(service.doCleanups)
        service.setUp()
        signed_state = service.states["implementer"]
        binding = signed_state.binding
        state = replace(signed_state, binding=None)
        key_id, secret = service.keys["implementer"]
        window_record.write(window_record.WindowRecord(
            WINDOW, HOST, HOST_SESSION, binding.seat_id, "platform.implementer", binding.project_id,
            str(self.key), binding.session_id, binding.generation, self.ready, True, 1,
        ), home=self.home)
        relay = service.admit(0)["relay_id"]
        service.tick = repeat(100_000)
        service.success(service.report("armed"))
        doorbell_lines = []
        acknowledgements = []

        class Client:
            def call(inner, operation, args, *, deadline):
                nonlocal state
                result = service.invoke(operation, args, state=state, connection="list-connection")
                state = result.state
                if operation == "delivery.acknowledge":
                    acknowledgements.append(result.response)
                if "error" in result.response:
                    error = result.response["error"]
                    return api_client.ApiErrorValue(error["code"], error["class"], error["cause"], error["remedy"])
                return result.response["result"]

            def close(inner):
                pass

        class PausedOutput(io.StringIO):
            def write(inner, text):
                if text.startswith("relay: "):
                    service.tick = repeat(131_000 if expired else 101_000)
                    service.success(service.report("armed", "replacement"))
                    page = service.success(service.wait(instance_id="replacement"))
                    if expired:
                        self.assertEqual([row["relay_id"] for row in page["rows"]], [relay])
                        service.success(service.claim(relay, "replacement"))
                        doorbell_lines.append(arrival_line(page["rows"][0]))
                        self.assertEqual(service.success(service.acknowledge(relay, "replacement")), {"outcome": "first"})
                    else:
                        self.assertEqual(page["rows"], [])
                return super().write(text)

        out, err = PausedOutput(), io.StringIO()
        module = self.module()
        with (
            redirect_stdout(out), redirect_stderr(err),
            patch.object(api_client, "read_key_file", return_value=api_client.SeatKey(key_id, secret)),
            patch.object(api_client, "read_ready_file", side_effect=lambda path: api_client.ReadyFile(
                path, str(self.home / "socket"), "store", "build", "schema", 1)),
        ):
            rc = module.run_list(argparse.Namespace(switch=False), self.env,
                                 open_client=lambda ready, *, deadline: Client(), home=self.home)
        self.assertEqual((rc, err.getvalue()), (0, ""))
        self.assertEqual(len(out.getvalue().splitlines()), 1)
        self.assertIn("adt read " + relay, out.getvalue())
        response, = acknowledgements
        if expired:
            self.assertEqual(doorbell_lines, out.getvalue().splitlines())
            self.assertEqual(response["error"]["cause"]["kind"], "claim_not_held")
            self.assertEqual(service.stored_mark(relay), (131_000, binding.generation))
        else:
            self.assertEqual(doorbell_lines, [])
            self.assertEqual(response["result"], {"outcome": "first"})
            self.assertEqual(service.stored_mark(relay), (101_000, binding.generation))

    def test_list_paused_keeps_claim_through_rearm(self):
        self._list_during_doorbell_rearm(expired=False)

    def test_list_lease_expiry_prints_twice_acks_once(self):
        self._list_during_doorbell_rearm(expired=True)

    def run_connect(self, *, key=None, environ=None, signed=SIGNED, identified=IDENTITY,
                    switch=False, resumed=None, end_value=None, key_error=None, first_key_error=None, clock=time,
                    observe=lambda *_args: None, without_monitor_tool=False, report=None, deliverable=None):
        module = self.module()
        trace, record = self.trace, self.record

        class Client:
            report_connection_lost = False

            def identify(self, key, *, deadline):
                trace.append(("identify", record(), key.key_id, deadline))
                observe("identify", deadline)
                return identified

            def sign_in(self, key, host, host_session_id, operation_key, *, deadline):
                trace.append(("sign-in", record(), host, host_session_id, deadline))
                observe("sign-in", deadline)
                return signed(deadline) if callable(signed) else signed

            def call(self, operation, args, *, deadline):
                if self.report_connection_lost:
                    trace.append(("closed-attempt", operation))
                    raise api_client.EndpointUnavailable("unknown")
                trace.append((operation, dict(args), record(), deadline))
                observe(operation, deadline)
                if operation == "session.doorbell-state":
                    if callable(report):
                        return report(args, deadline)
                    if isinstance(report, Exception):
                        self.report_connection_lost = isinstance(report, api_client.EndpointUnavailable)
                        raise report
                    return {} if report is None else report
                if operation == "delivery.list":
                    if callable(deliverable):
                        return deliverable(args, deadline)
                    if isinstance(deliverable, Exception):
                        raise deliverable
                    return {"rows": [], "more": "0"} if deliverable is None else deliverable
                if operation == "session.resume":
                    if isinstance(resumed, Exception):
                        raise resumed
                    return {"session_id": "session-a"} if resumed is None else resumed
                if operation == "session.end":
                    if callable(end_value):
                        return end_value(args)
                    if isinstance(end_value, Exception):
                        raise end_value
                    return {"ended_at": 1} if end_value is None else end_value
                raise AssertionError(operation)

            def close(self):
                pass

        def open_client(ready, *, deadline):
            trace.append(("open", ready.path, deadline))
            observe("open", deadline)
            return Client()

        def read_key(path):
            self.key_reads.append(Path(path))
            if key_error is not None:
                raise key_error
            if self.key_files is not None:
                return self.key_files[Path(path)]
            if Path(path).name == "key-a":
                if first_key_error is not None:
                    raise first_key_error
                return api_client.SeatKey("id-a", "secret-a-fixture")
            return api_client.SeatKey("id-b", "secret-b-fixture")

        def read_ready(path):
            return api_client.ReadyFile(path, str(self.home / "socket"), "store", "build", "schema", 1)

        def drain_share(**kwargs):
            trace.append(("replay", kwargs["ready_path"], kwargs["share_s"]))
            observe("replay", kwargs["share_s"])

        args = argparse.Namespace(key=str(self.key) if key is None else key, switch=switch,
                                  without_monitor_tool=without_monitor_tool)
        out, err = io.StringIO(), io.StringIO()
        with (
            redirect_stdout(out), redirect_stderr(err),
            patch.object(api_client, "read_key_file", side_effect=read_key),
            patch.object(api_client, "read_ready_file", side_effect=read_ready),
            patch.object(module.pending_ends, "drain_share", side_effect=drain_share),
        ):
            rc = module.run_connect(args, self.env if environ is None else environ,
                                    open_client=open_client, home=self.home, clock=clock)
        return rc, out.getvalue(), err.getvalue()

    def test_claude_success_counts_and_no_monitor_exception(self):
        module = self.module()
        identity = module.window.Window("claude-code", "cc-test", 1, "start", None, "host-record")
        env = dict(self.env, ADT_HOST="claude-code", CLAUDE_CODE_SESSION_ID="cc-session")
        for page, count, flag in (
            ({"rows": [], "more": "0"}, "0 deliverable now", False),
            ({"rows": [{}], "more": "2", "foreign_more": "true"}, "at least 3 deliverable now", False),
            (api_client.EndpointUnavailable("unknown"), "deliverable now unknown", False),
            ({"rows": [], "more": "0"}, "0 deliverable now", True),
        ):
            with self.subTest(count=count, flag=flag), patch.object(module.window, "window_identity", return_value=identity):
                rc, out, err = self.run_connect(environ=env, deliverable=page, without_monitor_tool=flag)
                self.assertEqual((rc, err), (0, ""))
                self.assertNotIn(str(self.key), out)
                status = "unavailable" if flag else "not confirmed"
                first = f"connected as lane-b.implementer in project-b: {count}; doorbell {status}"
                self.assertEqual(out, first + "\n" + (NO_MONITOR if flag else CLAUDE_HINT) + "\n")

    def test_codex_success_uses_installed_root_thread_and_interpreter(self):
        module = self.module()
        for name in ("adt-master", "adt-orchestrator", "adt-pair"):
            root = self.home / "plugin copies" / name
            for route in ({}, {"PLUGIN_ROOT": "/ignored", "CLAUDE_PLUGIN_ROOT": "/ignored"}):
                with (
                    self.subTest(plugin=name, route=route),
                    patch.object(module, "__file__", str(root / "tools/adapters/connect.py")),
                    patch.object(sys, "executable", "/a user's/python"),
                ):
                    env = dict(self.env, **route, source="unknown-source-text")
                    rc, out, err = self.run_connect(environ=env)
                    self.assertEqual((rc, err), (0, ""))
                    self.assertNotIn(str(self.key), out)
                    self.assertNotIn("unknown-source-text", out)
                    self.assertEqual(out, codex_success(root=root))
                    self.assertLess(out.index("action list"), out.index("action start"))
                    self.assertNotIn(root.as_posix(), out.partition("action start")[0])

    def test_codex_success_without_monitor_has_no_start_or_key(self):
        rc, out, err = self.run_connect(without_monitor_tool=True)
        self.assertEqual((rc, err), (0, ""))
        self.assertNotIn(str(self.key), out)
        self.assertEqual(out, "connected as lane-b.implementer in project-b: 0 deliverable now; "
                              "doorbell unavailable\n" + NO_MONITOR + "\n")

    def assert_no_monitor_connected(self, result):
        rc, out, err = result
        self.assertEqual((rc, err), (0, ""))
        self.assertIn(NO_MONITOR, out.splitlines())
        self.assertEqual(self.record().seat_id, IDENTITY["seat_id"])
        self.assertEqual(window_record.read(WINDOW, home=self.home).session_id, SIGNED["session_id"])

    def test_connect_without_monitor_tool_reports_unavailable(self):
        instances = set()
        for _ in range(2):
            self.trace.clear()
            self.assert_no_monitor_connected(self.run_connect(without_monitor_tool=True))
            events = [row[0] for row in self.trace]
            self.assertEqual(events.count("session.doorbell-state"), 1)
            self.assertLess(events.index("sign-in"), events.index("session.doorbell-state"))
            args = self.trace[events.index("session.doorbell-state")][1].copy()
            instance = args.pop("instance_id")
            self.assertIsInstance(instance, str)
            self.assertTrue(instance)
            self.assertNotIn(instance, instances)
            instances.add(instance)
            self.assertEqual(args, {"state": "unavailable", "reason": "monitor-tool"})

    def test_unavailable_report_precedes_doorbell_that_reads_new_window(self):
        states = []
        write = window_record.write

        def unavailable(args, _deadline):
            states.append(args["state"])
            return {}

        def publish(record, *args, **kwargs):
            value = write(record, *args, **kwargs)
            ready = window_record.read(WINDOW, home=self.home)
            self.assertEqual(ready.session_id, SIGNED["session_id"])
            states.append("armed")
            return value

        with patch.object(window_record, "write", side_effect=publish):
            self.assert_no_monitor_connected(self.run_connect(without_monitor_tool=True, report=unavailable))
        self.assertEqual(states, ["unavailable", "armed"])

    def test_connect_does_not_infer_unavailable_without_flag(self):
        rc, out, err = self.run_connect()
        self.assertEqual((rc, err), (0, ""))
        self.assertNotIn("doorbell: unavailable", out)
        self.assertNotIn("session.doorbell-state", [row[0] for row in self.trace])

    def test_failed_unavailable_report_does_not_stop_connect(self):
        from relay_engine.api_protocol import api_error

        registry, _ = api_client._registry_and_digest()
        wire = api_error(registry, "key_rejected")
        refused = api_client.ApiErrorValue(wire["code"], wire["class"], wire["cause"], wire["remedy"])
        for report in (refused, api_client.EndpointUnavailable("unknown")):
            with self.subTest(report=report):
                self.trace.clear()
                self.assert_no_monitor_connected(self.run_connect(without_monitor_tool=True, report=report))
                self.assertEqual([row[0] for row in self.trace].count("session.doorbell-state"), 1)

    def test_unavailable_report_leaves_window_write_budget(self):
        module = self.module()
        for signed_at, flag, expected in (
            (126.0, True, [126.5]), (126.5, True, []), (126.75, True, []),
            (126.0, False, []), (126.5, False, []), (126.75, False, []),
        ):
            with self.subTest(signed_at=signed_at, flag=flag):
                now = 100.0
                calls = []

                def sign_in(_deadline):
                    nonlocal now
                    now = signed_at
                    return SIGNED

                def spend(_args, deadline):
                    nonlocal now
                    calls.append(deadline)
                    now = deadline
                    return {}

                clock = SimpleNamespace(monotonic=lambda: now, time=time.time)
                with patch.object(module, "time", clock), patch.object(module.store_lock, "time", clock):
                    result = self.run_connect(without_monitor_tool=flag, signed=sign_in, report=spend, clock=clock)
                if flag:
                    self.assert_no_monitor_connected(result)
                else:
                    self.assertEqual((result[0], result[2]), (0, ""))
                    self.assertEqual(window_record.read(WINDOW, home=self.home).session_id, SIGNED["session_id"])
                self.assertEqual(calls, expected)

    def test_unknown_report_does_not_break_window_write_compensation(self):
        with patch.object(window_record, "write", side_effect=OSError("window fixture")):
            result = self.run_connect(without_monitor_tool=True,
                                      report=api_client.EndpointUnavailable("unknown"),
                                      resumed=SIGNED)
        self.assertEqual(result, (1, "", W3_PLAIN[("ended", "done")] + "\n"))
        self.assertIsNone(self.record())
        self.assertIsNone(window_record.read(WINDOW, home=self.home))
        self.assertEqual([row[0] for row in self.trace][-3:], ["open", "session.resume", "session.end"])

    def test_connect_line_counts_deliverable_now(self):
        offered = [
            ({"relay_id": "new", "sender": "operator", "subject": "New", "reoffer": "false"}, False),
            ({"relay_id": "again", "sender": "operator", "subject": "Again", "reoffer": "true"}, False),
            ({"relay_id": "held", "sender": "operator", "subject": "Held", "reoffer": "false"}, True),
        ]
        for flag, expected in (
            (False, codex_success("2 deliverable now")),
            (True, "connected as lane-b.implementer in project-b: 2 deliverable now; "
                   "doorbell unavailable\n" + NO_MONITOR + "\n"),
        ):
            with self.subTest(flag=flag):
                self.trace.clear()
                now = 100.0

                def count(args, deadline):
                    self.assertEqual(args, {"claim": "false", "limit": "1"})
                    self.assertEqual(window_record.read(WINDOW, home=self.home).session_id,
                                     SIGNED["session_id"])
                    self.assertEqual(deadline, now + 1.0)
                    visible = [row for row, held in offered if not held]
                    return {"rows": visible[:1], "more": str(len(visible[1:]))}

                clock = SimpleNamespace(monotonic=lambda: now, time=time.time)
                rc, out, err = self.run_connect(without_monitor_tool=flag, deliverable=count, clock=clock)
                self.assertEqual((rc, err), (0, ""))
                self.assertEqual(out, expected)
                self.assertEqual(self.record().seat_id, IDENTITY["seat_id"])
                calls = [row[0] for row in self.trace]
                self.assertEqual([op for op in calls if op.startswith("delivery.")], ["delivery.list"])
                self.assertLess(calls.index("delivery.list"), calls.index("replay"))

    def _count_line(self, page):
        self.trace.clear()
        clock = SimpleNamespace(monotonic=lambda: 100.0, time=time.time)
        rc, out, err = self.run_connect(deliverable=lambda args, deadline: page, clock=clock)
        self.assertEqual((rc, err), (0, ""))
        return out

    def test_connect_count_says_at_least_when_foreign_more(self):
        row = {"relay_id": "local", "sender": "operator", "subject": "Local", "reoffer": "false"}
        out = self._count_line({"rows": [row], "more": "2", "foreign_more": "true"})
        self.assertEqual(out, codex_success("at least 3 deliverable now"))

    def test_connect_count_keeps_todays_cell_without_foreign_more(self):
        row = {"relay_id": "local", "sender": "operator", "subject": "Local", "reoffer": "false"}
        for extra in ({"foreign_more": "false"}, {}):
            with self.subTest(extra=extra):
                out = self._count_line({"rows": [row], "more": "2", **extra})
                self.assertEqual(out, codex_success("3 deliverable now"))

    def test_count_refusal_fault_skip_and_closed_report_leave_success(self):
        from relay_engine.api_protocol import api_error

        registry, _ = api_client._registry_and_digest()
        wire = api_error(registry, "key_rejected")
        refused = api_client.ApiErrorValue(wire["code"], wire["class"], wire["cause"], wire["remedy"])
        unavailable = api_client.EndpointUnavailable("unknown")
        for reason in ("refused", "fault", "budget", "closed"):
            for flag in ((True,) if reason == "closed" else (False, True)):
                with self.subTest(reason=reason, flag=flag):
                    self.trace.clear()
                    now = 100.0

                    def signed(_deadline):
                        nonlocal now
                        if reason == "budget":
                            now = 126.5
                        return SIGNED

                    clock = SimpleNamespace(monotonic=lambda: now, time=time.time)
                    rc, out, err = self.run_connect(
                        signed=signed, clock=clock, without_monitor_tool=flag,
                        report=unavailable if reason == "closed" else None,
                        deliverable={"refused": refused, "fault": unavailable}.get(reason),
                    )
                    line = "connected as lane-b.implementer in project-b: deliverable now unknown; "
                    expected = (line + "doorbell unavailable\n" + NO_MONITOR + "\n" if flag
                                else codex_success("deliverable now unknown"))
                    self.assertEqual((rc, out, err), (0, expected, ""))
                    self.assertEqual(self.record().seat_id, IDENTITY["seat_id"])
                    self.assertEqual(window_record.read(WINDOW, home=self.home).session_id,
                                     SIGNED["session_id"])
                    calls = [row[0] for row in self.trace]
                    self.assertEqual(calls.count("open"), 1)
                    self.assertNotIn("closed-attempt", calls)
                    self.assertEqual(calls.count("delivery.list"), int(reason in {"refused", "fault"}))

    def test_count_clips_at_service_end_minus_one(self):
        now = 100.0

        def signed(_deadline):
            nonlocal now
            now = 126.0
            return SIGNED

        def count(_args, deadline):
            nonlocal now
            self.assertEqual(deadline, 126.5)
            now = deadline
            return {"rows": [], "more": "0"}

        clock = SimpleNamespace(monotonic=lambda: now, time=time.time)
        self.assert_connect_committed(self.run_connect(signed=signed, deliverable=count, clock=clock))
        replay = next(row for row in self.trace if row[0] == "replay")
        self.assertEqual(replay[2], 2.0)

    def test_connect_share_uses_its_own_connection(self):
        self._check_connect_share(keep_first=False)

    def test_each_pending_end_gets_a_fresh_connection(self):
        self._check_connect_share(keep_first=True)

    def test_connect_share_open_failure_stamps_only_and_keeps_deadline(self):
        self._check_connect_share(keep_first=False, fail_open=True)

    def _check_connect_share(self, *, keep_first, fail_open=False):
        from dataclasses import replace

        from adapters import pending_ends
        from relay_engine.api_protocol import api_error

        module = self.module()
        registry, _ = api_client._registry_and_digest()
        ready = api_client.ReadyFile(self.ready, "socket", "store", "build", "schema", 1)
        clients = []
        opens = []
        open_paths = []
        calls_at = []
        unexpected = []

        class Clock:
            now = 100.0

            def time(self):
                return 1000.0

            def monotonic(self):
                return self.now

        clock = Clock()

        class Client:
            def __init__(self):
                self.bound = None
                self.closed = False
                self.calls = []

            def identify(self, key, *, deadline):
                return IDENTITY

            def sign_in(self, key, host, host_session_id, operation_key, *, deadline):
                self.bound = SIGNED["session_id"]
                return SIGNED

            def call(self, op, args, *, deadline):
                if op == "delivery.list":
                    if self.bound != SIGNED["session_id"] or args != {"claim": "false", "limit": "1"}:
                        unexpected.append((op, args, self.bound))
                        raise api_client.LocalRefusal("fixture_unexpected_call")
                    self.calls.append((op, self.bound, deadline))
                    return {"rows": [], "more": "0"}
                session = args["session_id"]
                self.calls.append((op, session, deadline))
                calls_at.append((op, clock.now, deadline))
                clock.now += 0.125
                kind = None
                if op == "session.resume":
                    if self.bound is not None:
                        kind = "already_bound"
                    else:
                        self.bound = session
                elif op == "session.end" and self.bound == session:
                    if session == "pending-1":
                        kind = "runtime_not_ready"  # Does not clear the connection's binding.
                    else:
                        self.bound = None
                else:
                    unexpected.append((op, session, self.bound))
                    raise api_client.LocalRefusal("fixture_unexpected_call")
                if kind:
                    wire = api_error(registry, kind)
                    return api_client.ApiErrorValue(wire["code"], wire["class"], wire["cause"], wire["remedy"])
                return {"session_id": session, "ended_at": 1}

            def close(self):
                self.closed = True

        def open_client(endpoint, *, deadline):
            open_paths.append(endpoint.path)
            if clients:
                opens.append((clock.now, deadline))
                clock.now += 0.125
                if fail_open and len(opens) == 1:
                    raise api_client.EndpointUnavailable("not_performed")
            conn = Client()
            clients.append(conn)
            return conn

        records = {}
        for i in ((1, 2) if keep_first or fail_open else (2,)):
            record = pending_ends.PendingEnd(
                host=HOST, host_session_id=f"old-{i}", project_id="project-b",
                session_id=f"pending-{i}", generation=1, key_path=str(self.key),
                created_ms=i, last_attempt_ms=None, credential_failed=False,
                next_eligible_ms=0, operation_key=f"end-{i}", ready_path=self.ready,
            )
            records[i] = record
            pending_ends.write(record, home=self.home)
        with (redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()),
              patch.object(api_client, "read_key_file", return_value=api_client.SeatKey("id-b", "fixture")),
              patch.object(api_client, "read_ready_file", return_value=ready)):
            self.assertEqual(module.run_connect(
                argparse.Namespace(key=str(self.key), switch=False), self.env,
                open_client=open_client, home=self.home, clock=clock), 0)

        remaining, malformed = pending_ends._scan(home=self.home)
        self.assertFalse(malformed)
        expected_remaining = [replace(records[1], last_attempt_ms=1000000)] if keep_first or fail_open else []
        self.assertEqual(remaining, expected_remaining)
        self.assertEqual(open_paths, [self.ready] * (len(opens) + 1))
        self.assertEqual(unexpected, [])
        self.assertEqual(opens, [(100.0, 102.0)] + (
            [(100.375, 102.0)] if keep_first else [(100.125, 102.0)] if fail_open else []
        ))
        expected_calls = [[("delivery.list", SIGNED["session_id"], 101.0)]]
        if keep_first:
            expected_calls.append([
                ("session.resume", "pending-1", 102.0), ("session.end", "pending-1", 102.0),
            ])
        expected_calls.append([
            ("session.resume", "pending-2", 102.0), ("session.end", "pending-2", 102.0),
        ])
        self.assertEqual([c.calls for c in clients], expected_calls)
        for op, launched, deadline in calls_at:
            self.assertLess(100.0, launched, op)
            self.assertLess(launched, deadline, op)
            self.assertEqual(deadline, 102.0, op)
        self.assertTrue(all(c.closed for c in clients))
        self.assertEqual(clients[0].bound, SIGNED["session_id"])
        if keep_first:
            self.assertEqual(clients[1].bound, "pending-1")

    def test_connect_codex_without_session_id_refuses(self):
        environ = dict(self.env)
        del environ["CODEX_SESSION_ID"]
        self.assertEqual(self.run_connect(environ=environ), (1, "", D1 + "\n"))
        self.assertEqual(self.trace, [])
        self.assertFalse((self.home / ".adt").exists())

    def test_connect_claude_without_session_id_refuses(self):
        self.assertEqual(self.run_connect(environ={"ADT_READY_FILE": self.ready}), (1, "",
            "adt connect: this Claude Code gives no session id (CLAUDE_CODE_SESSION_ID); connect is not possible from it\n"))
        self.assertEqual(self.trace, [])
        self.assertFalse((self.home / ".adt").exists())

    def test_connect_unidentified_window_refuses(self):
        with patch.object(self.module().window, "window_identity", return_value=None):
            self.assertEqual(self.run_connect(), (1, "", "adt connect: this window could not be identified\n"))
        self.assertEqual(self.trace, [])
        self.assertFalse((self.home / ".adt").exists())

    def test_connect_seat_record_write_failure_refuses_sign_in(self):
        with patch.object(seat_record.SeatTransaction, "write", side_effect=OSError("fixture write")):
            self.assertEqual(self.run_connect(), (1, "",
                "adt connect: the seat record for this window could not be written\n"))
        self.assertEqual([row[0] for row in self.trace], ["open", "identify"])
        self.assertIsNone(self.record())
        self.assertIsNone(window_record.read(WINDOW, home=self.home))

    def test_switch_seat_record_write_failure_refuses_sign_in(self):
        old = self.first_window()
        with seat_record.transaction(HOST, HOST_SESSION, home=self.home) as tx:
            tx.write(old.seat_id, old.seat_address, old.project_id)
        path = seat_record.record_path(HOST, HOST_SESSION, home=self.home)
        before = path.read_bytes()
        with patch.object(seat_record.SeatTransaction, "write", side_effect=OSError("fixture write")):
            result = self.run_connect(switch=True)
        self.assertEqual(result, (1, "",
            "adt connect: the seat record for this window could not be written\n"))
        self.assertEqual([row[0] for row in self.trace], [
            "open", "identify", "open", "session.resume", "session.end",
        ])
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(window_record.read(WINDOW, home=self.home), old)

    def assert_connect_committed(self, result):
        self.assertEqual(result, (0, codex_success(), ""))
        self.assertEqual(self.record().seat_id, "seat-b")
        connected = window_record.read(WINDOW, home=self.home)
        self.assertEqual((connected.connected, connected.seat_id, connected.session_id), (True, "seat-b", "session-b"))

    def test_connect_replay_fault_leaves_committed_success(self):
        def observe(operation, _deadline):
            if operation == "replay":
                raise OSError("fixture: scan failed")

        self.assert_connect_committed(self.run_connect(observe=observe))
        self.assertEqual([row[0] for row in self.trace], ["open", "identify", "sign-in", "delivery.list", "replay"])

    def test_connect_lock_release_fault_leaves_committed_success(self):
        module = self.module()
        held = module.store_lock.held
        transaction = seat_record.transaction

        @contextmanager
        def lock_close_fault(*args, **kwargs):
            with held(*args, **kwargs):
                yield
            raise OSError("fixture: WINDOWS close failed")

        @contextmanager
        def transaction_close_fault(*args, **kwargs):
            with transaction(*args, **kwargs) as tx:
                yield tx
            raise OSError("fixture: seat transaction close failed")

        for owner, method, fault in (
            (module.store_lock, "held", lock_close_fault),
            (seat_record, "transaction", transaction_close_fault),
        ):
            with self.subTest(boundary=method), patch.object(owner, method, fault):
                self.trace.clear()
                self.assert_connect_committed(self.run_connect())
                self.assertEqual([row[0] for row in self.trace], ["open", "identify", "sign-in", "delivery.list", "replay"])

    def test_connect_missing_key_writes_nothing(self):
        path = "./not-a-key"
        self.assertEqual(self.run_connect(key=path), (
            1, "", "adt connect: no key file at ./not-a-key; ask your top planner for a new boot file\n"))
        self.assertEqual(self.trace, [])
        self.assertFalse((self.home / ".adt").exists())

    def test_connect_refused_by_store_restores_record(self):
        refused = api_client.ApiErrorValue(
            "E_API_CONFLICT", "conflict",
            {"kind": "session_open_on_other_seat",
             "other_seat": "first.implementer", "other_project": "first-project"},
            "end_other_session_first",
        )
        with seat_record.transaction(HOST, HOST_SESSION, home=self.home) as tx:
            tx.write("seat-a", "first.implementer", "first-project")
        before = self.record()
        rc, out, err = self.run_connect(signed=refused)
        self.assertEqual((rc, out), (1, ""))
        self.assertEqual(err, "adt connect: this window is signed in as first.implementer; "
                              "to sign in as lane-b.implementer here, run the same command with --switch, "
                              "which ends first.implementer's session in this window\n")
        self.assertEqual([row[0] for row in self.trace], ["open", "identify", "sign-in"])
        self.assertEqual(self.trace[2][1].seat_id, "seat-b")
        self.assertEqual(self.record(), before)
        self.assertIsNone(window_record.read(WINDOW, home=self.home))

    def test_project_unreadable_restores_and_preserves_typed_refusal(self):
        refused = api_client.ApiErrorValue(
            "E_API_UNAVAILABLE", "unavailable",
            {"kind": "project_unreadable", "project_id": "unreadable-project"},
            "restore_expected_runtime",
        )
        rc, out, err = self.run_connect(signed=refused)
        self.assertEqual((rc, out), (75, ""))
        self.assertEqual(json.loads(err), {
            "code": "E_API_UNAVAILABLE", "class": "unavailable",
            "cause": {"kind": "project_unreadable", "project_id": "unreadable-project"},
            "remedy": "restore_expected_runtime", "outcome": "not_performed",
        })
        self.assertEqual([row[0] for row in self.trace], ["open", "identify", "sign-in"])
        self.assertIsNone(self.record())
        self.assertIsNone(window_record.read(WINDOW, home=self.home))

    def first_window(self):
        first_key = self.home / "key-a"
        first_key.touch(mode=0o600)
        old = window_record.WindowRecord(
            WINDOW, HOST, HOST_SESSION, "seat-a", "first.implementer", "first-project",
            str(first_key), "session-a", 1, str(self.home / "ready-a"), True, 1,
        )
        module = self.module()
        with module.store_lock.held(module.store_lock.WINDOWS, home=self.home, deadline=None):
            window_record.write(old, home=self.home)
        return old

    def seed_window(self, window, old, *, seated):
        module = self.module()
        with module.store_lock.held(module.store_lock.WINDOWS, home=self.home, deadline=None):
            window_record.write(old, home=self.home)
        seat_record.write(HOST, HOST_SESSION, seated["seat_id"], seated["seat_address"],
                          seated["project_id"], home=self.home)
        self.trace.clear()
        self.key_reads.clear()
        return self.record_bytes(window)

    def record_bytes(self, window):
        return (seat_record.record_path(HOST, HOST_SESSION, home=self.home).read_bytes(),
                window_record._path(window, home=self.home).read_bytes())

    def prior_window(self, *, project=None, seat=None, same_path=False, connected=True):
        old = self.first_window()
        identity = dict(IDENTITY, project_id=project or IDENTITY["project_id"], seat_id=seat or IDENTITY["seat_id"])
        old = replace(old, **identity, connected=connected, key_path=str(self.key) if same_path else old.key_path)
        return self.seed_window(WINDOW, old, seated=identity)

    def assert_plain_reconnect(self, result):
        rc, _, err = result
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(self.key_reads, [self.key])
        self.assertEqual([event[0] for event in self.trace],
                         ["open", "identify", "sign-in", "delivery.list", "replay"])
        window = window_record.read(WINDOW, home=self.home)
        self.assertEqual((window.session_id, window.key_path), (SIGNED["session_id"], str(self.key)))
        self.assertEqual(self.record().seat_id, IDENTITY["seat_id"])

    def assert_window_mismatch(self, before):
        result = self.run_connect()
        self.assertEqual(result, (1, "", WINDOW_MISMATCH))
        self.assertEqual(self.key_reads, [self.key])
        self.assertEqual([event[0] for event in self.trace], ["open", "identify"])
        self.assertEqual(self.record_bytes(WINDOW), before)

    def test_unreadable_window_stops_before_client_and_preserves_records(self):
        before = self.prior_window(seat="seat-a")
        path = window_record._path(WINDOW, home=self.home)
        self.assertTrue(window_record.read(WINDOW, home=self.home).connected)
        real_open = window_record.os.open

        def deny_window_read(file, flags, *args, **kwargs):
            if file == path:
                raise PermissionError("fixture: unreadable window")
            return real_open(file, flags, *args, **kwargs)

        with patch.object(window_record.os, "open", side_effect=deny_window_read):
            result = self.run_connect()
        self.assertEqual(result, (1, "", "adt connect: this command could not read the window record. "
                                         "It did not connect. Tell the operator.\n"))
        self.assertEqual(self.trace, [])
        self.assertEqual(self.record_bytes(WINDOW), before)

    def test_absent_window_allows_plain_connect(self):
        self.assertFalse(window_record._path(WINDOW, home=self.home).exists())
        result = self.run_connect()
        self.assert_connect_committed(result)
        self.assert_plain_reconnect(result)

    def test_valid_window_allows_plain_reconnect(self):
        self.prior_window(same_path=True)
        self.assertTrue(window_record.read(WINDOW, home=self.home).connected)
        result = self.run_connect()
        self.assert_connect_committed(result)
        self.assert_plain_reconnect(result)

    def test_same_seat_old_window_path_connects(self):
        for switch in (False, True):
            with self.subTest(switch=switch):
                self.prior_window()
                self.assert_plain_reconnect(self.run_connect(switch=switch))

    def test_same_window_retired_key(self):
        before = self.prior_window()
        retired = self.home / "key-a"
        self.assertNotEqual(self.run_connect(key=str(retired), identified=RETIRED)[0], 0)
        self.assertEqual(self.key_reads, [retired])
        self.assertEqual([event[0] for event in self.trace], ["open", "identify"])
        self.assertEqual(self.trace[1][2], "id-a")
        self.assertEqual(self.record_bytes(WINDOW), before)

    def test_other_project_same_seat(self):
        with self.subTest(switch=False):
            self.assert_window_mismatch(self.prior_window(project="project-a"))
        with self.subTest(switch=True):
            self.prior_window(project="project-a")
            rc, _, err = self.run_connect(switch=True)
            self.assertEqual((rc, err), (0, ""))
            self.assertEqual(self.key_reads, [self.key, self.home / "key-a"])
            self.assertEqual([event[0] for event in self.trace], [
                "open", "identify", "open", "session.resume", "session.end", "sign-in", "delivery.list", "replay",
            ])
            self.assertEqual(self.trace[3][1]["key_id"], "id-a")
            self.assertEqual(self.record().project_id, IDENTITY["project_id"])

    def test_other_seat_same_project(self):
        self.assert_window_mismatch(self.prior_window(seat="seat-a"))

    def test_same_path_same_seat(self):
        self.prior_window(same_path=True)
        self.assert_plain_reconnect(self.run_connect())

    def test_disconnected_window_other_path(self):
        self.prior_window(connected=False)
        self.assert_plain_reconnect(self.run_connect())

    def test_connect_refused_locally_writes_nothing(self):
        old = self.first_window()
        rc, out, err = self.run_connect()
        self.assertEqual((rc, out), (1, ""))
        self.assertEqual(err, WINDOW_MISMATCH)
        self.assertEqual([row[0] for row in self.trace], ["open", "identify"])
        self.assertEqual(self.key_reads, [self.key])
        self.assertIsNone(self.record())
        self.assertEqual(window_record.read(WINDOW, home=self.home), old)

    def test_switch_ends_first_then_signs_in_second(self):
        self.first_window()
        rc, _, err = self.run_connect(switch=True)
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual([row[0] for row in self.trace], [
            "open", "identify", "open", "session.resume", "session.end", "sign-in", "delivery.list", "replay",
        ])
        self.assertEqual(self.trace[0][1], self.ready)
        self.assertEqual(self.trace[2][1], str(self.home / "ready-a"))
        for call in (self.trace[3], self.trace[4]):
            self.assertEqual((call[1]["key_id"], call[1]["key_secret"], call[1]["session_id"]),
                             ("id-a", "secret-a-fixture", "session-a"))
        self.assertIsNone(self.trace[4][2])
        self.assertEqual(self.trace[5][1].seat_id, "seat-b")
        self.assertEqual(window_record.read(WINDOW, home=self.home).session_id, "session-b")

    def test_switch_identifies_second_key_first(self):
        old = self.first_window()
        with seat_record.transaction(HOST, HOST_SESSION, home=self.home) as tx:
            tx.write(old.seat_id, old.seat_address, old.project_id)
        before = self.record()
        refused = api_client.ApiErrorValue(
            "E_API_AUTH", "auth", {"kind": "credential_rejected"}, "sign_in_first",
        )
        self.assertNotEqual(self.run_connect(switch=True, identified=refused)[0], 0)
        self.assertEqual([row[0] for row in self.trace], ["open", "identify"])
        self.assertEqual(self.trace[1][2], "id-b")
        self.assertEqual(self.record(), before)
        self.assertEqual(window_record.read(WINDOW, home=self.home), old)

        self.trace.clear()
        self.assertEqual(self.run_connect(switch=True)[0], 0)
        self.assertEqual([row[0] for row in self.trace if row[0] not in ("open", "replay")],
                         ["identify", "session.resume", "session.end", "sign-in", "delivery.list"])

    def test_switch_rewrites_record_after_end(self):
        from relay_engine.api_protocol import api_error

        registry, _ = api_client._registry_and_digest()

        def answer(kind):
            wire = api_error(registry, kind)
            return api_client.ApiErrorValue(wire["code"], wire["class"], wire["cause"], wire["remedy"])

        old = self.first_window()
        with seat_record.transaction(HOST, HOST_SESSION, home=self.home) as tx:
            tx.write(old.seat_id, old.seat_address, old.project_id)
        before = self.record()
        refused = answer("key_rejected")
        for failure in (
            {"resumed": refused}, {"end_value": refused},
            {"resumed": api_client.EndpointUnavailable("unknown")},
            {"resumed": api_client.LocalRefusal("ready_file_mismatch")},
            {"end_value": api_client.EndpointUnavailable("unknown")},
            {"end_value": api_client.LocalRefusal("ready_file_mismatch")},
        ):
            with self.subTest(failure=failure):
                self.trace.clear()
                rc, out, err = self.run_connect(switch=True, **failure)
                self.assertNotEqual(rc, 0)
                if "end_value" in failure:
                    self.assertEqual((out, err), ("",
                        "adt connect: the first seat's session could not be ended; the seat record is unchanged\n"))
                if failure.get("resumed") is refused:
                    self.assertEqual((rc, out, err), (1, "",
                        '{"cause":{"kind":"key_rejected"},"class":"auth",'
                        '"code":"E_API_AUTH","remedy":"check_key_file"}\n'))
                    self.assertEqual([row[0] for row in self.trace],
                                     ["open", "identify", "open", "session.resume"])
                self.assertNotIn("sign-in", [row[0] for row in self.trace])
                self.assertEqual(self.record(), before)
                self.assertEqual(window_record.read(WINDOW, home=self.home), old)

        self.trace.clear()
        self.assertEqual(self.run_connect(switch=True)[0], 0)
        ended = next(row for row in self.trace if row[0] == "session.end")
        signed = next(row for row in self.trace if row[0] == "sign-in")
        self.assertEqual(ended[2], before)
        self.assertEqual(signed[1].seat_id, IDENTITY["seat_id"])

    def test_switch_from_terminal_first_seat_skips_end(self):
        from relay_engine.api_protocol import api_error

        registry, _ = api_client._registry_and_digest()
        for kind in ("seat_stood_down", "key_replaced"):
            with self.subTest(kind=kind):
                old = self.first_window()
                with seat_record.transaction(HOST, HOST_SESSION, home=self.home) as tx:
                    tx.write(old.seat_id, old.seat_address, old.project_id)
                self.trace.clear()
                wire = api_error(registry, kind)
                resumed = api_client.ApiErrorValue(wire["code"], wire["class"], wire["cause"], wire["remedy"])
                rc, _, err = self.run_connect(switch=True, resumed=resumed)
                self.assertEqual((rc, err), (0, ""))
                self.assertEqual([row[0] for row in self.trace], [
                    "open", "identify", "open", "session.resume", "sign-in", "delivery.list", "replay",
                ])
                current = window_record.read(WINDOW, home=self.home)
                self.assertEqual((current.connected, current.seat_id, current.session_id),
                                 (True, "seat-b", "session-b"))
                self.assertEqual(self.record().seat_id, "seat-b")

    def test_switch_after_the_seat_moved_away(self):
        self.first_window()
        not_current = api_client.ApiErrorValue(
            "E_API_AUTH", "auth", {"kind": "session_not_current"}, "sign_in_first",
        )
        rc, _, err = self.run_connect(switch=True, resumed=not_current)
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual([row[0] for row in self.trace], [
            "open", "identify", "open", "session.resume", "sign-in", "delivery.list", "replay",
        ])
        self.assertEqual(self.record().seat_id, "seat-b")
        current = window_record.read(WINDOW, home=self.home)
        self.assertEqual((current.connected, current.seat_id), (True, "seat-b"))

    def test_connect_replayed_ended_session_does_not_write_window(self):
        rc, out, err = self.run_connect(signed={**SIGNED, "session_state": "ended"})
        self.assertEqual((rc, out, err), (1, "", "adt connect: this window is not connected\n"))
        self.assertEqual([row[0] for row in self.trace], ["open", "identify", "sign-in"])
        self.assertIsNone(self.record())
        self.assertIsNone(window_record.read(WINDOW, home=self.home))

    def test_switch_refused_second_sign_in_prints_not_connected(self):
        self.first_window()
        refused = api_client.ApiErrorValue(
            "E_API_AUTH", "auth", {"kind": "credential_rejected"}, "sign_in_first",
        )
        rc, out, err = self.run_connect(switch=True, signed=refused)
        self.assertNotEqual(rc, 0)
        self.assertEqual(out, "")
        line, detail = err.splitlines()
        self.assertEqual(line, "adt connect: this window is not connected")
        self.assertEqual(json.loads(detail)["cause"], {"kind": "credential_rejected"})
        self.assertEqual(self.record().seat_id, IDENTITY["seat_id"])

    def test_connect_restores_on_unexpected_sign_in_exception(self):
        path = seat_record.record_path(HOST, HOST_SESSION, home=self.home)
        with seat_record.transaction(HOST, HOST_SESSION, home=self.home) as tx:
            tx.write("seat-a", "first.implementer", "project-a")
        before = path.read_bytes()
        for exception in (OSError("write fault"), KeyError("missing fixture field")):
            with self.subTest(exception=type(exception).__name__):
                def unexpected(_deadline):
                    self.assertEqual(self.record().seat_id, "seat-b")
                    raise exception

                rc, out, err = self.run_connect(signed=unexpected)
                self.assertEqual((rc, out, err), (1, "",
                    "adt connect: the seat record for this window could not be written\n"))
                self.assertEqual(path.read_bytes(), before)
                self.assertIsNone(window_record.read(WINDOW, home=self.home))

    def test_connect_unexpected_fault_and_restore_failure(self):
        def unexpected(_deadline):
            raise KeyError("missing fixture field")

        with patch.object(seat_record.SeatTransaction, "restore",
                          side_effect=OSError("fixture restore failed")) as restore:
            result = self.run_connect(signed=unexpected)
        self.assertEqual(result, (1, "",
            "adt connect: the seat record for this window could not be put back; run adt connect again\n"))
        restore.assert_called_once()
        self.assertEqual(self.record().seat_id, "seat-b")
        self.assertIsNone(window_record.read(WINDOW, home=self.home))

    def test_switch_second_sign_in_raises_without_restoring(self):
        old = self.first_window()
        with seat_record.transaction(HOST, HOST_SESSION, home=self.home) as tx:
            tx.write(old.seat_id, old.seat_address, old.project_id)

        def unavailable(_deadline):
            raise api_client.EndpointUnavailable("unknown")

        with patch.object(seat_record.SeatTransaction, "restore", autospec=True) as restore:
            rc, out, err = self.run_connect(switch=True, signed=unavailable)
        self.assertEqual((rc, out), (75, ""))
        self.assertEqual(err.splitlines()[0], "adt connect: this window is not connected")
        self.assertEqual(self.record().seat_id, "seat-b")
        self.assertEqual(window_record.read(WINDOW, home=self.home), old)
        restore.assert_not_called()

    def test_switch_unexpected_second_sign_in_fault_keeps_record(self):
        old = self.first_window()
        with seat_record.transaction(HOST, HOST_SESSION, home=self.home) as tx:
            tx.write(old.seat_id, old.seat_address, old.project_id)

        def unexpected(_deadline):
            raise KeyError("missing fixture field")

        with patch.object(seat_record.SeatTransaction, "restore", autospec=True) as restore:
            rc, out, err = self.run_connect(switch=True, signed=unexpected)
        self.assertEqual((rc, out, err), (1, "", "adt connect: this window is not connected\n"))
        self.assertEqual(self.record().seat_id, "seat-b")
        self.assertEqual(window_record.read(WINDOW, home=self.home), old)
        restore.assert_not_called()

    def test_connect_restores_on_unexpected_window_write_fault(self):
        module = self.module()
        with seat_record.transaction(HOST, HOST_SESSION, home=self.home) as tx:
            tx.write("seat-a", "first.implementer", "project-a")
        path = seat_record.record_path(HOST, HOST_SESSION, home=self.home)
        before = path.read_bytes()
        with patch.object(module.window_record, "write", side_effect=KeyError("fixture fault")):
            result = self.run_connect()
        self.assertEqual(result, (1, "",
            "adt connect: the seat record for this window could not be written\n"))
        self.assertEqual(path.read_bytes(), before)
        self.assertIsNone(window_record.read(WINDOW, home=self.home))

    def test_connect_swapped_key_file_refused_before_write(self):
        old = self.first_window()
        rc, out, err = self.run_connect(key=old.key_path)
        self.assertEqual((rc, out), (1, ""))
        self.assertEqual(err, WINDOW_MISMATCH)
        self.assertEqual(self.key_reads, [Path(old.key_path)])
        self.assertEqual([row[0] for row in self.trace], ["open", "identify"])
        self.assertIsNone(self.record())
        self.assertEqual(window_record.read(WINDOW, home=self.home), old)

    def test_switch_without_connected_record_is_plain_connect(self):
        rc, out, err = self.run_connect(switch=True)
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(out, codex_success())
        self.assertEqual([row[0] for row in self.trace], ["open", "identify", "sign-in", "delivery.list", "replay"])

    def test_switch_spares_a_current_first_seat(self):
        old = self.first_window()
        with seat_record.transaction(HOST, HOST_SESSION, home=self.home) as tx:
            tx.write(old.seat_id, old.seat_address, old.project_id)
        path = seat_record.record_path(HOST, HOST_SESSION, home=self.home)
        before = path.read_bytes()
        refused = api_client.ApiErrorValue(
            "E_API_UNAVAILABLE", "unavailable", {"kind": "runtime_not_ready"}, "retry_later",
        )
        for kwargs, code, end in (
            ({"end_value": refused}, 1, ["session.end"]),
            ({"resumed": refused}, 75, []),
            ({"resumed": api_client.EndpointUnavailable("unknown")}, 75, []),
        ):
            with self.subTest(kwargs=kwargs):
                self.trace.clear()
                rc, out, _ = self.run_connect(switch=True, **kwargs)
                self.assertEqual((rc, out), (code, ""))
                self.assertEqual([row[0] for row in self.trace],
                                 ["open", "identify", "open", "session.resume", *end])
                self.assertEqual(window_record.read(WINDOW, home=self.home), old)
                self.assertEqual(path.read_bytes(), before)

    def test_connect_unreadable_key_writes_nothing(self):
        rc, out, err = self.run_connect(key_error=api_client.LocalRefusal("key_file_unprotected"))
        self.assertEqual((rc, out, err), (1, "", '{"local":"key_file_unprotected"}\n'))
        self.assertFalse((self.home / ".adt").exists())
        self.assertEqual(self.trace, [])
        self.assertIsNone(self.record())

    def test_switch_unreadable_first_seat_key_writes_nothing(self):
        old = self.first_window()
        with seat_record.transaction(HOST, HOST_SESSION, home=self.home) as tx:
            tx.write(old.seat_id, old.seat_address, old.project_id)
        seat_path = seat_record.record_path(HOST, HOST_SESSION, home=self.home)
        window_path = window_record._path(WINDOW, home=self.home)
        before = (seat_path.read_bytes(), window_path.read_bytes())
        with patch.object(seat_record.SeatTransaction, "write", autospec=True) as write:
            result = self.run_connect(switch=True, first_key_error=api_client.LocalRefusal("key_file_unprotected"))
        self.assertEqual(result, (1, "", '{"local":"key_file_unprotected"}\n'))
        write.assert_not_called()
        self.assertEqual([row[0] for row in self.trace], ["open", "identify"])
        self.assertEqual((seat_path.read_bytes(), window_path.read_bytes()), before)

    def test_connect_seat_changed_outcomes(self):
        lines = {
            ("ended", "done"): "adt connect: this key's seat changed while connecting; that session was ended and this window's seat record is as it was; run adt connect again",
            ("not_established", "done"): "adt connect: this key's seat changed while connecting; ending that session failed or got no answer, so it may still be signed in; this window's seat record is as it was; run adt connect again",
            ("ended", "failed"): "adt connect: this key's seat changed while connecting; that session was ended, but the seat record for this window could not be put back; run adt connect again",
            ("not_established", "failed"): "adt connect: this key's seat changed while connecting; ending that session failed or got no answer, so it may still be signed in, and the seat record for this window could not be put back; run adt connect again",
        }
        refused = api_client.ApiErrorValue(
            "E_API_UNAVAILABLE", "unavailable", {"kind": "runtime_not_ready"}, "retry_later",
        )
        restore = seat_record.SeatTransaction.restore

        def failed_restore_before(_tx):
            raise OSError("fixture: before restoring")

        def failed_restore_after(tx):
            restore(tx)
            raise OSError("fixture: after restoring")

        scenarios = (
            (None, None, "ended", "done", True),
            (refused, None, "not_established", "done", True),
            (api_client.EndpointUnavailable("unknown"), None, "not_established", "done", True),
            (None, failed_restore_before, "ended", "failed", False),
            (refused, failed_restore_after, "not_established", "failed", True),
        )
        for reply, failed_restore, end, restored, prior_on_disk in scenarios:
            with self.subTest(reply=reply, restore=failed_restore):
                with seat_record.transaction(HOST, HOST_SESSION, home=self.home) as tx:
                    tx.write("prior", "prior.implementer", "prior-project")
                prior = self.record()
                self.trace.clear()
                patch_restore = (patch.object(seat_record.SeatTransaction, "restore", failed_restore)
                                 if failed_restore else nullcontext())
                with patch_restore:
                    rc, out, err = self.run_connect(signed={**SIGNED, "project_id": "changed-project"},
                                                    end_value=reply)
                self.assertEqual((rc, out), (1, ""))
                self.assertEqual(err, lines[(end, restored)] + "\n")
                if end != "ended":
                    self.assertNotIn("was ended", err)
                self.assertEqual([row[0] for row in self.trace], ["open", "identify", "sign-in", "session.end"])
                end_args = self.trace[-1][1]
                self.assertEqual(set(end_args), {"key_id", "key_secret", "session_id", "operation_key"})
                self.assertEqual(end_args["session_id"], "session-b")
                self.assertIsNone(window_record.read(WINDOW, home=self.home))
                if prior_on_disk:
                    self.assertEqual(self.record(), prior)
                else:
                    self.assertEqual(self.record().seat_id, "seat-b")

    def test_switch_seat_changed_keeps_second_record(self):
        for answer, line in (
            ({"ended_at": 1}, "adt connect: this key's seat changed while switching; that session was ended, so this window is not connected; run adt connect again"),
            (api_client.EndpointUnavailable("unknown"), "adt connect: this key's seat changed while switching; ending that session failed or got no answer, so it may still be signed in; this window is not connected; run adt connect again"),
        ):
            with self.subTest(answer=answer):
                self.trace.clear()
                old = self.first_window()

                def end_value(args):
                    if args["session_id"] == "session-a":
                        return {"ended_at": 1}
                    if isinstance(answer, Exception):
                        raise answer
                    return answer

                result = self.run_connect(switch=True, signed={**SIGNED, "seat_id": "changed-seat"},
                                          end_value=end_value)
                self.assertEqual(result, (1, "", line + "\n"))
                self.assertEqual([row[0] for row in self.trace], [
                    "open", "identify", "open", "session.resume", "session.end", "sign-in", "session.end",
                ])
                for row, expected in (
                    (self.trace[4], ("id-a", "secret-a-fixture", "session-a")),
                    (self.trace[6], ("id-b", "secret-b-fixture", "session-b")),
                ):
                    self.assertEqual(set(row[1]), {"key_id", "key_secret", "session_id", "operation_key"})
                    self.assertEqual((row[1]["key_id"], row[1]["key_secret"], row[1]["session_id"]), expected)
                self.assertEqual(self.record().seat_id, "seat-b")
                self.assertEqual(window_record.read(WINDOW, home=self.home), old)

    def test_connect_restore_failure_says_so(self):
        module = self.module()
        refused = api_client.ApiErrorValue(
            "E_API_CONFLICT", "conflict",
            {"kind": "session_open_on_other_seat",
             "other_seat": "first.implementer", "other_project": "first-project"},
            "end_other_session_first",
        )
        with patch.object(seat_record.SeatTransaction, "restore", side_effect=OSError("fixture: restore failed")):
            result = self.run_connect(signed=refused)
        self.assertEqual(result, (1, "",
            "adt connect: the seat record for this window could not be put back; run adt connect again\n"))
        self.assertEqual(self.record().seat_id, "seat-b")
        self.assertIsNone(window_record.read(WINDOW, home=self.home))

    def test_step5_expiry_prints_each_outcome(self):
        module = self.module()
        refused = api_client.ApiErrorValue(
            "E_API_UNAVAILABLE", "unavailable", {"kind": "runtime_not_ready"}, "retry_later",
        )
        for end, answer in (("ended", None), ("not_established", refused)):
            for restore in ("done", "failed"):
                with self.subTest(end=end, restore=restore):
                    with seat_record.transaction(HOST, HOST_SESSION, home=self.home) as tx:
                        tx.write("before", "prior.implementer", "prior-project")
                    before = self.record()
                    self.trace.clear()
                    failing_restore = (patch.object(seat_record.SeatTransaction, "restore",
                                                    side_effect=OSError("restoring fixture"))
                                       if restore == "failed" else nullcontext())
                    with failing_restore, patch.object(
                        module.store_lock, "held",
                        side_effect=module.store_lock.StoreLockBusy("windows"),
                    ):
                        result = self.run_connect(end_value=answer)
                    self.assertEqual(result, (1, "", W3_PLAIN[(end, restore)] + "\n"))
                    self.assertEqual([row[0] for row in self.trace], ["open", "identify", "sign-in", "session.end"])
                    self.assertEqual(self.trace[-1][1]["session_id"], "session-b")
                    self.assertIsNone(window_record.read(WINDOW, home=self.home))
                    if restore == "done":
                        self.assertEqual(self.record(), before)
                    else:
                        self.assertEqual(self.record().seat_id, "seat-b")
        old = self.first_window()
        for outcome, answer in (("ended", None), ("not_established", refused)):
            with self.subTest(switch_end=outcome), patch.object(
                module.store_lock, "held", side_effect=module.store_lock.StoreLockBusy("windows"),
            ):
                def finish(args):
                    if args["session_id"] == "session-a" or answer is None:
                        return {"ended_at": 1}
                    return answer

                result = self.run_connect(switch=True, end_value=finish)
                self.assertEqual(result, (1, "", W3_SWITCH[outcome] + "\n"))
                self.assertEqual(window_record.read(WINDOW, home=self.home), old)
                self.assertEqual(self.record().seat_id, "seat-b")

    def test_step5_expiry_lines_exact(self):
        module = self.module()
        self.assertEqual(module.STEP5_EXPIRY_LINES, W3_PLAIN)
        self.assertEqual(module.SWITCH_STEP5_EXPIRY_LINES, W3_SWITCH)

    def test_lock_expiry_outcomes(self):
        module = self.module()
        refused = api_client.ApiErrorValue(
            "E_API_UNAVAILABLE", "unavailable", {"kind": "runtime_not_ready"}, "retry_later",
        )
        parent = self.home
        for state in ("absent", "not-connected", "connected"):
            for outcome in ("ended", "not_established"):
                with (self.subTest(state=state, outcome=outcome),
                      patch.object(self, "home", parent / f"{state}-{outcome}")):
                    self.home.mkdir()
                    self.trace.clear()
                    path = window_record._path(WINDOW, home=self.home)
                    earlier = "prior-b"
                    active = earlier if state == "connected" else None
                    if state != "absent":
                        old = window_record.WindowRecord(
                            WINDOW, HOST, HOST_SESSION, "seat-b", "lane-b.implementer", "project-b",
                            str(self.key), earlier, 1, self.ready, state == "connected", 1,
                        )
                        window_record.write(old, home=self.home)
                    before_bytes = path.read_bytes() if path.exists() else None
                    if state != "absent":
                        with seat_record.transaction(HOST, HOST_SESSION, home=self.home) as tx:
                            tx.write("seat-b", "lane-b.implementer", "project-b")
                    before_record = self.record()

                    def sign(_deadline):
                        nonlocal active
                        active = SIGNED["session_id"]
                        return SIGNED

                    def end(args):
                        nonlocal active
                        self.assertEqual(args["session_id"], active)
                        if outcome == "not_established":
                            return refused
                        active = None
                        return {"ended_at": 1}

                    with patch.object(module.store_lock, "held",
                                      side_effect=module.store_lock.StoreLockBusy("windows")):
                        self.assertEqual(self.run_connect(signed=sign, end_value=end),
                                         (1, "", W3_PLAIN[(outcome, "done")] + "\n"))
                    self.assertEqual(path.read_bytes() if path.exists() else None, before_bytes)
                    self.assertEqual(self.record(), before_record)
                    self.assertEqual(active, None if outcome == "ended" else SIGNED["session_id"])
                    pair = resolver.window_session(self.env, 27, home=self.home)
                    if state != "connected":
                        self.assertIsNone(pair)
                    else:
                        self.assertEqual(pair.session_id, earlier)

    def test_switch_expiry_then_retry_recovers(self):
        module = self.module()
        previous = self.first_window()
        with patch.object(
            module.store_lock, "held",
            side_effect=module.store_lock.StoreLockBusy("windows"),
        ):
            result = self.run_connect(switch=True)
        self.assertEqual(result, (1, "", module.SWITCH_STEP5_EXPIRY_LINES["ended"] + "\n"))
        self.assertEqual([row[0] for row in self.trace], [
            "open", "identify", "open", "session.resume", "session.end", "sign-in", "session.end",
        ])
        self.assertEqual((self.trace[-1][1]["key_id"], self.trace[-1][1]["session_id"]), ("id-b", "session-b"))
        self.assertEqual(window_record.read(WINDOW, home=self.home), previous)
        self.assertEqual(self.record().seat_id, "seat-b")

        before = self.record_bytes(WINDOW)
        self.trace.clear()
        self.key_reads.clear()
        self.assert_window_mismatch(before)
        self.assertEqual(self.trace[1][2], "id-b")
        self.trace.clear()
        not_current = api_client.ApiErrorValue(
            "E_API_AUTH", "auth", {"kind": "session_not_current"}, "sign_in_first",
        )
        self.assertEqual(self.run_connect(switch=True, resumed=not_current)[0], 0)
        self.assertEqual([row[0] for row in self.trace], [
            "open", "identify", "open", "session.resume", "sign-in", "delivery.list", "replay",
        ])
        self.assertEqual(window_record.read(WINDOW, home=self.home).session_id, "session-b")

    def test_connect_calls_are_inside_the_transaction(self):
        actual = seat_record.transaction
        active = False

        @contextmanager
        def transaction(*args, **kwargs):
            nonlocal active
            with actual(*args, **kwargs) as tx:
                active = True
                try:
                    yield tx
                finally:
                    active = False

        for switching, expected in (
            (False, ["open", "identify", "sign-in"]),
            (True, ["open", "identify", "open", "session.resume", "session.end", "sign-in"]),
        ):
            with self.subTest(switching=switching):
                if switching:
                    self.first_window()
                calls = []

                def observe(op, _bound):
                    calls.append((op, active))

                with patch.object(seat_record, "transaction", side_effect=transaction):
                    self.assertEqual(self.run_connect(switch=switching, observe=observe)[0], 0)
                self.assertEqual(calls, [(op, True) for op in expected] + [("delivery.list", False), ("replay", False)])

    def test_connect_and_sign_in_keep_one_order(self):
        from adapters.sign_in import run_sign_in

        module = self.module()
        order = []
        write = seat_record.SeatTransaction.write

        def record_write(tx, *args):
            order.append("write")
            return write(tx, *args)

        class Client:
            def identify(inner, key, **kwargs):
                order.append("identify")
                return IDENTITY

            def sign_in(inner, key, host, host_session_id, operation_key, **kwargs):
                order.append("sign-in")
                self.assertEqual(self.record().seat_id, "seat-b")
                return SIGNED

            def close(inner):
                pass

        def open_client(*_args, **_kwargs):
            return Client()

        args = argparse.Namespace(key=str(self.key), switch=False, ready=self.ready,
                                  host=HOST, host_session_id=HOST_SESSION, operation_key=None)
        with (
            redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()),
            patch.object(seat_record.SeatTransaction, "write", record_write),
            patch.object(api_client, "read_key_file", return_value=api_client.SeatKey("id-b", "fixture")),
            patch.object(api_client, "read_ready_file", return_value=api_client.ReadyFile(
                self.ready, "socket", "store", "build", "schema", 1)),
            patch.object(module.pending_ends, "drain_share"),
        ):
            self.assertEqual(run_sign_in(args, self.env, open_client=open_client,
                                         home=self.home, clock=time.monotonic), 0)
            self.assertEqual(order, ["identify", "write", "sign-in"])
            order.clear()
            self.assertEqual(module.run_connect(args, self.env, open_client=open_client, home=self.home), 0)
            self.assertEqual(order, ["identify", "write", "sign-in"])

    def _seat_transitions(self, *, switching):
        module = self.module()
        active = {}
        ended = set()
        operations = []
        position = {"id-a": ("already-delivered", ("queued-before-switch",))}
        generations = {}
        first_key = self.home / "key-a"
        first_key.touch(mode=0o600)
        real_write = window_record.write

        def seat_id(key_id):
            return "seat-" + key_id[-1]

        class Client:
            def identify(inner, key, *, deadline):
                operations.append(("identify", key.key_id))
                return dict(seat_id=seat_id(key.key_id), seat_address=seat_id(key.key_id) + ".implementer",
                            project_id="project")

            def sign_in(inner, key, host, host_session_id, operation_key, *, deadline):
                operations.append(("sign-in", key.key_id))
                prior = active.get(key.key_id)
                if prior:
                    ended.add(prior)
                generation = generations.get(key.key_id, 0) + 1
                generations[key.key_id] = generation
                new = active[key.key_id] = f"{key.key_id}-{generation}"
                inner.bound_key = key.key_id
                return dict(session_id=new, generation=generation, seat_id=seat_id(key.key_id),
                            project_id="project", session_state="open")

            def call(inner, method, args, *, deadline):
                if method == "delivery.list":
                    operations.append((method, inner.bound_key))
                    if args != {"claim": "false", "limit": "1"}:
                        raise api_client.LocalRefusal("fixture_unexpected_call")
                    return {"rows": [], "more": "0"}
                key_id, session_id = args["key_id"], args["session_id"]
                operations.append((method, key_id))
                if method not in ("session.resume", "session.end"):
                    raise AssertionError(f"unexpected connect call: {method}")
                if active.get(key_id) != session_id:
                    return api_client.ApiErrorValue(
                        "E_API_AUTH", "auth", {"kind": "session_not_current"}, "sign_in_first",
                    )
                if method == "session.resume":
                    return {"session_id": session_id}
                ended.add(active.pop(key_id))
                return {"ended_at": 1}

            def close(inner):
                pass

        service = Client()

        def mark_write(record, *, home):
            operations.append(("window-write", record.session_id))
            self.assertEqual(active["id-" + record.seat_id[-1]], record.session_id)
            return real_write(record, home=home)

        def invoke(key, thread, host_session, *, switch=False):
            env = {**self.env, "CODEX_THREAD_ID": thread, "CODEX_SESSION_ID": host_session}
            self.assertEqual(module.run_connect(
                argparse.Namespace(key=str(key), switch=switch), env,
                open_client=lambda *_args, **_kwargs: service, home=self.home,
            ), 0)
            return window_record.read("cx-" + thread, home=self.home)

        with (
            redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()),
            patch.object(window_record, "write", side_effect=mark_write),
            patch.object(api_client, "read_key_file", side_effect=lambda path: api_client.SeatKey(
                "id-" + Path(path).name[-1], "fixture")),
            patch.object(api_client, "read_ready_file", return_value=api_client.ReadyFile(
                self.ready, "socket", "store", "build", "schema", 1)),
            patch.object(module.pending_ends, "drain_share"),
        ):
            first = invoke(first_key, THREAD, HOST_SESSION)
            self.assertEqual((first.session_id, first.connected), ("id-a-1", True))
            operations.clear()
            if switching:
                second = invoke(self.key, THREAD, HOST_SESSION, switch=True)
                self.assertEqual((second.seat_id, second.session_id), ("seat-b", "id-b-1"))
                self.assertEqual(self.record().seat_id, "seat-b")
                self.assertEqual(active, {"id-b": "id-b-1"})
                self.assertIn(first.session_id, ended)
                self.assertEqual(position["id-a"], ("already-delivered", ("queued-before-switch",)))
                position["id-a"] = ("already-delivered", ("queued-before-switch", "filed-while-on-b"))
                third = invoke(first_key, THREAD, HOST_SESSION, switch=True)
                self.assertEqual((third.seat_id, third.session_id), ("seat-a", "id-a-2"))
                self.assertEqual(self.record().seat_id, "seat-a")
                self.assertEqual(active, {"id-a": "id-a-2"})
                self.assertEqual(ended, {"id-a-1", "id-b-1"})
                self.assertEqual(position["id-a"], ("already-delivered", ("queued-before-switch", "filed-while-on-b")))
                self.assertEqual(operations, [
                    ("identify", "id-b"), ("session.resume", "id-a"), ("session.end", "id-a"),
                    ("sign-in", "id-b"), ("window-write", "id-b-1"), ("delivery.list", "id-b"),
                    ("identify", "id-a"), ("session.resume", "id-b"), ("session.end", "id-b"),
                    ("sign-in", "id-a"), ("window-write", "id-a-2"), ("delivery.list", "id-a"),
                ])
                self.assertEqual(len(list((self.home / ".adt" / "windows").glob("*.json"))), 1)
            else:
                second = invoke(first_key, "other-thread", "other-host-session")
                self.assertEqual((second.seat_id, second.session_id, second.connected), ("seat-a", "id-a-2", True))
                self.assertEqual(active, {"id-a": "id-a-2"})
                self.assertEqual(ended, {"id-a-1"})
                self.assertEqual(operations, [
                    ("identify", "id-a"), ("sign-in", "id-a"), ("window-write", "id-a-2"), ("delivery.list", "id-a"),
                ])
                # W2a allows a stale connected flag. Store refusal is the
                # effective disconnect; Task 7 owns the off report and ringing.
                self.assertEqual(window_record.read(WINDOW, home=self.home), first)
                old = service.call("session.resume", {"key_id": "id-a", "session_id": first.session_id},
                                   deadline=time.monotonic() + 1)
                self.assertEqual(old.cause, {"kind": "session_not_current"})

    def test_connect_moves_seat_between_windows(self):
        self._seat_transitions(switching=False)

    def _session_change_reaches_old_doorbell(self, *, hand_sign_in):
        from adapters.sign_in import run_sign_in
        from relay_engine.api_protocol import api_error
        from .test_relay_monitor import load_script

        monitor = load_script()
        import pending_ends as follower_pending_ends

        module = self.module()
        trace = []
        current = None
        generation = 0
        switched = False
        ready = api_client.ReadyFile(self.ready, "socket", "store", "build", "schema", 1)
        if hand_sign_in:
            registry, _ = api_client._registry_and_digest()
            wire = api_error(registry, "session_not_current")
            refusal = api_client.ApiErrorValue(wire["code"], wire["class"], wire["cause"], wire["remedy"])
            reason = "session-not-current"
            line = "relay: session not current. Follow the reconnect section of your role instructions."
        else:
            # This delivery-specific arm is supplied by the stand-in on this base.
            refusal = api_client.ApiErrorValue("E_API_AUTH", "auth", {"kind": "session_replaced"}, "retry")
            reason = "replaced"
            line = "relay: replaced by another window"

        class Client:
            bound = None

            def identify(inner, _key, **_kwargs):
                return IDENTITY

            def sign_in(inner, _key, host, host_session_id, _operation_key, **_kwargs):
                nonlocal generation, current
                generation += 1
                inner.bound = current = f"signed-{generation}"
                trace.append(("sign-in", host, host_session_id, current))
                return {**SIGNED, "session_id": current, "generation": generation, "session_state": "open"}

            def call(inner, op, args, **_kwargs):
                nonlocal switched
                if op == "delivery.list":
                    self.assertEqual(inner.bound, current)
                    self.assertEqual(args, {"claim": "false", "limit": "1"})
                    return {"rows": [], "more": "0"}
                if op == "session.resume":
                    self.assertEqual(args["session_id"], current)
                    inner.bound = current
                    trace.append((op, inner.bound))
                    return {**SIGNED, "session_id": inner.bound, "generation": generation}
                if op == "session.doorbell-state":
                    trace.append((op, inner.bound, args["state"], args.get("reason")))
                    return {}
                self.assertEqual(op, "delivery.wait")
                self.assertFalse(switched, "the old follower attempted another wait after the refusal")
                trace.append((op, inner.bound))
                self.assertEqual(inner.bound, current)
                switched = True
                if hand_sign_in:
                    args = argparse.Namespace(key=str(self.key), ready=self.ready, host=HOST,
                                              host_session_id=HOST_SESSION, operation_key=None)
                    with redirect_stdout(io.StringIO()):
                        self.assertEqual(run_sign_in(args, self.env, open_client=open_client,
                                                     home=self.home, clock=lambda: 100.0), 0)
                else:
                    connect("another-thread", "another-host-session")
                self.assertNotEqual(inner.bound, current)
                return refusal

            def close(inner):
                trace.append(("close", inner.bound))

        class Worker:
            def __init__(inner, **_kwargs):
                pass

            def start(inner):
                trace.append(("replay-start",))

            def cancel(inner):
                trace.append(("replay-cancel",))

        def open_client(*_args, **_kwargs):
            return Client()

        def connect(thread, host_session):
            env = {**self.env, "CODEX_THREAD_ID": thread, "CODEX_SESSION_ID": host_session}
            args = argparse.Namespace(key=str(self.key), switch=False)
            clock = SimpleNamespace(monotonic=lambda: 100.0, time=lambda: 1000.0)
            with redirect_stdout(io.StringIO()):
                self.assertEqual(module.run_connect(args, env, open_client=open_client,
                                                    home=self.home, clock=clock), 0)

        local_window = monitor.window.Window(HOST, WINDOW, None, None, THREAD, "thread")
        with patch.object(monitor, "note_dir", return_value=self.home):
            store = monitor.NoteStore(HOST_SESSION)
        idle = []

        def stop_after_refusal(_delay):
            idle.append(store.load())
            monitor._STOP_SIGNAL.append(signal.SIGTERM)

        with (
            patch.object(api_client, "read_key_file", return_value=api_client.SeatKey("id-b", "fixture")),
            patch.object(api_client, "read_ready_file", return_value=ready),
            patch.object(api_client, "read_ready_record", return_value=(ready, "1" * 64)),
            patch.object(api_client.ApiClient, "open", side_effect=open_client),
            patch.object(module.pending_ends, "drain_share"),
            patch.object(follower_pending_ends, "ReplayWorker", Worker),
            patch.object(monitor, "follow_window", return_value=local_window),
            patch.object(monitor, "NoteStore", return_value=store),
            patch.object(monitor, "_STOP_SIGNAL", []),
            patch.object(monitor, "_follow_wait", stop_after_refusal),
            patch.object(monitor, "WindowLock") as window_lock,
            patch.object(monitor, "process_start_time", return_value="fixture-start"),
            patch.object(monitor, "leader_record", return_value={"pid": 1, "start_time": "fixture-start",
                                                                   "instance": "old-doorbell"}),
            patch.object(monitor, "FdSink"),
            patch.object(monitor.Path, "home", return_value=self.home),
        ):
            window_lock.return_value.holder_instance.return_value = "old-doorbell"
            connect(THREAD, HOST_SESSION)
            before = window_record.read(WINDOW, home=self.home)
            with tempfile.TemporaryFile(mode="w+") as output, redirect_stdout(output):
                self.assertEqual(monitor._follow(argparse.Namespace(host=HOST), HOST_SESSION), 0)
                output.seek(0)
                self.assertEqual(output.read().splitlines(), [line, "relay-monitor: stopped: terminated"])
            self.assertEqual(len(idle), 1)
            self.assertEqual(idle[0]["leader"]["instance"], "old-doorbell")
            self.assertEqual(idle[0]["exit"]["reason"], reason)
        self.assertEqual(window_record.read(WINDOW, home=self.home), before)
        self.assertEqual(current, "signed-2")
        if not hand_sign_in:
            second = window_record.read("cx-another-thread", home=self.home)
            self.assertEqual((before.connected, second.connected, second.session_id), (True, True, current))
        self.assertEqual([event for event in trace if event[0] == "session.doorbell-state"],
                         [("session.doorbell-state", "signed-1", "armed", None),
                          ("session.doorbell-state", "signed-1", "off", reason)])
        self.assertEqual(trace[-2:], [("close", "signed-1"), ("replay-cancel",)])

    def test_hand_sign_in_deafens_visibly(self):
        self._session_change_reaches_old_doorbell(hand_sign_in=True)

    def test_two_windows_same_seat_one_replaced_line(self):
        self._session_change_reaches_old_doorbell(hand_sign_in=False)

    def test_switch_seat_in_window_keeps_first_seat_position(self):
        self._seat_transitions(switching=True)

    def _competing_connects(self, *, first_refused):
        from concurrent.futures import ThreadPoolExecutor

        module = self.module()
        trace = []
        first_in_sign_in = threading.Event()
        second_blocked_by_lock = threading.Event()
        actual_flock = seat_record.fcntl.flock
        actual_write = seat_record.SeatTransaction.write
        actual_restore = seat_record.SeatTransaction.restore
        write_window = window_record.write
        refused = api_client.ApiErrorValue(
            "E_API_UNAVAILABLE", "unavailable", {"kind": "runtime_not_ready"}, "retry_later",
        )

        def flock(fd, operation):
            try:
                return actual_flock(fd, operation)
            except BlockingIOError:
                if threading.current_thread().name == "second-connect":
                    second_blocked_by_lock.set()
                raise

        def step(name):
            trace.append((threading.current_thread().name, name))

        def seat_write(tx, *args):
            step("seat-write")
            return actual_write(tx, *args)

        def seat_restore(tx):
            step("restore")
            return actual_restore(tx)

        def window_write(*args, **kwargs):
            step("window-write")
            return write_window(*args, **kwargs)

        class Client:
            def __init__(inner, first):
                inner.first = first

            def identify(inner, key, *, deadline):
                step("identify")
                return IDENTITY

            def sign_in(inner, key, host, host_session_id, operation_key, *, deadline):
                step("sign-in")
                if inner.first:
                    first_in_sign_in.set()
                    if not second_blocked_by_lock.wait(60):
                        raise AssertionError("second connect did not witness the held transaction lock")
                    if first_refused:
                        return refused
                return {**SIGNED, "session_id": "session-first" if inner.first else "session-second"}

            def close(inner):
                pass

        def connect(first):
            threading.current_thread().name = "first-connect" if first else "second-connect"
            environ = dict(self.env)
            environ["ADT_READY_FILE"] = "first" if first else "second"
            if not first:
                environ["CODEX_THREAD_ID"] = "other-thread"
                if not first_refused:
                    environ["CODEX_SESSION_ID"] = "other-host-session"
            return module.run_connect(
                argparse.Namespace(key=str(self.key), switch=False), environ,
                open_client=lambda ready, **_kwargs: Client(ready.path == "first"), home=self.home,
            )

        with (
            redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()),
            patch.object(seat_record.fcntl, "flock", side_effect=flock),
            patch.object(seat_record.SeatTransaction, "write", seat_write),
            patch.object(seat_record.SeatTransaction, "restore", seat_restore),
            patch.object(window_record, "write", side_effect=window_write),
            patch.object(api_client, "read_key_file", return_value=api_client.SeatKey("id-b", "fixture")),
            patch.object(api_client, "read_ready_file", side_effect=lambda path: api_client.ReadyFile(
                path, "socket", "store", "build", "schema", 1)),
            patch.object(module.pending_ends, "drain_share"),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            first = pool.submit(connect, True)
            self.assertTrue(first_in_sign_in.wait(60))
            second = pool.submit(connect, False)
            self.assertEqual(first.result(timeout=60), 75 if first_refused else 0)
            self.assertEqual(second.result(timeout=60), 0)
        expected_first = ["identify", "seat-write", "sign-in", "restore" if first_refused else "window-write"]
        expected_second = ["identify", "seat-write", "sign-in", "window-write"]
        self.assertEqual(trace, [("first-connect", op) for op in expected_first] +
                         [("second-connect", op) for op in expected_second])
        self.assertEqual(self.record().seat_id, "seat-b")
        self.assertEqual(window_record.read("cx-other-thread", home=self.home).session_id, "session-second")

    def test_two_windows_same_seat_connects_are_ordered(self):
        self._competing_connects(first_refused=False)

    def test_connect_transaction_blocks_rollback_over_newer_connect(self):
        self._competing_connects(first_refused=True)

    def test_connect_killed_inside_transaction(self):
        child = """
import argparse, os, signal, sys
from pathlib import Path
from adapters import connect, seat_record
from relay_engine import api_client

home = Path(sys.argv[1])
phase = sys.argv[2]
service = home / 'service-session'
def kill():
    os.kill(os.getpid(), signal.SIGKILL)

class Client:
    def identify(self, key, *, deadline):
        return dict(seat_id='b', seat_address='b.implementer', project_id='p')
    def sign_in(self, *args, **kwargs):
        if phase == 'after-service-write':
            service.write_text('b')
        kill()

if phase == 'before-write':
    seat_record.SeatTransaction.write = lambda *args: kill()
api_client.read_ready_file = lambda path: api_client.ReadyFile(path, 'socket', 'store', 'build', 'schema', 1)
api_client.read_key_file = lambda path: api_client.SeatKey('id', 'fixture')
connect.run_connect(argparse.Namespace(key=str(home/'key'), switch=False),
    dict(CODEX_THREAD_ID='window', CODEX_SESSION_ID='host', ADT_READY_FILE='ready'),
    open_client=lambda *args, **kwargs: Client(), home=home)
"""
        for phase, initial, expected in (
            ("before-write", None, (None, None)),
            ("before-sign-in", None, ("b", None)),
            ("before-sign-in", "b", ("b", "b")),
            ("after-service-write", None, ("b", "b")),
        ):
            with (self.subTest(phase=phase, initial=initial), tempfile.TemporaryDirectory() as directory,
                  disposable_account(directory)):
                home = Path(directory)
                (home / "key").touch(mode=0o600)
                marker = home / "service-session"
                if initial is not None:
                    marker.write_text(initial)
                result = subprocess.run([sys.executable, "-c", child, str(home), phase],
                                        capture_output=True, timeout=KILLED_CONNECT_CHILD_TIMEOUT_SECONDS)
                self.assertEqual(result.returncode, -signal.SIGKILL, result.stderr.decode())
                record = seat_record.read(HOST, "host", home=home)
                self.assertEqual((record.seat_id if record else None,
                                  marker.read_text() if marker.exists() else None), expected)
                self.assertIsNone(window_record.read("cx-window", home=home))
                with seat_record.transaction(HOST, "host", home=home, wait_s=0):
                    pass  # No orphaned advisory lock.

    def test_connect_waits_for_a_claim_in_progress(self):
        wait_failures = []
        self.addCleanup(self.assertEqual, wait_failures, [])
        module = self.module()
        lock = module.store_lock.held
        locked, contended, released = threading.Event(), threading.Event(), threading.Event()
        seen = []
        write = window_record.write

        def claim():
            with lock(module.store_lock.WINDOWS, home=self.home, deadline=None):
                locked.set()
                if not contended.wait(180):
                    wait_failures.append('claim: contended wait returned False')
            released.set()

        def after_real_contention(_delay):
            contended.set()
            self.assertTrue(released.wait(60))

        def watched_write(*args, **kwargs):
            seen.append(released.is_set())
            return write(*args, **kwargs)

        # A real flock refusal reaches the retry sleep. Freeze only the store
        # clock so scheduler latency cannot exhaust its production lock cap.
        store_clock = SimpleNamespace(monotonic=lambda: 0.0, sleep=after_real_contention)
        worker = threading.Thread(target=claim)
        worker.start()
        try:
            self.assertTrue(locked.wait(60))
            with patch.object(module.store_lock, "time", store_clock), patch.object(
                window_record, "write", side_effect=watched_write,
            ):
                rc, _, err = self.run_connect()
            self.assertEqual((rc, err), (0, ""))
            self.assertTrue(contended.is_set())
            self.assertEqual(seen, [True])
            self.assertEqual(window_record.read(WINDOW, home=self.home).session_id, "session-b")
        finally:
            contended.set()
            worker.join(60)
        self.assertFalse(worker.is_alive())

    def test_window_store_lock_uses_remaining_duration(self):
        clock = type("Clock", (), {
            "monotonic": staticmethod(lambda: time.monotonic() - 100_000.0),
            "time": staticmethod(time.time),
        })()
        rc, out, err = self.run_connect(clock=clock)
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(out, codex_success())
        self.assertEqual(window_record.read(WINDOW, home=self.home).session_id, "session-b")

    def test_window_write_refusal_restores_even_after_service_budget_expires(self):
        for restored in ("done", "failed"):
            with self.subTest(restore=restored):
                self.trace.clear()
                now = time.monotonic()
                clock = SimpleNamespace(monotonic=lambda: now, time=time.time)

                def invalid_window(*args, **kwargs):
                    nonlocal now
                    now += 28
                    raise ValueError("fixture: window record refused")

                failing = (nullcontext() if restored == "done" else
                           patch.object(seat_record.SeatTransaction, "restore",
                                        side_effect=OSError("fixture restore failed")))
                with failing, patch.object(window_record, "write", side_effect=invalid_window):
                    result = self.run_connect(clock=clock)
                self.assertEqual(result, (1, "", W3_PLAIN[("not_established", restored)] + "\n"))
                self.assertEqual([row[0] for row in self.trace], ["open", "identify", "sign-in"])
                if restored == "done":
                    self.assertIsNone(self.record())
                else:
                    self.assertEqual(self.record().seat_id, "seat-b")
                self.assertIsNone(window_record.read(WINDOW, home=self.home))

    def test_connect_single_deadline(self):
        # The injected clock needs no host uptime. An exact origin keeps both
        # arithmetic paths to start + 27.5 exact, including on Linux.
        start = 100.0

        class Clock:
            now = start

            def monotonic(self):
                return self.now

            time = staticmethod(time.time)

        clock = Clock()
        args_enter = seat_record.transaction
        bound = []

        def last_lock(host, session, *, home, wait_s):
            bound.append(wait_s)
            clock.now = start + 24.0
            return args_enter(host, session, home=home, wait_s=wait_s)

        def hang(deadline):
            self.assertEqual(deadline, start + 27.5)
            clock.now = deadline
            raise api_client.EndpointUnavailable("unknown")

        with patch.object(seat_record, "transaction", side_effect=last_lock):
            rc, out, err = self.run_connect(clock=clock, signed=hang)
        self.assertEqual(bound, [15.0])
        self.assertEqual((rc, out), (75, ""))
        self.assertEqual(json.loads(err)["outcome"], "unknown")
        self.assertIsNone(self.record())
        self.assertIsNone(window_record.read(WINDOW, home=self.home))
        self.assertEqual([row[0] for row in self.trace], ["open", "identify", "sign-in"])

    def test_connect_shortens_transaction_wait_to_remaining_budget(self):
        now = 100.0
        clock = SimpleNamespace(monotonic=lambda: now, time=time.time)
        transaction = seat_record.transaction

        def read_key(_path):
            nonlocal now
            now += 20.0
            return api_client.SeatKey("id-b", "secret-b-fixture")

        module = self.module()
        args = argparse.Namespace(key=str(self.key), switch=False)
        with (
            patch.object(api_client, "read_key_file", side_effect=read_key),
            patch.object(seat_record, "transaction", wraps=transaction) as observed,
            patch.object(window_record, "read", side_effect=OSError("fixture: stop after acquiring transaction")),
            redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(module.run_connect(args, self.env, open_client=None, home=self.home, clock=clock), 1)
        observed.assert_called_once_with(HOST, HOST_SESSION, home=self.home, wait_s=7.5)

    def test_connect_refuses_a_contended_transaction(self):
        module = self.module()
        with seat_record.transaction(HOST, HOST_SESSION, home=self.home), patch.object(
            seat_record, "TRANSACTION_WAIT_S", 0.05,
        ):
            result = self.run_connect()
        self.assertEqual(result, (1, "",
            "adt connect: another connect is running on this machine; run this again when it has finished\n"))
        self.assertEqual(self.trace, [])
        self.assertIsNone(self.record())

    def test_connect_calls_carry_the_single_deadline(self):
        from adapters import sign_in

        module = self.module()
        start = 100.0

        class Clock:
            now = start

            def monotonic(self):
                return self.now

            def sleep(self, delta):
                self.now += delta

            time = staticmethod(time.time)

        parent = self.home
        for route, after_sign_in, busy, switched in (
            ("success", 126.0, False, False),
            ("success", 126.0, False, True),
            ("mismatch", 126.25, False, False),
            ("mismatch", 126.25, False, True),
            ("mismatch", 127.5, False, False),
            ("expiry", 126.25, True, False),
            ("expiry", 126.25, True, True),
            ("expiry", 127.25, True, False),
            ("expiry", 127.25, True, True),
        ):
            with (self.subTest(route=route, after_sign_in=after_sign_in, switch=switched),
                  patch.object(self, "home", parent / f"deadline-{route}-{after_sign_in}-{switched}")):
                self.home.mkdir()
                self.trace.clear()
                if switched:
                    self.first_window()
                with seat_record.transaction(HOST, HOST_SESSION, home=self.home) as tx:
                    tx.write("seat-a", "prior.implementer", "first-project")
                before = self.record()
                clock = Clock()
                seen, waits, restored = [], [], []
                acquire = module.store_lock.held
                write = window_record.write
                restore = seat_record.SeatTransaction.restore

                def observe(name, bound):
                    launch = clock.now
                    seen.append((name, launch, bound))
                    if name == "sign-in":
                        clock.now = after_sign_in
                    elif name in ("identify", "session.resume", "session.end", "open"):
                        clock.now += 1.0
                    if name == ("session.end" if switched else "identify") and launch < 110.0:
                        clock.now = 124.0

                def watch_lock(store, *, home, deadline):
                    waits.append((clock.now, deadline))
                    return acquire(store, home=home, deadline=deadline)

                def watch_write(*args, **kwargs):
                    write(*args, **kwargs)
                    clock.now = 128.25  # The replay share is now clipped to 1.25 s.

                def watch_restore(tx):
                    restored.append(clock.now)
                    restore(tx)

                def busy_flock(*_args):
                    raise BlockingIOError()

                locks = module.store_lock.fcntl
                blocked = SimpleNamespace(
                    LOCK_EX=locks.LOCK_EX, LOCK_NB=locks.LOCK_NB,
                    flock=busy_flock,
                )
                with (
                    patch.object(module, "time", clock),
                    patch.object(module.store_lock, "time", clock),
                    patch.object(module.store_lock, "fcntl", blocked if busy else locks),
                    patch.object(module.store_lock, "held", side_effect=watch_lock),
                    patch.object(window_record, "write", side_effect=watch_write),
                    patch.object(sign_in, "_monotonic", clock.monotonic),
                    patch.object(seat_record.SeatTransaction, "restore", watch_restore),
                ):
                    signed = {**SIGNED, "seat_id": "mismatch-seat"} if route == "mismatch" else SIGNED
                    rc, out, err = self.run_connect(clock=clock, observe=observe, signed=signed, switch=switched)

                names = (["open", "identify", "open", "session.resume", "session.end", "sign-in"]
                         if switched else ["open", "identify", "sign-in"])
                if route == "success":
                    names += ["replay"]
                    self.assertEqual((rc, err), (0, ""))
                else:
                    launch = min(after_sign_in + 0.5, 127.5) if busy else after_sign_in
                    if launch < 127.5:
                        names += ["session.end"]
                        self.assertAlmostEqual(seen[-1][1], launch)
                    self.assertEqual((rc, out), (1, ""))
                    if route == "expiry":
                        outcome = "ended" if launch < 127.5 else "not_established"
                        expected = W3_SWITCH[outcome] if switched else W3_PLAIN[(outcome, "done")]
                        self.assertEqual(err, expected + "\n")
                    elif launch == 127.5:
                        self.assertIn("ending that session failed or got no answer", err)
                    self.assertEqual(len(restored), 0 if switched else 1)
                    self.assertEqual(self.record().seat_id, "seat-b" if switched else before.seat_id)
                self.assertEqual([name for name, _, _ in seen], names)
                self.assertEqual(waits, [] if route == "mismatch" else [(after_sign_in, 127.5)])
                for name, launch, bound in seen:
                    if name == "replay":
                        self.assertEqual(bound, min(2.0, 129.5 - launch))
                        self.assertGreater(bound, 0)
                    else:
                        self.assertEqual(bound, min(launch + 5.0, 127.5), name)
                        self.assertGreater(bound, launch, name)

    def test_connect_identifies_before_write(self):
        refused = api_client.ApiErrorValue(
            "E_API_AUTH", "auth", {"kind": "credential_rejected"}, "sign_in_first",
        )
        self.assertNotEqual(self.run_connect(identified=refused)[0], 0)
        self.assertEqual([row[0] for row in self.trace], ["open", "identify"])
        self.assertIsNone(self.record())
        self.assertIsNone(window_record.read(WINDOW, home=self.home))
        self.trace.clear()
        rc, out, err = self.run_connect()
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual([row[0] for row in self.trace], ["open", "identify", "sign-in", "delivery.list", "replay"])
        self.assertIsNone(self.trace[1][1])
        record = self.trace[2][1]
        self.assertEqual((record.seat_id, record.seat_address, record.project_id),
                         (IDENTITY["seat_id"], IDENTITY["seat_address"], IDENTITY["project_id"]))
        self.assertEqual(out, codex_success())

    def test_connect_fills_host_identity(self):
        rc, out, err = self.run_connect()
        self.assertEqual((rc, err), (0, ""))
        item = window_record.read(WINDOW, home=self.home)
        self.assertEqual((item.host, item.host_session_id), (HOST, HOST_SESSION))
        self.assertEqual(out, codex_success())

    def test_connect_codex_fills_codex_session_id(self):
        self.assertNotEqual(HOST_SESSION, THREAD)
        rc, _, err = self.run_connect()
        self.assertEqual((rc, err), (0, ""))
        signed = next(row for row in self.trace if row[0] == "sign-in")
        self.assertEqual(signed[2:4], (HOST, HOST_SESSION))
        self.assertIsNotNone(self.record())
        self.assertIsNone(seat_record.read(HOST, THREAD, home=self.home))
        item = window_record.read(WINDOW, home=self.home)
        self.assertEqual((item.host_session_id, item.session_id, item.seat_id, item.generation),
                         (HOST_SESSION, "session-b", "seat-b", 2))
        self.assertTrue(item.connected)
        self.assertIsNone(window_record.read("cx-" + HOST_SESSION, home=self.home))


class ReturningChatConnectTests(unittest.TestCase):
    project = "a1234567-89ab-4def-8123-456789abcdef"
    seat = "b1234567-89ab-4def-8123-456789abcdef"
    other = "c1234567-89ab-4def-8123-456789abcdef"

    def setUp(self):
        from relay_engine import account_paths

        case = self.case = ConnectTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.home = case.home.resolve()
        self.env = dict(case.env, HOME=str(case.home), CODEX_THREAD_ID=HOST_SESSION)
        self.window = "cx-" + HOST_SESSION
        self.identity = dict(IDENTITY, seat_id=self.seat, project_id=self.project)
        self.signed = dict(SIGNED, seat_id=self.seat, project_id=self.project)
        keys = account_paths.store_root() / "projects" / self.project / "keys"
        self.current = keys / self.seat / "d1234567-89ab-4def-8123-456789abcdef.key"
        self.retired = keys / self.seat / "e1234567-89ab-4def-8123-456789abcdef.key"
        self.foreign = keys / self.other / self.current.name
        for path in (self.current, self.retired, self.foreign):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch(mode=0o600)
        case.key_files = {path: api_client.SeatKey(path.stem, "fixture") for path in
                          (self.current, self.retired, self.foreign)}

    def seed(self, *, other=False):
        previous = self.foreign if other else self.retired
        window = window_record.WindowRecord(
            self.window, HOST, HOST_SESSION, self.other if other else self.seat,
            "first.implementer" if other else self.identity["seat_address"], self.project,
            str(previous), "session-a", 1, self.case.ready, True, 1)
        return self.case.seed_window(self.window, window, seated=self.identity)

    def guard(self, path, *, enabled=True, allow=True):
        from adapters import pre_tool_use

        command = "adt connect --key " + shlex.quote(str(path))
        payload = dict(tool_name="exec_command", tool_input={"cmd": command}, session_id=HOST_SESSION,
                       cwd=str(self.case.home))
        override = patch.dict(pre_tool_use.RETURNING_CHAT_PASS, codex=True) if enabled else nullcontext()
        with override:
            answer = pre_tool_use.run_pre_tool_use(HOST, payload, self.env)
        self.assertEqual((self.case.key_reads, self.case.trace), ([], []))
        if not allow:
            self.assertEqual(answer[0], 2)
            self.assertIn("(authority.key-file-read)", answer[1])
            return None
        self.assertEqual(answer, (0, ""))
        *prefix, key = shlex.split(command)
        self.assertEqual(prefix, ["adt", "connect", "--key"])
        return key

    def connect(self, path):
        key = self.guard(path)
        identity = RETIRED if path == self.retired else self.identity
        result = self.case.run_connect(key=key, environ=self.env, identified=identity, signed=self.signed)
        self.assertEqual(self.case.key_reads, [path])
        return result

    def test_returning_chat_after_replace(self):
        self.seed()
        rc, _, err = self.connect(self.current)
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual([row[0] for row in self.case.trace],
                         ["open", "identify", "sign-in", "delivery.list", "replay"])
        self.assertEqual(self.case.trace[1][2], self.current.stem)
        window = window_record.read(self.window, home=self.case.home)
        self.assertEqual((window.project_id, window.seat_id, window.key_path),
                         (self.project, self.seat, str(self.current)))

    def test_returning_chat_retired_key(self):
        before = self.seed()
        self.assertNotEqual(self.connect(self.retired)[0], 0)
        self.assertEqual([row[0] for row in self.case.trace], ["open", "identify"])
        self.assertEqual(self.case.trace[1][2], self.retired.stem)
        self.assertEqual(self.case.record_bytes(self.window), before)

    def test_mismatched_window_seated_s_window_t(self):
        before = self.seed(other=True)
        self.assertEqual(self.connect(self.current), (1, "", WINDOW_MISMATCH))
        self.assertEqual([row[0] for row in self.case.trace], ["open", "identify"])
        self.assertEqual(self.case.record_bytes(self.window), before)

    def test_seated_other_seat_key_denied(self):
        before = self.seed()
        self.guard(self.foreign, allow=False)
        self.assertEqual(self.case.record_bytes(self.window), before)

    def test_default_off_joined(self):
        before = self.seed()
        self.guard(self.current, enabled=False, allow=False)
        self.assertEqual(self.case.record_bytes(self.window), before)


NOT_CONNECTED_LINE = ("doorbell: this window is not connected. This command does not connect. "
                      "Follow the reconnect section of your role instructions.")
UNKNOWN_LINE = ("doorbell: unknown — this window's record cannot be checked. Use the seat address from your "
                "boot relay or role instructions with adt inbox, and read each relay with adt read <relay_id>. "
                "If you know no seat address, follow the reconnect section of your role instructions.")
RECONNECT = ". Follow the reconnect section of your role instructions."


@contextmanager
def local_observation(monitor, record, *, refuse_reads=False):
    """Start after fixture construction. Detect attempts even when a caller catches the fault."""
    import builtins
    from contextlib import ExitStack
    import fcntl
    import os
    import socket
    from adapters import connect
    from relay_engine import account_layout

    paths = (account_layout.account_folder(Path.home()), Path(os.environ["TMPDIR"]) / "adt-relay-monitor")

    def snapshot():
        result = {}
        for root in paths:
            for path in [root, *root.rglob("*")]:
                if path.exists():
                    info = path.lstat()
                    result[path] = (info.st_dev, info.st_ino, info.st_mode,
                                    path.read_bytes() if path.is_file() else None)
        return result

    before = snapshot()
    attempts = []
    forbidden = {record.key_path, record.ready_path}

    def reject(label):
        def deny(*args, **kwargs):
            attempts.append(label)
            raise AssertionError(label)
        return deny

    def checked(opener):
        def opened(path, *args, **kwargs):
            mode = args[0] if args else kwargs.get("flags" if opener is raw else "mode", "r")
            if opener is raw:
                writing = mode & (os.O_CREAT | os.O_TRUNC | os.O_WRONLY | os.O_RDWR | os.O_APPEND)
            else:
                writing = any(c in mode for c in "wax+")
            if writing or str(path) in forbidden or (refuse_reads and str(path).startswith(tuple(map(str, paths)))):
                reject("open")()
            return opener(path, *args, **kwargs)
        return opened

    raw = os.open
    with ExitStack() as stack:
        for module in (builtins, io, os):
            stack.enter_context(patch.object(module, "open", checked(module.open)))
        for module, names in (
            (os, "chmod fchmod mkdir makedirs rename replace unlink remove rmdir link symlink truncate ftruncate"),
            (fcntl, "flock lockf"), (socket.socket, "connect connect_ex"),
            (api_client, "read_key_file read_ready_file read_ready_record"), (api_client.ApiClient, "open call"),
            (connect, "acknowledge_delivery"), (monitor, "status_line note_dir"),
            (monitor.WindowLock, "acquire"),
        ):
            for name in names.split():
                stack.enter_context(patch.object(module, name, reject(name)))
        if refuse_reads:
            for module, name in ((connect.window, "window_identity"), (window_record, "read_checked"),
                                 (monitor.doorbell_note, "read_note")):
                stack.enter_context(patch.object(module, name, reject(name)))
        yield
    if attempts or snapshot() != before:
        raise AssertionError(("unexpected doorbell access", attempts))


def doorbell_command(monitor, record, now=12000, flags=("--doorbell",)):
    import os
    from adapters import connect
    from relay_engine import adt_cli

    out, err = io.StringIO(), io.StringIO()
    env = {"ADT_HOST": record.host}
    if record.host == "codex":
        env.update(CODEX_THREAD_ID=THREAD, CODEX_SESSION_ID=HOST_SESSION)
        resolve = nullcontext()
    else:
        env.update(CLAUDE_CODE_SESSION_ID=HOST_SESSION)
        win = connect.window.Window("claude-code", record.window_key, None, None, None, "host-record")
        resolve = patch.object(connect.window, "window_identity", return_value=win)
    with (patch.dict(os.environ, env), resolve, patch.object(connect.time, "time_ns", return_value=now * 1_000_000),
          redirect_stdout(out), redirect_stderr(err), local_observation(monitor, record, refuse_reads=len(flags) > 1)):
        if record.host == "claude-code":
            os.environ.pop("CODEX_THREAD_ID", None)
        rc = adt_cli.main(["connect", *flags], groups=(connect.CONNECT_GROUP,))
    if len(flags) == 1 and rc != 2 and (rc != 0 or err.getvalue()):
        raise AssertionError((rc, err.getvalue()))
    return rc, out.getvalue().splitlines(), err.getvalue()


@contextmanager
def doorbell_home():
    import os
    from .test_relay_monitor import load_script

    with tempfile.TemporaryDirectory() as scratch:
        base = Path(scratch).resolve()
        home = base / "home"
        home.mkdir()
        with disposable_account(home), patch.dict(os.environ, TMPDIR=str(base)):
            yield load_script()


def absent_record():
    return window_record.WindowRecord(WINDOW, HOST, HOST_SESSION, "seat", "lane-b.implementer", "project",
                                      str(Path.home() / "private-key"), "A", 1,
                                      str(Path.home() / "private-ready"), True, 1000)


def doorbell_route_lines(route):
    """Kit imports this function alone. Each route dispatches the actual connect command."""
    from .test_relay_monitor import DoorbellOwner

    with doorbell_home() as monitor:
        if route == "not_connected":
            return doorbell_command(monitor, absent_record())[1]
        owner = DoorbellOwner(monitor)
        if route == "unknown_record":
            owner.write(replace(owner.a, host_session_id="departed", connected=False))
        elif route == "local_off":
            owner.run()
        elif route in ("engine_off", "unknown_off"):
            owner.run("refuse-first")
            if route == "unknown_off":
                owner.store.update(lambda note: note["exit"].update(reason="future-reason"))
        else:
            raise ValueError(route)
        return owner.lines()


PROJECT_HELP = (
    "PROJECT is the project name in your boot file or in your first message, not the project ID."
)
W1 = (
    "doorbell: no active follower confirmed in this window"
)
W2 = (
    "Notices for this chat are not confirmed. Do not start a monitor now. If this was your first "
    "check, wait 30 seconds, run adt connect --doorbell a second time and do what it prints. If "
    "this was your second check, tell the operator. Until an arrival line appears here, check with "
    "adt inbox lane-b.implementer@PROJECT and read each relay with adt read <relay_id>. PROJECT is "
    "the project name in your boot file or in your first message, not the project ID."
)
W3 = (
    "doorbell: not confirmed — the state of this window's follower cannot be read"
)
W4 = (
    "Call the monitor tool with action list. If it lists a running watch of relay-monitor.py follow "
    "--host codex --session stable-thread, the monitor runs. If it does not, or if the call fails, "
    "do not start a monitor now. If this was your first check, wait 30 seconds, run adt connect "
    "--doorbell a second time and do what it prints. If this was your second check, tell the "
    "operator and check with adt inbox lane-b.implementer@PROJECT. PROJECT is the project name in "
    "your boot file or in your first message, not the project ID."
)
W5 = (
    "If the list call fails, or if the list shows a watch that already runs this follower, start "
    "nothing, tell the operator and check with adt inbox lane-b.implementer@PROJECT. Otherwise "
    "start one monitor only. After the start, wait 20 seconds and run adt connect --doorbell to "
    "confirm. After this confirmation start nothing and do not run adt connect again now, whatever "
    "it prints. If it says armed and the monitor tool lists this watch, the monitor runs. In every "
    "other case tell the operator. The line \"relay-monitor: armed for lane-b.implementer\" does not "
    "appear again in the same session. Until an arrival line appears here, check with adt inbox "
    "lane-b.implementer@PROJECT when you begin each task and read each relay with adt read "
    "<relay_id>. PROJECT is the project name in your boot file or in your first message, not the "
    "project ID."
)
W6 = (
    "This line is only for a chat without the monitor tool. Make no call against that tool and "
    "start nothing. Tell the operator. Check with adt inbox lane-b.implementer@PROJECT and read "
    "each relay with adt read <relay_id>. PROJECT is the project name in your boot file or in your "
    "first message, not the project ID. Do not run adt connect again now. The next lines are only "
    "for a chat with the monitor tool."
)
ARMED = "doorbell: armed for lane-b.implementer (a follower reported in the last 10 s)"
START = codex_success().splitlines()[1]


def recovery_cases(host):
    from .test_relay_monitor import DoorbellOwner, HolderCases

    data = HolderCases()
    live = data.live
    other = dict(live, start_id=data.other)
    timed = dict(instance="a", pid=123, start_time=data.spaced)
    start = [W6, START, W5] if host == "codex" else [CLAUDE_HINT]
    heard = [ARMED, W6, W4] if host == "codex" else [ARMED]
    absent = [W1, *start]
    uncertain = [W3, W2]
    cases = [
        ("missing-stamp", None, {}, absent),
        ("zero bytes", b"", {}, absent),
        ("whitespace", b"  \n", {}, uncertain),
        ("unreadable", "unreadable", {}, uncertain),
        ("bad object", b'{"instance":', {}, uncertain),
        ("spaces", timed, {}, uncertain),
        ("leading zero", dict(live, start_id=data.padded), {}, uncertain),
        ("other instant", other, {}, absent),
        ("old", b"a", {}, heard),
        ("lost leader", b"a", dict(leader=None), uncertain),
        ("permission", live, dict(probe="eperm"), heard),
        ("permission reused", other, dict(probe="eperm"), absent),
        ("unknown pid", live, dict(probe="unknown"), uncertain),
        ("unknown with time", dict(timed, start_time=data.when), dict(probe="unknown"), heard),
        ("not started", live, dict(note="missing", probe="dead"), ["doorbell: not started in this window", *start]),
        ("live without note", live, dict(note="missing"), uncertain),
        ("unknown", live, dict(note="bad"), [UNKNOWN_LINE]),
        ("not connected", live, dict(connected=False), [NOT_CONNECTED_LINE]),
        ("starting", live, dict(leader=None, recent=False), ["doorbell: not heard for 11 s", W2]),
        ("not heard", live, dict(recent=False), ["doorbell: not heard for 11 s", W2]),
        ("live local", live, dict(exit_reason="terminated"), ["doorbell: not heard for 1 s", W2]),
        ("armed", live, {}, heard),
        ("local", live, dict(exit_reason="transport-failed", probe="dead"), ["doorbell: off (transport-failed)", *start]),
        ("engine", live, dict(exit_reason="replaced"), ["doorbell: off (replaced)" + RECONNECT]),
    ]
    for stamp in (dict(live, pid=2**100), dict(live, start_id="broken")):
        for recent in (False, True):
            cases.append((f"{stamp} recent={recent}", stamp, dict(recent=recent), uncertain))
    with doorbell_home() as monitor:
        owner = DoorbellOwner(monitor, host)
        for label, stamp, settings, expected in cases:
            probe = settings.pop("probe", "alive")
            note = settings.pop("note", "valid")
            owner.write(replace(owner.a, connected=settings.pop("connected", True)))
            data.write(owner, stamp, **settings)
            if note == "missing":
                owner.store.path.unlink()
            elif note == "bad":
                owner.store.path.write_bytes(b"invalid")
            with data.process(probe):
                actual = owner.lines()
            yield label, actual, expected


class DoorbellCommandTests(unittest.TestCase):
    def test_doorbell_lines(self):
        for host in ("codex", "claude-code"):
            for label, lines, expected in recovery_cases(host):
                with self.subTest(host=host, case=label):
                    self.assertEqual(lines, expected)

    def test_only_absent_states_print_a_start(self):
        for host in ("codex", "claude-code"):
            for label, lines, expected in recovery_cases(host):
                with self.subTest(host=host, case=label):
                    start = START if host == "codex" else CLAUDE_HINT
                    self.assertEqual(lines.count(start), int(start in expected), lines)
                    if host == "codex":
                        self.assertEqual(sum(line.count("action start") for line in lines), int(start in expected))

    def test_recovery_sequence_ends(self):
        printed = {label: lines for label, lines, _ in recovery_cases("codex")}

        def read(sequence, watches, tool):
            calls = []
            answers = iter(watches)
            started = False
            for number, label in enumerate(sequence, 1):
                lines = printed[label]
                calls.append("check")
                if started:
                    self.assertIn("After this confirmation start nothing", instructions)
                    self.assertIn("In every other case tell the operator.", instructions)
                    self.assertIn("adt inbox lane-b.implementer@PROJECT", instructions)
                    return calls
                self.assertGreaterEqual(len(lines), 2, lines)
                if not tool:
                    self.assertEqual(lines[1], W6)
                    self.assertIn("Tell the operator.", lines[1])
                    self.assertIn("adt inbox lane-b.implementer@PROJECT", lines[1])
                    return calls
                if lines[0] == ARMED or START in lines:
                    self.assertEqual(lines[1], W6)
                    self.assertIn("action list", lines[2])
                    calls.append("list")
                    watch = next(answers)
                    if START in lines:
                        instructions = lines[3]
                        self.assertEqual(instructions, W5)
                        if watch in ("failed", "listed"):
                            self.assertIn("start nothing, tell the operator and check with adt inbox", instructions)
                            return calls
                        self.assertIn("Otherwise start one monitor only.", instructions)
                        self.assertIn("wait 20 seconds and run adt connect --doorbell to confirm", instructions)
                        started = True
                        calls.append("start")
                        continue
                    self.assertEqual(lines[2], W4)
                    if watch == "listed":
                        return calls
                else:
                    self.assertEqual(lines[1], W2)
                guidance = lines[-1]
                if number == 1:
                    self.assertIn("wait 30 seconds, run adt connect --doorbell a second time", guidance)
                else:
                    self.assertIn("second check, tell the operator", guidance)
                    self.assertIn("adt inbox lane-b.implementer@PROJECT", guidance)
                    return calls
            self.fail(f"no end for {calls}")

        for sequence, watches, expected in (
            ("armed armed", "empty empty", "check list check list"),
            ("armed local missing-stamp", "empty empty", "check list check list start check"),
            ("whitespace local missing-stamp", "empty", "check check list start check"),
            ("whitespace whitespace", "", "check check"),
            ("local missing-stamp", "empty", "check list start check"),
            ("local whitespace", "empty", "check list start check"),
            ("local", "listed", "check list"),
            ("local", "failed", "check list"),
            ("armed armed", "failed failed", "check list check list"),
            ("armed", "absent", "check"),
            ("local", "absent", "check"),
        ):
            with self.subTest(sequence=sequence, watches=watches):
                calls = read(sequence.split(), watches.split(), watches != "absent")
                self.assertEqual(calls, expected.split())
                self.assertLessEqual(calls.count("check"), 3)
                self.assertLessEqual(calls.count("start"), 1)

    def test_inbox_commands_carry_a_project(self):
        import re
        from relay_engine import adt_cli

        parser = adt_cli._parser(())

        def commands(line):
            return re.findall(r"\badt inbox (?!and\b)([\w.@-]*\w)", line)

        def check(lines, count, helps):
            addresses = [arg for line in lines for arg in commands(line)]
            self.assertEqual(len(addresses), count, lines)
            for address in addresses:
                self.assertEqual(address, "lane-b.implementer@PROJECT")
                with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as refused:
                    parser.parse_args(["inbox", address])
                self.assertEqual(refused.exception.code, 2)
                valid = address.replace("@PROJECT", "@shop")
                self.assertEqual(parser.parse_args(["inbox", valid]).seat_address, valid)
            self.assertEqual(sum(line.count(PROJECT_HELP) for line in lines), helps, lines)

        for without in (False, True):
            with self.subTest(without_monitor_tool=without):
                fixture = ConnectTests()
                self.addCleanup(fixture.doCleanups)
                fixture.setUp()
                rc, out, err = fixture.run_connect(without_monitor_tool=without)
                self.assertEqual((rc, err), (0, ""))
                lines = out.splitlines()
                check(lines, 1 if without else 2, 1)
                self.assertEqual([len(commands(line)) for line in lines], [0, 1] if without else [0, 0, 1, 1])
                self.assertIn("adt read <relay_id>. " + PROJECT_HELP, lines[1 if without else 2])
        for host in ("codex", "claude-code"):
            for label, lines, expected in recovery_cases(host):
                with self.subTest(host=host, case=label):
                    counts = [len(commands(line)) for line in expected]
                    check(lines, sum(counts), sum(bool(n) for n in counts))
                    self.assertEqual(len(lines), len(expected))
                    for line, n in zip(lines, counts):
                        self.assertEqual(len(commands(line)), n)
                        self.assertEqual(line.count(PROJECT_HELP), int(bool(n)))

    def test_absent_window(self):
        with doorbell_home() as monitor:
            code, lines, error = doorbell_command(monitor, absent_record())
            if code == 2:
                self.assertIn("usage:", error)
                self.assertEqual(lines, [])
                self.fail("parent parser status 2 lacks not-connected output")
            self.assertEqual((code, lines, error), (0, [NOT_CONNECTED_LINE], ""))

    def test_refused_before_read(self):
        with doorbell_home() as monitor:
            record = absent_record()
            for extra in (("--switch",), ("--without-monitor-tool",), ("--key", record.key_path), ("--list",)):
                for args in (("--doorbell", *extra), (*extra, "--doorbell")):
                    code, lines, error = doorbell_command(monitor, record, flags=args)
                    self.assertEqual(lines, [])
                    if extra[0] in ("--list", "--key"):
                        self.assertEqual(code, 2)
                        self.assertIn("not allowed with argument", error)
                    else:
                        self.assertEqual((code, error.strip()), (1, f"adt connect: {extra[0]} requires --key"))

    def test_kit_routes(self):
        for route, expected in (
            ("not_connected", [NOT_CONNECTED_LINE]), ("unknown_record", [UNKNOWN_LINE]),
            ("engine_off", ["doorbell: off (replaced)" + RECONNECT]),
            ("unknown_off", ["doorbell: off (future-reason)" + RECONNECT]),
            ("local_off", ["doorbell: off (terminated)", W6, START, W5]),
        ):
            self.assertEqual(doorbell_route_lines(route), expected, route)

    def test_both_hosts(self):
        from .test_relay_monitor import DoorbellOwner
        for host, hints in (("codex", [W6, START, W5]), ("claude-code", [CLAUDE_HINT])):
            with doorbell_home() as monitor:
                owner = DoorbellOwner(monitor, host)
                self.assertEqual(owner.lines(), ["doorbell: not started in this window", *hints])
                owner.write(replace(owner.a, connected=False))
                self.assertEqual(owner.lines(), [NOT_CONNECTED_LINE])
                for change in (dict(host_session_id="foreign"),
                               dict(host="codex" if host != "codex" else "claude-code")):
                    owner.write(replace(owner.a, connected=False, **change))
                    self.assertEqual(owner.lines(), [UNKNOWN_LINE])
                owner.write(owner.a)

                def live():
                    self.assertEqual(owner.lines(21000), [ARMED, W6, W4] if host == "codex" else [ARMED])
                    self.assertEqual(owner.lines(21001), ["doorbell: not heard for 10 s", W2])

                owner.run(observe=live)
                self.assertEqual(owner.lines(), ["doorbell: off (terminated)", *hints])
                owner.run("refuse-first")
                self.assertEqual(owner.lines(), ["doorbell: off (replaced)" + RECONNECT])
                owner.store.update(lambda n: n["exit"].update(reason="future"))
                self.assertEqual(owner.lines(), ["doorbell: off (future)" + RECONNECT])
                owner.store.path.write_bytes(b"invalid")
                self.assertEqual(owner.lines(), [UNKNOWN_LINE])

    def test_access_traps_detect_caught_attempts(self):
        import fcntl
        import os
        import socket
        with doorbell_home() as monitor:
            record = absent_record()
            with self.assertRaisesRegex(AssertionError, "unexpected doorbell access"):
                with local_observation(monitor, record):
                    for op, args in ((open, (record.key_path,)), (os.open, (record.ready_path, os.O_RDONLY)),
                                     (io.open, ("absent", "wb")), (os.chmod, ()), (os.mkdir, ()), (os.replace, ()),
                                     (os.unlink, ()), (fcntl.flock, ()), (socket.socket.connect, ()),
                                     (api_client.ApiClient.open, ()), (api_client.read_key_file, ()),
                                     (monitor.status_line, ()), (api_client.ApiClient.call, ("delivery.claim",)),
                                     (api_client.ApiClient.call, ("delivery.acknowledge",))):
                        with self.assertRaises(AssertionError):
                            op(*args)

"""Exercise the new Planner prompt at the provisioning command and the private service."""

import contextlib
import io
import json
import os
import shlex
import sys
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

from relay_engine import api_client, provisioning_cli
from relay_engine.tests import test_provisioning_claim_cases as cases
import test_kit_iterm_seats as launch


class TestNewTeamClaim(unittest.TestCase):
    start = cases.ProvisioningClaimCases.start
    claim = cases.ProvisioningClaimCases.claim
    opened = cases.ProvisioningClaimCases.opened
    success = cases.ProvisioningClaimCases.success
    refuse = cases.ProvisioningClaimCases.refuse
    query = cases.ProvisioningClaimCases.query
    route = cases.ProvisioningClaimCases.route

    def test_borrowed_cases_are_not_collected(self):
        suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
        self.assertEqual([case.id() for group in suite for case in group], [
            f"{__name__}.TestNewTeamClaim.{name}" for name in (
                "test_borrowed_cases_are_not_collected", "test_command_prints_each_answer",
                "test_prompt_claim_on_the_service", "test_prompt_claim_request")])

    def words(self, team="child", parent="platform"):
        script = launch.load_script()
        plan = script.parse_new_teams(
            f"new teams in project project\nparent {parent}.orchestrator-planner@project\n"
            f"{team} adt-orchestrator:pair-planner\n")
        prompt = script.new_team_prompt(plan, plan.rows[0], "/fixture")
        command = prompt.split("Run this command once: `", 1)[1].split("`", 1)[0]
        words = shlex.split(command)
        self.assertEqual(words[:3], ["adt", "seat", "claim"])
        return words[3:]

    def command(self, words, answer):
        out, err = io.StringIO(), io.StringIO()
        client = Mock()
        if isinstance(answer, Exception):
            client.call.side_effect = answer
        else:
            client.call.return_value = answer
        with patch.dict(os.environ, ADT_READY_FILE="/fixture/ready"), \
                patch.object(api_client, "read_ready_file", return_value=object()) as read, \
                patch.object(api_client.ApiClient, "open", return_value=client) as opened, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                status = provisioning_cli.run_seat_claim(words)
            except SystemExit as exc:
                status = exc.code
        if status == 2:
            read.assert_not_called()
            opened.assert_not_called()
            return status, out.getvalue(), err.getvalue(), None
        read.assert_called_once_with("/fixture/ready")
        opened.assert_called_once_with(read.return_value)
        client.call.assert_called_once()
        client.close.assert_called_once_with()
        operation, request = client.call.call_args.args
        self.assertEqual(operation, "seat.claim")
        return status, out.getvalue(), err.getvalue(), request

    def request(self, team="child", parent="platform"):
        address = f"{team}.planner@project"
        answer = {"seat_address": address, "key_path": "/fixture/key"}
        status, out, err, request = self.command(self.words(team, parent), answer)
        self.assertEqual((status, out, err), (0, address + " /fixture/key\n", ""))
        key = request["key_id"]
        self.assertEqual(UUID(key).version, 7)
        self.assertEqual(request, dict(role="planner", project="project", team=team,
                                       parent=parent, only="new_team", key_id=key))
        return request

    def test_prompt_claim_request(self):
        self.assertNotEqual(self.request()["key_id"], self.request()["key_id"])

    def test_command_prints_each_answer(self):
        words = self.words()
        # Keep the expected reasons independent of the launcher's answer list.
        for reason, code, status in (
            ("team_exists", "E_API_CONFLICT", 1),
            ("seat_unknown", "E_API_NOT_FOUND", 1),
            ("project_held", "E_API_CONFLICT", 1),
            ("invalid_args", "E_API_PROTOCOL", 1),
            ("endpoint_not_selected", "local", 1),
            ("ready_file_invalid", "local", 1),
            ("ready_file_mismatch", "local", 1),
            ("not_performed", "endpoint", 1),
            ("endpoint_mismatch", "endpoint", 1),
            ("unknown", "endpoint", 1),
            ("handler_fault", "E_API_INTERNAL", 1),
            ("runtime_not_ready", "E_API_UNAVAILABLE", 75),
        ):
            with self.subTest(reason=reason):
                if code in ("local", "endpoint"):
                    error = api_client.LocalRefusal if code == "local" else api_client.EndpointUnavailable
                    answer = error(reason)
                    expected = {"local": reason}
                else:
                    cls = code.removeprefix("E_API_").lower()
                    answer = api_client.ApiErrorValue(code, cls, {"kind": reason}, "fixture")
                    expected = {"code": code, "class": cls, "cause": {"kind": reason}, "remedy": "fixture"}
                rc, out, err, _ = self.command(words, answer)
                self.assertEqual((rc, out), (status, ""))
                self.assertEqual(err, json.dumps(expected, sort_keys=True, separators=(",", ":")) + "\n")
        rc, out, err, request = self.command(words + ["--unknown-option"], None)
        self.assertEqual((rc, out, request), (2, "", None))
        self.assertEqual(err.splitlines()[-1], "adt seat claim: error: unrecognized arguments: --unknown-option")

    def test_prompt_claim_on_the_service(self):
        cases.ProvisioningClaimCases.setUp(self)
        self.start()
        request = self.request()
        self.opened(request, self.claim(request), cases.existing.fixture.PROJECT, "team")
        # Compare the ledger, key folder and catalogue, allowing only the unused key route.
        cases.existing._unchanged_refusal(self, self.request())
        cases.existing._unchanged_refusal(self, self.request("another", "absent"),
                                          "seat_unknown", "E_API_NOT_FOUND")

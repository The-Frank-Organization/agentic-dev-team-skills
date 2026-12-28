"""One seat command group, with exact local API arguments."""

from contextlib import redirect_stderr, redirect_stdout
import io
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch
from uuid import UUID

from relay_engine import api_client


class ProvisioningCliTests(unittest.TestCase):
    def test_claim_cli_new_team_request(self):
        from relay_engine import jcs, provisioning_cli

        key = '018bcfe5-6800-7000-8000-000000000001'
        args = ['planner', '--team', 'child', '--project', 'project', '--parent', 'platform',
                '--ready', '/unused']
        original = (b'{"key_id":"018bcfe5-6800-7000-8000-000000000001","parent":"platform",'
                    b'"project":"project","role":"planner","team":"child"}')
        for flags, expected in (([], original), (['--new-team'], original.replace(
                b'"parent"', b'"only":"new_team","parent"'))):
            with (self.subTest(flags=flags), patch.object(provisioning_cli, 'new_uuid7', return_value=key),
                  patch.object(api_client, 'read_ready_file', return_value=object()),
                  patch.object(api_client.ApiClient, 'open') as opened, redirect_stdout(io.StringIO())):
                client = opened.return_value
                client.call.return_value = {'seat_address': 'child.planner@project', 'key_path': '/unused'}
                self.assertEqual(provisioning_cli.run_seat_claim(args + flags), 0)
                client.call.assert_called_once()
                op, request = client.call.call_args.args
                self.assertEqual(op, 'seat.claim')
                self.assertEqual(jcs.jcs_encode(request), expected)
                client.close.assert_called_once_with()

    def test_claim_cli_new_team_needs_parent(self):
        from relay_engine.provisioning_cli import run_seat_claim

        stderr = io.StringIO()
        with (patch.object(api_client, 'read_ready_file') as ready,
              patch.object(api_client.ApiClient, 'open') as opened,
              redirect_stderr(stderr), self.assertRaises(SystemExit) as stopped):
            run_seat_claim(['planner', '--project', 'project', '--team', 'child', '--new-team'])
        self.assertEqual(stopped.exception.code, 2)
        ready.assert_not_called()
        opened.assert_not_called()
        message = stderr.getvalue().splitlines()[-1]
        self.assertIn('--parent', message)
        self.assertNotIn('unrecognized arguments', message)

    def test_one_seat_group(self):
        adt = Path(__file__).resolve().parents[2] / 'adt'
        result = subprocess.run([sys.executable, str(adt), 'seat', '--help'],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.count('usage: adt seat '), 1)
        self.assertIn('issue', result.stdout)

    def test_issue_uses_one_uuid7_and_never_prints_key_material(self):
        from relay_engine.provisioning_cli import run_seat_issue
        address = 'platform.reviewer@project'
        trace = []

        class Client:
            def call(self, op, args):
                trace.append((op, args))
                if op == 'session.resume':
                    return {'session_id': 'issuer-session'}
                return {'seat_address': address, 'key_path': '/private/key',
                        'boot_path': '/root with spaces/run.boot'}

            def close(self):
                trace.append(('closed', {}))

        env = {'ADT_KEY_FILE': '/private/input-key', 'ADT_SESSION_ID': 'issuer-session',
               'ADT_READY_FILE': '/private/ready'}
        stdout, stderr = io.StringIO(), io.StringIO()
        with (patch.dict(os.environ, env, clear=True),
              patch.object(api_client, 'read_key_file', return_value=api_client.SeatKey('id', 'redacted-secret')),
              patch.object(api_client, 'read_ready_file', return_value=object()),
              patch.object(api_client.ApiClient, 'open', return_value=Client()),
              redirect_stdout(stdout), redirect_stderr(stderr)):
            status = run_seat_issue([address, '--skill', 'adt-pair:pair-implementer', '--boot', 'relay'])
        self.assertEqual(status, 0, stderr.getvalue())
        self.assertEqual([operation for operation, _ in trace], ['session.resume', 'seat.issue', 'closed'])
        self.assertEqual(trace[0][1]['session_id'], 'issuer-session')
        request = trace[1][1].copy()
        key_id = request.pop('key_id')
        self.assertEqual(UUID(key_id).version, 7)
        self.assertEqual(str(UUID(key_id)), key_id)
        self.assertEqual(request, {'seat_address': address, 'skill': 'adt-pair:pair-implementer',
                                   'boot_relay_id': 'relay'})
        self.assertEqual(stdout.getvalue().splitlines(), [address + ' /root with spaces/run.boot'])
        self.assertNotIn('redacted-secret', stdout.getvalue() + stderr.getvalue())

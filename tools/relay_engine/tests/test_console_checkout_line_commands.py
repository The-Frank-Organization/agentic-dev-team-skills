"""Check the two commands the service supplies for the folders view."""
import re
import shlex
import unittest

from relay_engine import adt_cli, checkout_cli


class CheckoutLineCommands(unittest.TestCase):
    def test_both_commands_keep_the_page_store(self):
        root = '/Users/op/Other Store'
        line = checkout_cli.truncated_line({'checkouts': [], 'truncated': 'true'}, store_root=root)
        group = checkout_cli.checkout_group(self.fail, self.fail, confirm=self.fail, out=self.fail)
        parser = adt_cli._parser([group])
        commands = re.findall(r'`([^`]+)`', line)
        self.assertEqual(len(commands), 2)
        for command, action in zip(commands, ('status', 'unregister')):
            with self.subTest(action=action):
                program, *args = shlex.split(command)
                self.assertEqual(program, 'adt')
                parsed = parser.parse_args(args)
                self.assertEqual((parsed.command, parsed.checkout_action), ('checkout', action))
                self.assertEqual(parsed.store_root, root)

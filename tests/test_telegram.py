from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import unittest

spec = spec_from_file_location(
    "telegram_bridge", Path(__file__).resolve().parents[1] / "integrations" / "telegram.py"
)
telegram = module_from_spec(spec)
spec.loader.exec_module(telegram)


class TelegramTest(unittest.TestCase):
    def test_only_explicit_recent_commands_from_allowlisted_private_users(self):
        message = {"from": {"id": 10}, "chat": {"id": 10, "type": "private"},
                   "text": "/navi rollback 12 3", "date": 100}
        users = {"10": "configured"}
        self.assertEqual(telegram.command_from(message, users, 120),
                         (10, {"command": "rollback", "incident": 12, "generation": 3}))
        for edit in (
            {"from": {"id": 11}}, {"chat": {"id": 10, "type": "group"}}, {"text": "rollback"},
            {"date": 0}, {"forward_origin": {}},
        ):
            self.assertIsNone(telegram.command_from(message | edit, users, 120))
        self.assertIsNone(telegram.command_from(message, {}, 120))
        no_confirmation = message | {"text": "/navi rollback"}
        self.assertEqual(telegram.command_from(no_confirmation, users, 120), (10, {"command": "help"}))

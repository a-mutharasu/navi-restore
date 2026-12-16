import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from urllib.parse import urlencode

spec = importlib.util.spec_from_file_location(
    "navi_restore_console", Path(__file__).resolve().parents[1] / "console" / "server.py"
)
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

GOOD, BAD, OTHER = ("sha256:" + char * 64 for char in "abc")
TOKENS = {name: char * 43 for name, char in zip(("oncall", "viewer", "agent"), "ova")}


class FakeProbe:
    def __init__(self):
        self.healthy = True

    def open(self, request, *, timeout):
        body = io.BytesIO(b"checkout ok" if self.healthy else b"checkout failed")
        body.status = 200
        return body


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.config = dict(
            service="Checkout", probe_url="http://localhost/checkout-check",
            probe_expected="checkout ok", auto_rollback=True, failure_threshold=2,
            release_window=120, probe_interval=2, agent_token=TOKENS["agent"],
            users={name: dict(role=role, token=TOKENS[name])
                   for name, role in (("oncall", "operator"), ("viewer", "viewer"))},
        )
        self.db = Path(temporary.name) / "state.sqlite"
        self.control = server.ControlPlane(self.db, self.config)
        self.probe = FakeProbe()
        self.control.probe_client = self.probe
        self.control.poll_agent(GOOD, GOOD)
        self.control.probe()

    def fail(self, running=BAD):
        self.control.poll_agent(running, GOOD)
        self.probe.healthy = False
        self.control.probe()
        self.control.probe()

    def incident(self):
        return self.control.snapshot()["incident"]

    def request(self, route, role=None, fields=None, *, is_json=False):
        handler = object.__new__(server.Handler)
        handler.path = route
        handler.server = SimpleNamespace(control=self.control)
        handler.headers = {"Authorization": "Bearer " + TOKENS[role]} if role else {}
        payload = (json.dumps(fields) if is_json else urlencode(fields or {})).encode()
        if is_json:
            handler.headers["Content-Type"] = "application/json"
        handler.headers["Content-Length"] = str(len(payload))
        handler.rfile = io.BytesIO(payload)
        response = []
        handler.send = lambda *args: response.extend(args)
        (handler.do_POST if fields is not None else handler.do_GET)()
        return response

    def test_chat_uses_the_same_operator_policy(self):
        self.config["auto_rollback"] = False
        self.fail()

        def chat(role, command, **fields):
            status, body, _ = self.request(
                "/api/chat", role, dict(command=command, **fields), is_json=True
            )
            return status, json.loads(body)

        self.assertEqual(chat(None, "status")[0], 401)
        self.assertEqual(chat("agent", "status")[0], 401)
        self.assertEqual(chat("viewer", "takeover")[0], 403)
        self.assertEqual(chat("oncall", "shell")[0], 400)
        _, issue = chat("viewer", "incident")
        fields = dict(incident=issue["incident"], generation=issue["generation"])
        self.assertEqual(chat("oncall", "rollback", **fields)[0], 409)
        self.assertEqual(chat("oncall", "takeover")[0], 200)
        self.assertEqual(chat("oncall", "rollback", **(fields | {"generation": 1}))[0], 409)
        self.assertEqual(chat("oncall", "rollback", **fields)[0], 200)
        self.assertEqual(chat("oncall", "rollback", **fields)[0], 409)
        self.assertEqual(self.incident()["requested_by"], "oncall")

    def test_auto_rollback_is_claimed_once_and_recovery_is_verified(self):
        self.fail()
        self.assertEqual(self.incident()["action"], "queued")
        self.assertEqual(self.control.poll_agent(BAD, GOOD), f"1 {BAD} {GOOD}")
        replacement = server.ControlPlane(self.db, self.config)
        replacement.probe_client = self.probe
        self.assertEqual(replacement.poll_agent(BAD, GOOD), "")
        replacement.report(1, "applied")
        replacement.probe()
        self.assertTrue(self.incident()["open"])
        self.probe.healthy = True
        replacement.probe()
        self.assertTrue(self.incident()["open"], "agent has not observed the restored image yet")
        replacement.poll_agent(GOOD, GOOD)
        replacement.probe()
        self.assertFalse(self.incident()["open"])

    def test_remote_roles_and_takeover_cancel_queued_auto_rollback(self):
        self.fail()
        self.assertEqual(self.request("/api/status")[0], 401)
        self.assertEqual(self.request("/api/status", "agent")[0], 401)
        self.assertEqual(json.loads(self.request("/api/status", "viewer")[1])["role"], "viewer")
        self.assertEqual(self.request("/api/action", "viewer", {"action": "takeover"})[0], 403)
        self.assertEqual(self.request("/agent/poll", "oncall", {"running": BAD, "target": GOOD})[0], 401)
        self.assertEqual(self.request("/api/action", "oncall", {"action": "takeover"})[0], 200)
        self.assertEqual(self.control.poll_agent(BAD, GOOD), "")
        fields = {"action": "rollback", "incident": 1, "generation": 0}
        self.assertEqual(self.request("/api/action", "oncall", fields)[0], 409)
        fields["generation"] = self.control.snapshot()["generation"]
        self.assertEqual(self.request("/api/action", "oncall", fields)[0], 200)
        self.assertEqual(self.request("/agent/poll", "agent", {"running": BAD, "target": GOOD}), [200, f"1 {BAD} {GOOD}"])
        self.assertEqual(self.request("/api/action", "oncall", {"action": "takeover"})[0], 200)
        self.assertEqual(self.incident()["action"], "claimed")

    def test_release_change_while_queued_discards_rollback(self):
        self.fail()
        self.assertEqual(self.control.poll_agent(OTHER, GOOD), "")
        self.assertEqual(self.incident()["action"], "skipped")

    def test_agent_disconnect_cannot_cause_automatic_retry(self):
        self.fail()
        self.control.poll_agent(BAD, GOOD)
        with self.control.update() as (_, state):
            state["incident"]["deadline"] = 0
            state["last_seen"] = 0
        self.assertFalse(self.control.snapshot()["online"])
        self.assertEqual(self.incident()["action"], "unknown")
        self.assertEqual(self.control.poll_agent(BAD, GOOD), "")
        self.control.probe()
        self.assertEqual(self.incident()["action"], "unknown")

    def test_unrelated_failure_and_old_release_do_not_trigger_auto_rollback(self):
        self.fail(GOOD)
        self.assertEqual(self.incident()["action"], "available")
        self.control.poll_agent(BAD, GOOD)
        with self.control.update() as (_, state):
            state["release_at"] -= 121
        self.control.probe()
        self.control.probe()
        self.assertEqual(self.incident()["action"], "available")

    def test_repeat_failure_does_not_trigger_another_rollback_for_same_release(self):
        self.fail()
        self.probe.healthy = True
        self.control.probe()
        self.assertEqual(self.incident()["action"], "canceled")
        self.fail()
        self.assertEqual(self.incident()["action"], "available")


if __name__ == "__main__":
    unittest.main()

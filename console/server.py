"""Navi Restore's single-service control plane and external health monitor."""

import contextlib
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

RELEASE = re.compile(r"sha256:[0-9a-f]{64}\Z")
TOKEN = re.compile(r"[A-Za-z0-9_-]{32,128}\Z")
CHAT_READ = {"status", "incident", "help"}
CHAT_ACTIONS = {"takeover", "resume", "recheck", "rollback"}
AGENT_TIMEOUT = 15
CLAIM_TIMEOUT = 75
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Conflict(Exception):
    pass


def chat_reply(state, command, action_taken=False):
    incident = state["incident"]
    incident_id = incident["id"] if incident else None
    text = [
        f"{state['service']}: {state['check']}. Navi is {'online' if state['online'] else 'offline'}.",
        f"Incident #{incident_id}: {'open' if incident['open'] else 'closed'}. "
        f"Rollback: {incident['action']}." if incident else "No incident recorded.",
    ]
    if state["paused_by"]:
        text.append(f"Operator in control: {state['paused_by']}.")
    if command == "incident" and incident:
        text.extend((f"Running release: {state['running']}", f"Rollback target: {state['target']}"))
        if state["rollback_ready"]:
            text.append(f"Rollback confirmation: rollback {incident_id} {state['generation']}")
    if action_taken:
        text.insert(0, f"Accepted: {command}.")
    return dict(text="\n".join(text), incident=incident_id, generation=state["generation"])


class ControlPlane:
    def __init__(self, db, config):
        self.db = db
        self.config = config
        self.wake = threading.Event()
        self.probe_client = build_opener(ProxyHandler({}), NoRedirect())
        with self.transaction() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS state (
                    id INTEGER PRIMARY KEY CHECK (id = 1), value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY, at REAL NOT NULL, actor TEXT NOT NULL,
                    detail TEXT NOT NULL
                );
            """)
            connection.execute(
                "INSERT OR IGNORE INTO state VALUES (1, ?)",
                (json.dumps(dict(running="unknown", target="unknown", last_seen=0,
                                 generation=0, verified_target=None, release_at=0,
                                 failures=0, check="Waiting for first check", paused_by=None,
                                 incident=None, serial=0)),),
            )

    @contextlib.contextmanager
    def transaction(self):
        with contextlib.closing(sqlite3.connect(self.db)) as connection, connection:
            connection.row_factory = sqlite3.Row
            connection.execute("BEGIN IMMEDIATE")
            yield connection

    @contextlib.contextmanager
    def update(self):
        with self.transaction() as connection:
            state = json.loads(connection.execute("SELECT value FROM state WHERE id=1").fetchone()[0])
            yield connection, state
            connection.execute("UPDATE state SET value=? WHERE id=1", (json.dumps(state),))

    @staticmethod
    def event(connection, actor, detail):
        connection.execute(
            "INSERT INTO events (at, actor, detail) VALUES (?, ?, ?)",
            (time.time(), actor, detail),
        )

    def snapshot(self):
        with self.update() as (connection, state):
            self.expire_claim(connection, state)
            events = connection.execute(
                "SELECT at, actor, detail FROM events ORDER BY id DESC LIMIT 40"
            ).fetchall()
            return dict(state, service=self.config["service"], events=[dict(row) for row in events],
                        online=self.online(state), auto=self.config["auto_rollback"],
                        owner_active=self.config["users"].get(state["paused_by"], {}).get("role") == "operator",
                        rollback_ready=self.can_queue(state))

    @staticmethod
    def online(state):
        return time.time() - state["last_seen"] <= AGENT_TIMEOUT

    @staticmethod
    def expire_claim(connection, state):
        incident = state["incident"]
        if incident and incident["action"] == "claimed" and time.time() >= incident["deadline"]:
            incident["action"] = "unknown"
            ControlPlane.event(connection, "system", "Agent result overdue. Verify the release before intervening.")

    def can_queue(self, state):
        incident = state["incident"]
        return bool(incident and incident["open"] and incident["action"] == "available"
                    and self.online(state) and RELEASE.fullmatch(state["running"])
                    and RELEASE.fullmatch(state["target"]) and state["running"] != state["target"]
                    and state["target"] == state["verified_target"])

    def queue(self, connection, state, actor):
        if not self.can_queue(state):
            raise Conflict("Rollback requires an open incident, an online agent, and a verified target.")
        incident = state["incident"]
        incident.update(action="queued", expected=state["running"], target=state["target"],
                        requested_at=time.time(), requested_by=actor)
        state["release_at"] = 0
        self.event(connection, actor, "Rollback queued to the last verified release.")

    def operator(self, actor, action, incident_id=None, generation=None):
        with self.update() as (connection, state):
            self.expire_claim(connection, state)
            owner = state["paused_by"]
            if action == "takeover":
                owner_account = self.config["users"].get(owner, {})
                if owner and owner != actor and owner_account.get("role") == "operator":
                    raise Conflict(f"{owner} already has control.")
                if owner != actor:
                    state["paused_by"] = actor
                    incident = state["incident"]
                    if incident and incident["action"] == "queued" and incident["requested_by"] == "system":
                        incident["action"] = "available"
                    self.event(connection, actor, "Took control. New automatic rollbacks are paused.")
            elif action == "resume":
                if owner != actor:
                    raise Conflict("Only the operator who took control can resume automation.")
                state["paused_by"] = None
                self.event(connection, actor, "Returned control to the recovery policy.")
            elif action == "rollback":
                if owner != actor:
                    raise Conflict("Take control before requesting a rollback.")
                if (not state["incident"] or state["incident"]["id"] != incident_id
                        or state["generation"] != generation):
                    raise Conflict("The incident changed. Refresh and review the current incident.")
                self.queue(connection, state, actor)
            elif action == "recheck":
                self.event(connection, actor, "Requested a fresh external health check.")
            else:
                raise ValueError("Unknown action.")
        self.wake.set()

    def poll_agent(self, running, target):
        with self.update() as (connection, state):
            self.expire_claim(connection, state)
            previous = state["running"]
            previous_target = state["target"]
            incident = state["incident"]
            now = time.time()
            if running != previous or target != previous_target:
                state["generation"] += 1
                state["failures"] = 0
                if target != previous_target:
                    state["verified_target"] = None
                state["release_at"] = (
                    now if previous == target == state["verified_target"]
                    and RELEASE.fullmatch(running) and running != target else 0
                )
                self.event(connection, "agent", f"Observed release {running} and rollback target {target}.")
            state.update(running=running, target=target, last_seen=now)
            if not incident or incident["action"] != "queued":
                return ""
            if (running != incident["expected"] or target != incident["target"]
                    or now - incident["requested_at"] > AGENT_TIMEOUT):
                incident["action"] = "skipped"
                self.event(connection, "system", "Rollback skipped because release evidence changed or the request expired.")
                return ""
            incident.update(action="claimed", deadline=now + CLAIM_TIMEOUT)
            self.event(connection, "agent", "Claimed rollback. Waiting for the agent's result.")
            return f"{incident['id']} {running} {target}"

    def report(self, request_id, outcome):
        with self.update() as (connection, state):
            incident = state["incident"]
            if not incident or incident["id"] != request_id:
                return
            if incident["action"] == "claimed" or (
                incident["action"] == "unknown" and not incident.get("reported")
            ):
                incident.update(action=outcome, reported=True)
                self.event(connection, "agent", f"Rollback result: {outcome}.")
        self.wake.set()

    def probe(self):
        with self.update() as (_, state):
            generation = state["generation"]
        try:
            request = Request(self.config["probe_url"], headers={"User-Agent": "Navi-Restore/0.1"})
            with self.probe_client.open(request, timeout=3) as response:
                good = (response.status == 200 and
                        response.read(4097).strip() == self.config["probe_expected"].encode())
                detail = "External check passed" if good else "Unexpected external check response"
        except (URLError, OSError, ValueError):
            good, detail = False, "External check failed"
        with self.update() as (connection, state):
            self.expire_claim(connection, state)
            if generation != state["generation"]:
                return
            incident = state["incident"]
            state["check"] = detail
            if good:
                state["failures"] = 0
                if self.online(state) and RELEASE.fullmatch(state["target"]) and state["running"] == state["target"]:
                    state["verified_target"] = state["target"]
                if incident and incident["open"] and incident["action"] != "claimed":
                    if incident["action"] == "applied" and (
                        not self.online(state) or state["running"] != incident["target"]
                    ):
                        return
                    if incident["action"] == "queued":
                        incident["action"] = "canceled"
                    incident["open"] = False
                    self.event(connection, "monitor", "External check passed. Customer-facing recovery verified.")
                return
            state["failures"] += 1
            if state["failures"] < self.config["failure_threshold"]:
                return
            if not incident or not incident["open"]:
                state["serial"] += 1
                incident = dict(id=state["serial"], open=True, action="available")
                state["incident"] = incident
                self.event(connection, "monitor", f"Incident opened after {state['failures']} failing external checks.")
            age = time.time() - state["release_at"]
            if (self.config["auto_rollback"] and not state["paused_by"] and self.can_queue(state)
                    and 0 <= age <= self.config["release_window"]):
                self.queue(connection, state, "system")

    def monitor(self):
        while True:
            self.wake.clear()
            try:
                self.probe()
            except Exception as error:
                print(f"Monitor error: {type(error).__name__}", file=sys.stderr, flush=True)
            self.wake.wait(self.config["probe_interval"])


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(5)
        super().setup()

    def send(self, status, result=b"", content_type="text/plain; charset=utf-8"):
        if isinstance(result, str):
            result = result.encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(result)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(result)

    def identity(self, agent=False):
        supplied = self.headers.get("Authorization", "").removeprefix("Bearer ")
        if not TOKEN.fullmatch(supplied) or not self.headers.get("Authorization", "").startswith("Bearer "):
            return None
        config = self.server.control.config
        if agent:
            return ("agent", "agent") if hmac.compare_digest(supplied, config["agent_token"]) else None
        for name, account in config["users"].items():
            if hmac.compare_digest(supplied, account["token"]):
                return name, account["role"]
        return None

    def send_json(self, status, data):
        self.send(status, json.dumps(data), "application/json")

    def chat(self, person):
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if (self.headers.get("Content-Type", "").split(";", 1)[0] != "application/json"
                    or not 0 < size <= 512 or self.headers.get("Transfer-Encoding")):
                raise ValueError
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict) or not isinstance(body.get("command"), str):
                raise ValueError
            command = body["command"]
            if command not in CHAT_READ | CHAT_ACTIONS:
                raise ValueError
            keys = {"command", "incident", "generation"} if command == "rollback" else {"command"}
            if body.keys() != keys or any(type(body[key]) is not int or body[key] < 1
                                          for key in keys - {"command"}):
                raise ValueError
        except (ValueError, TimeoutError):
            self.send_json(400, {"text": "Invalid chat command. Use help for the command list."})
            return
        control = self.server.control
        if command in CHAT_ACTIONS:
            if person[1] != "operator":
                self.send_json(403, {"text": "Operator access required."})
                return
            try:
                control.operator(person[0], command, body.get("incident"), body.get("generation"))
            except Conflict as error:
                self.send_json(409, {"text": str(error)})
                return
        if command == "help":
            commands = "status, incident, help"
            if person[1] == "operator":
                commands += ", takeover, recheck, rollback <incident> <generation>, resume"
            self.send_json(200, {"text": "Navi commands: " + commands})
            return
        self.send_json(200, chat_reply(control.snapshot(), command, command in CHAT_ACTIONS))

    def do_GET(self):
        if self.path in STATIC:
            name, content_type = STATIC[self.path]
            self.send(200, Path(__file__).with_name(name).read_bytes(), content_type)
        elif self.path == "/api/status":
            person = self.identity()
            if not person:
                self.send(401, "Sign in with an access token.")
                return
            data = dict(self.server.control.snapshot(), user=person[0], role=person[1])
            self.send_json(200, data)
        else:
            self.send(404)

    def do_POST(self):
        route = self.path
        if route not in {"/agent/poll", "/agent/result", "/api/action", "/api/chat"}:
            self.send(404)
            return
        person = self.identity(agent=route.startswith("/agent/"))
        if not person:
            if route == "/api/chat":
                self.send_json(401, {"text": "Authentication required."})
            else:
                self.send(401, "Authentication required.")
            return
        if route == "/api/chat":
            self.chat(person)
            return
        if route == "/api/action" and person[1] != "operator":
            self.send(403, "Operator access required.")
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 512 or self.headers.get("Transfer-Encoding"):
                raise ValueError("Invalid request size.")
            fields = parse_qs(self.rfile.read(size).decode("ascii"), strict_parsing=True, max_num_fields=3)
            if any(len(values) != 1 for values in fields.values()):
                raise ValueError("Duplicate field.")
            control = self.server.control
            if route == "/agent/poll":
                running, target = fields["running"][0], fields["target"][0]
                if not all(value == "unknown" or RELEASE.fullmatch(value) for value in (running, target)):
                    raise ValueError("Invalid release ID.")
                self.send(200, control.poll_agent(running, target))
            elif route == "/agent/result":
                outcome = fields["outcome"][0]
                if outcome not in {"applied", "unknown", "skipped"}:
                    raise ValueError("Invalid rollback outcome.")
                control.report(int(fields["id"][0]), outcome)
                self.send(200)
            else:
                incident_id = int(fields["incident"][0]) if "incident" in fields else None
                generation = int(fields["generation"][0]) if "generation" in fields else None
                control.operator(person[0], fields["action"][0], incident_id, generation)
                self.send(200)
        except (KeyError, ValueError, TimeoutError):
            self.send(400, "Invalid request.")
        except Conflict as error:
            self.send(409, str(error))

    def log_request(self, code="-", size="-"):
        if isinstance(code, HTTPStatus):
            code = code.value
        if isinstance(code, int) and code >= 500:
            self.log_message("HTTP status %s", code)


def load_config(path):
    config = json.loads(Path(path).read_text())
    for name, default in (("auto_rollback", False), ("probe_interval", 5),
                          ("failure_threshold", 3), ("release_window", 1800)):
        config.setdefault(name, default)
    users = config["users"]
    if (not users or any(name in {"agent", "monitor", "system"} or
                        not re.fullmatch(r"[A-Za-z0-9_.@-]{1,80}", name)
                        or user["role"] not in {"viewer", "operator"}
                        for name, user in users.items())):
        raise ValueError("Configure named viewers and operators.")
    tokens = [config["agent_token"], *(user["token"] for user in users.values())]
    if not all(TOKEN.fullmatch(token) for token in tokens) or len(set(tokens)) != len(tokens):
        raise ValueError("Use a different random token of 32–128 URL-safe characters for each identity.")
    url = urlsplit(config["probe_url"])
    if (url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password
            or not 1 <= len(config["probe_expected"].encode()) <= 4096):
        raise ValueError("Configure a probe URL and expected response.")
    if (type(config["auto_rollback"]) is not bool or
            any(type(config[name]) is not int or config[name] <= 0
                for name in ("probe_interval", "failure_threshold", "release_window"))):
        raise ValueError("Invalid recovery policy.")
    return config


class Server(ThreadingHTTPServer):
    request_queue_size = 32

    def __init__(self, address, control):
        self.control = control
        self.slots = threading.BoundedSemaphore(16)
        super().__init__(address, Handler)

    def process_request(self, request, client_address):
        if self.slots.acquire(blocking=False):
            try:
                super().process_request(request, client_address)
            except BaseException:
                self.slots.release()
                raise
        else:
            self.shutdown_request(request)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument("--db", required=True)
    parser.add_argument("--port", type=int, default=8877)
    args = parser.parse_args()
    os.umask(0o077)
    control = ControlPlane(args.db, load_config(args.config))
    with Server(("127.0.0.1", args.port), control) as server:
        threading.Thread(target=control.monitor, daemon=True).start()
        print(f"Navi Restore console at http://127.0.0.1:{server.server_port}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()

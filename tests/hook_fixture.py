#!/usr/bin/env python3
"""Serve and roll back a file-backed demo release without Docker."""

from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import sys


def main():
    directory = Path(os.environ["SR_SMOKE_STATE"])
    active = directory / "active"
    known_good = directory / "known-good"
    action, *args = sys.argv[1:]

    def digest(path):
        return "sha256:" + sha256(path.read_bytes()).hexdigest()

    if action == "observe":
        print(digest(active))
    elif action == "target":
        print(digest(known_good))
    elif action == "rollback":
        expected, target = args
        if (digest(active), digest(known_good)) != (expected, target):
            return 3
        staging = directory / "restored"
        staging.write_bytes(known_good.read_bytes())
        staging.replace(active)
    elif action == "serve":
        class Checkout(BaseHTTPRequestHandler):
            def do_GET(self):
                outcome = b"ok" if self.path == "/health" else active.read_bytes()
                self.send_response(200 if outcome in (b"ok", b"checkout ok") else 500)
                self.send_header("Content-Length", str(len(outcome)))
                self.end_headers()
                self.wfile.write(outcome)

        ThreadingHTTPServer(("127.0.0.1", int(args[0])), Checkout).serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())

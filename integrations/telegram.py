"""Run a private Telegram bridge for Navi Restore."""

import argparse
import json
import os
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

COMMANDS = {"help", "status", "incident", "takeover", "recheck", "rollback", "resume"}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def command_from(message, known_users, now):
    sender = message.get("from", {}).get("id")
    chat = message.get("chat", {})
    text = message.get("text")
    if (chat.get("type") != "private" or sender != chat.get("id")
            or str(sender) not in known_users or "forward_origin" in message
            or not isinstance(text, str) or len(text) > 256
            or not 0 <= now - message.get("date", 0) <= 90):
        return None

    words = text.split()
    if not words or words[0] != "/navi":
        return None
    parts = words[1:] or ["help"]
    name = parts[0].lower()
    if name == "rollback" and len(parts) == 3 and all(
        re.fullmatch(r"[0-9]{1,18}", part) for part in parts[1:]
    ):
        return sender, dict(command=name, incident=int(parts[1]), generation=int(parts[2]))
    if name not in COMMANDS or name == "rollback" or len(parts) != 1:
        return sender, {"command": "help"}
    return sender, {"command": name}


def claim_offset(path, offset):
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(str(offset))
            handle.flush()
            os.fsync(handle.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


class Bridge:
    def __init__(self, config):
        self.bot = config["bot_token"]
        self.hub = config["hub_url"].rstrip("/")
        self.users = config["users"]
        if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", self.bot):
            raise ValueError("Set a valid Telegram bot token.")
        url = urlsplit(self.hub)
        loopback = url.scheme == "http" and url.hostname == "127.0.0.1"
        if (not url.hostname or (url.scheme != "https" and not loopback)
                or url.username or url.password or url.query or url.fragment):
            raise ValueError("Use an HTTPS hub URL or local loopback.")
        if not self.users or not all(
            re.fullmatch(r"[1-9][0-9]{0,19}", key) and re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token)
            for key, token in self.users.items()
        ):
            raise ValueError("Map Telegram numeric user IDs to individual Navi access tokens.")
        if len(set(self.users.values())) != len(self.users):
            raise ValueError("Use a separate Navi token for each Telegram user.")
        self.client = build_opener(NoRedirect())

    def post(self, url, data, timeout, token=None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        request = Request(url, json.dumps(data).encode(), headers)
        try:
            response = self.client.open(request, timeout=timeout)
        except HTTPError as error:
            if not token or error.code not in {400, 401, 403, 409}:
                error.close()
                raise
            response = error
        with response:
            return json.loads(response.read(256 * 1024))

    def telegram(self, method, body, timeout=10):
        result = self.post(f"https://api.telegram.org/bot{self.bot}/{method}", body, timeout)
        if not result.get("ok"):
            raise ValueError("Telegram API rejected the request.")
        return result["result"]

    def process(self, update):
        matched = command_from(update.get("message", {}), self.users, time.time())
        if matched is None:
            return
        sender, command = matched
        try:
            response = self.post(self.hub + "/api/chat", command, 8, self.users[str(sender)])
            text = response["text"]
        except (OSError, ValueError, KeyError):
            text = "Navi could not confirm the request. Check the current incident before retrying."
        self.telegram("sendMessage", {"chat_id": sender, "text": text})

    def run(self, offset_file):
        offset = int(offset_file.read_text()) if offset_file.exists() else 0
        while True:
            try:
                updates = self.telegram(
                    "getUpdates", {"offset": offset, "timeout": 25, "allowed_updates": ["message"]}, 35
                )
                for update in updates:
                    next_offset = update["update_id"] + 1
                    if next_offset <= offset:
                        continue
                    # Checkpoint before processing so a crash cannot replay an operator action.
                    claim_offset(offset_file, next_offset)
                    offset = next_offset
                    self.process(update)
            except (URLError, OSError, ValueError, KeyError) as error:
                print(f"Telegram bridge request failed ({type(error).__name__}).", file=sys.stderr, flush=True)
                time.sleep(5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--offset-file", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    Bridge(json.loads(args.config.read_text())).run(args.offset_file)


if __name__ == "__main__":
    main()

"""Generate separate agent, viewer, and operator credentials for the local demo."""

import argparse
import json
import os
from pathlib import Path
import secrets
import shlex

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--auto", action="store_true", help="Enable automatic rollback for the demo.")
args = parser.parse_args()

os.umask(0o077)
root = Path(__file__).resolve().parents[1]
directory = root / "var"
directory.mkdir(exist_ok=True, mode=0o700)
if any((directory / name).exists() for name in ("console.json", "agent.env", "console.sqlite3")):
    parser.error("Demo state exists in var/. Keep using it, or move var/ aside before initializing again.")

operator, viewer, agent = (secrets.token_urlsafe(32) for _ in range(3))
config = {
    "service": "Checkout demo",
    "probe_url": "http://127.0.0.1:8878/checkout-check",
    "probe_expected": "checkout ok",
    "agent_token": agent,
    "users": {
        "oncall": {"role": "operator", "token": operator},
        "observer": {"role": "viewer", "token": viewer},
    },
    "auto_rollback": args.auto,
    "probe_interval": 2,
    "failure_threshold": 2,
    "release_window": 120,
}
environment = {
    "SR_HUB": "http://127.0.0.1:8877",
    "SR_AGENT_TOKEN": agent,
    "SR_COMPOSE_FILE": str(root / "demo" / "compose.yaml"),
    "SR_PROJECT": "navi-restore-demo",
    "SR_SERVICE": "checkout",
    "SR_GOOD_IMAGE": "navi-restore-demo:good",
    "SR_LOCK_FILE": str(directory / "agent.lock"),
}

with (directory / "console.json").open("x") as output:
    json.dump(config, output, indent=2)
    output.write("\n")
with (directory / "agent.env").open("x") as output:
    output.writelines(f"export {key}={shlex.quote(value)}\n" for key, value in environment.items())
print("Demo files created in var/. The browser tokens are under users in var/console.json.")

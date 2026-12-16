"""Exercise recovery over HTTP with the real Navi Rust executable."""

import argparse
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def request(url, token=None, command=None):
    headers = {}
    if token:
        headers["Authorization"] = "Bearer " + token
    data = None
    if command is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(command).encode()
    try:
        response = urlopen(Request(url, data, headers), timeout=2)
    except HTTPError as error:
        response = error
    with response:
        return response.status, response.read()


def wait_for(read, ready, label, timeout=35):
    deadline = time.monotonic() + timeout
    value = None
    while time.monotonic() < deadline:
        try:
            value = read()
            if ready(value):
                return value
        except (URLError, TimeoutError):
            pass
        time.sleep(0.2)
    raise AssertionError(f"Timed out waiting for {label}: {value!r}")


@contextmanager
def process(args, env):
    with tempfile.TemporaryFile() as log:
        child = subprocess.Popen(args, cwd=ROOT, env=env, stdout=log, stderr=log)
        try:
            yield
        except BaseException:
            log.seek(0)
            print(log.read().decode(errors="replace"), file=sys.stderr)
            raise
        finally:
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


def docker_checkout(stack, env, project, port):
    compose_file = str(ROOT / "demo" / "compose.yaml")
    compose = ["docker", "compose", "-p", project, "-f", compose_file]

    def deploy(version):
        subprocess.run(
            [*compose, "up", "-d", "--no-deps", "--no-build", "--pull", "never", "checkout"],
            env=env | {"SR_IMAGE": f"{project}:{version}"}, check=True, timeout=40,
        )

    for version, delay in (("good", 0), ("bad", 9)):
        tag = f"{project}:{version}"
        subprocess.run(
            ["docker", "build", "--build-arg", f"FAIL_AFTER={delay}", "-t", tag, str(ROOT / "demo")],
            check=True, timeout=180,
        )
        stack.callback(subprocess.run, ["docker", "image", "rm", tag], check=False, timeout=20)
    env.update(SR_COMPOSE_FILE=compose_file, SR_PROJECT=project, SR_SERVICE="checkout",
               SR_GOOD_IMAGE=f"{project}:good", SR_DEMO_PORT=str(port), SR_DEMO_BIND="127.0.0.1")
    stack.callback(
        subprocess.run, [*compose, "down"], env=env | {"SR_IMAGE": f"{project}:good"},
        check=False, timeout=30,
    )
    deploy("good")
    return lambda: deploy("bad")


def hook_checkout(stack, env, directory, port):
    hook = directory / "checkout-hook"
    shutil.copyfile(ROOT / "tests" / "hook_fixture.py", hook)
    hook.chmod(0o700)
    known_good = directory / "known-good"
    active = directory / "active"
    known_good.write_bytes(b"checkout ok")
    active.write_bytes(known_good.read_bytes())
    env.update(SR_ADAPTER="hook", SR_HOOK=str(hook), SR_SMOKE_STATE=str(directory))
    stack.enter_context(process([str(hook), "serve", str(port)], env))

    def deploy():
        staged = directory / "bad"
        staged.write_bytes(b"checkout failed")
        staged.replace(active)

    return deploy


def recovery(adapter, executable):
    with tempfile.TemporaryDirectory() as temporary, ExitStack() as stack:
        directory = Path(temporary)
        app_port, hub_port = free_port(), free_port()
        while hub_port == app_port:
            hub_port = free_port()
        app = f"http://127.0.0.1:{app_port}"
        hub = f"http://127.0.0.1:{hub_port}"
        agent, oncall, viewer = (secrets.token_urlsafe(32) for _ in range(3))
        config = directory / "console.json"
        config.write_text(json.dumps({
            "service": "Checkout smoke test",
            "probe_url": app + "/checkout-check",
            "probe_expected": "checkout ok",
            "agent_token": agent,
            "users": {"oncall": {"role": "operator", "token": oncall},
                      "viewer": {"role": "viewer", "token": viewer}},
            "probe_interval": 1,
            "failure_threshold": 2,
            "auto_rollback": adapter == "hook",
        }))
        env = os.environ.copy()
        env.update(SR_ADAPTER=adapter, SR_HUB=hub, SR_AGENT_TOKEN=agent,
                   SR_LOCK_FILE=str(directory / "agent.lock"))
        project = "navi-smoke-" + secrets.token_hex(4)
        deploy_bad = (docker_checkout(stack, env, project, app_port) if adapter == "compose"
                      else hook_checkout(stack, env, directory, app_port))
        stack.enter_context(process(
            [sys.executable, "console/server.py", "--config", str(config), "--db",
             str(directory / "state.db"), "--port", str(hub_port)], os.environ,
        ))
        stack.enter_context(process([str(executable)], env))

        def status():
            code, body = request(hub + "/api/status", oncall)
            assert code == 200, (code, body)
            return json.loads(body)

        def chat(token, command, **fields):
            return request(hub + "/api/chat", token, dict(command=command, **fields))

        original = wait_for(status, lambda s: s["verified_target"], "verified good release")["target"]
        assert chat(viewer, "status")[0] == 200
        assert chat(viewer, "takeover")[0] == 403
        deploy_bad()
        failed = wait_for(status, lambda s: s["incident"] and s["running"] != original, "incident")
        assert request(app + "/health")[0] == 200
        if adapter == "compose":
            assert request(app + "/checkout-check")[0] == 500
            assert chat(oncall, "takeover")[0] == 200
            _, context = chat(oncall, "incident")
            incident = json.loads(context)
            fields = dict(incident=incident["incident"], generation=incident["generation"])
            assert chat(oncall, "rollback", **fields)[0] == 200
            assert chat(oncall, "rollback", **fields)[0] == 409

        final = wait_for(
            status, lambda s: not s["incident"]["open"] and s["incident"]["action"] == "applied",
            "rollback and externally verified recovery",
        )
        assert final["running"] == original
        assert request(app + "/checkout-check") == (200, b"checkout ok")
        if adapter == "compose":
            assert final["paused_by"] == "oncall"
        claims = [event for event in final["events"] if event["detail"].startswith("Claimed rollback.")]
        assert len(claims) == 1, claims
        print(f"{adapter}: real Navi process restored the verified release exactly once.", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("adapter", choices=("compose", "hook"))
    parser.add_argument("--agent", type=Path, default=ROOT / "target" / "debug" / "navi-restore")
    args = parser.parse_args()
    recovery(args.adapter, args.agent.resolve(strict=True))


if __name__ == "__main__":
    main()

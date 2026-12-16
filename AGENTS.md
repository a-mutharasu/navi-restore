# Navi Restore

Navi Restore monitors one service on a VM, verifies customer-facing recovery, and lets an authorized operator take control from a browser or connected chat. See [README.md](README.md) for the demo and [integration docs](docs/integrations.md) for Compose, custom hooks, and chat.

## Component boundaries

- The Rust agent [Navi](agent/src/main.rs) observes release IDs and restores verified targets through Compose or a locally configured hook. It polls the console over an outbound connection.
- [Python console](console/server.py) owns the external probe, recovery policy, authorization, and incident and audit state in SQLite.
- The [browser console](console/app.js) and [chat bridge](integrations/telegram.py) share server-side permission checks and the incident recovery policy.
- When changing the agent protocol, review both the Rust caller and Python handler. When changing incident or authorization behavior, update the relevant coverage in [tests/test_recovery.py](tests/test_recovery.py).

## Recovery behavior to preserve

- Operator review is the default. Automatic rollback is opt-in and relies on a recent release change, consecutive failed external checks, a live agent, and a verified target.
- Taking control cancels a queued automatic rollback and pauses new automated actions. An action already claimed may finish. Preserve the single claim and record an uncertain result if the agent disappears during execution.
- Use the customer-facing check to confirm recovery after the image changes. A successful Compose command alone is insufficient.
- Keep agent credentials separate from named human accounts. Viewers can read incidents and operators can take control. Keep generated tokens and databases under the ignored `var/` directory for local runs.

## Local checks

```sh
cargo fmt --check
cargo test --offline
cargo clippy --offline -- -D warnings
python3 -m unittest discover -s tests
node --check console/app.js
```

Build Navi and run `python3 tests/smoke.py hook` or `python3 tests/smoke.py compose` to verify the real Rust process. The Compose demo keeps `/health` green while `/checkout-check` fails on the bad release.

# Contributing to Navi Restore

Use the [checkout demo](README.md#try-the-demo) to reproduce recovery behavior on a local Compose project. The demo includes a release whose basic health endpoint stays green while checkout fails.

## Working on a change

- For fixes, describe what users observed, the conditions that triggered it, and any commands or checks that reproduced it. Remove access tokens and private infrastructure details from reports and logs.
- Keep the agent and console in sync when changing the polling protocol. The agent validates and applies a pinned Compose image. The console owns the authorization, recovery policy, and incident record. See [AGENTS.md](AGENTS.md) for the component map and recovery behavior.
- For recovery changes, verify both the action and the customer-facing check. Exercise duplicate claims or a lost result when the change affects retries. For console access changes, check both viewer and operator behavior at the API.

## Verification

Run the checks from the project root.

```sh
cargo fmt --check
cargo test --offline
cargo clippy --offline -- -D warnings
python3 -m unittest discover -s tests
node --check console/app.js
```

Include the checks you ran in the pull request. For a Compose smoke test, say whether the Rust agent performed the rollback or the test sent simulated agent messages.

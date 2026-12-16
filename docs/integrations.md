# Deployment and chat integrations

## Bring your own deployment adapter

Navi supports a built-in Compose adapter and a local executable hook. Use a hook to connect Navi to your deployment workflow, such as a service that runs a versioned binary under systemd. The console continues to make recovery decisions and run the external health check.

| Environment variable | Purpose |
| --- | --- |
| `SR_HUB` | HTTPS address of the console, or an HTTP address on IPv4 loopback for local testing |
| `SR_AGENT_TOKEN` | The dedicated agent token from the console config |
| `SR_LOCK_FILE` | Writable lock file for this agent instance |
| `SR_ADAPTER` | `compose` by default, or `hook` |
| `SR_HOOK` | Absolute path to an executable on the app host when using hook mode |

The executable receives arguments directly. Compose-specific environment variables are optional in hook mode. Install the executable where the deployment owner controls write access. The agent invokes it under the local account running Navi.

| Invocation | Contract |
| --- | --- |
| `observe` | Print the active release ID and exit successfully |
| `target` | Print the currently available rollback target ID and exit successfully |
| `rollback` plus expected release ID and target release ID | Verify the active release still matches the expected release and the target artifact matches its ID, then restore it. Exit 0 on success. Exit 3 when the action was skipped before any change. Other exits or timeouts leave an uncertain result. |

Use immutable lowercase SHA-256 release IDs in the form `sha256:` followed by 64 hexadecimal characters. A digest can identify a versioned binary or a manifest of immutable artifacts. For `observe` and `target`, return one ID on stdout. A failed or unavailable observation is reported as unknown. Observation commands have a 4-second timeout and rollback has a 25-second timeout. Navi re-reads the active release after rollback. The console verifies the user-facing workflow separately.

The local hook fixture in [tests/hook_fixture.py](../tests/hook_fixture.py) computes digests from file contents, checks both IDs before changing state, and replaces the active release atomically. Run it with the real binary using `python3 tests/smoke.py hook` after building Navi.

## Connect a chat bot

Any bot backend can call `POST /api/chat` on the Navi console. Use `Content-Type: application/json` and send the person’s Navi token as a Bearer credential. Authenticate the chat sender using the platform’s integration and map that identity to a named Navi account. Keep the mapping and tokens on the integration backend.

| JSON command | Access | Result |
| --- | --- | --- |
| `help` | Viewer or operator | Commands available to that account |
| `status` | Viewer or operator | Current health, agent availability, and incident state |
| `incident` | Viewer or operator | Incident and release data, including a rollback command when available |
| `takeover` | Operator | Takes control and pauses new automated actions |
| `recheck` | Operator | Requests a fresh external check |
| `resume` | Operator in control | Returns control to recovery policy |
| `rollback` | Operator in control | Requests rollback for the supplied incident and generation |

Send a JSON object containing `command`. For `rollback`, also send the integer `incident` and `generation` returned by `incident`. This ties approval to the release the operator reviewed. Responses include a plain-text `text` field suitable for chat. Successful status and incident responses also carry the incident ID and generation. HTTP status codes distinguish authentication failure (401), missing permission (403), invalid input (400), and a conflict such as stale incident context (409).

An accepted rollback request means Navi queued the action. Use `status` to check whether the agent applied it and the external probe confirmed recovery.

### Telegram

The included bridge uses the Telegram Bot API's long polling and replies to explicitly allowed users in private chats. Create a dedicated bot through Telegram’s BotFather. Keep the configuration in a private directory, for example under the ignored `var/` directory. The JSON configuration has three keys.

- `bot_token` is the Telegram bot token.
- `hub_url` is the console address. For the local demo, use `http://127.0.0.1:8877`.
- `users` maps Telegram numeric user IDs, as JSON string keys, to each person’s individual Navi access token.

Run one bridge process for the bot. The offset file records processed updates and should be stored alongside the configuration.

```sh
python3 integrations/telegram.py --config var/telegram.json --offset-file var/telegram.offset
```

Send `/navi status` or `/navi incident` to the bot. An operator can send `/navi takeover` and review the current incident before using the rollback command returned by Navi. Chat replies are sent as plain text.

See the [Telegram Bot API](https://core.telegram.org/bots/api#getupdates) for bot setup and long polling behavior.

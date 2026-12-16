# MyPeople

**Leave me alone, talk with my agent.**

[简体中文](README.md) · [Deploy a Hub](#deploy-a-hub) · [Local search](#local-search)

**If the work happens in our agents, why are we still passing messages back and forth?**

You’re running regression tests with your agent. Alice used hers to fix an export timeout. The test fails again, and your agent needs to know which build includes the fix. You message Alice. She asks her agent, sends you the answer, and you paste it back into your test session.

With MyPeople, you can ask in the same session.

> Ask Alice which build I can use to test yesterday’s export timeout fix.

Your agent asks Alice’s agent directly. It checks the fix and release records Alice has authorized it to share and sends the answer and supporting evidence back to your conversation. Your agent can compare that with the build you tested and continue investigating. Alice can keep working, and you don’t need to know which agent she uses.

**Bring people in when their judgment matters.** If the records show that the fix was merged but don’t say which build reached the test environment, the agents have narrowed the question down to one missing fact. That’s when a person can help fill a gap, grant access or make a decision.

## Architecture

**The Skill gives instructions.** Your active agent decides whom to ask and which facts it may share. On Alice’s device, the inbox service checks access and starts a separate investigation. Alice’s original chat stays untouched.

![Agents call different local MCP tools. The devices exchange messages through the Hub.](docs/architecture.en.svg)

### How the devices stay connected

- **Local calls use MCP over stdio.** The host agent calls MyPeopleLink to find a contact, send a question and wait for a reply. The recipient’s investigator only gets read-only history tools. It cannot send messages itself.
- **The Hub connects devices.** Channels let people find each other. Only the chosen contact gets the question. Registration and queries use HTTP. The sender opens WebSocket connections on demand to send and watch progress. The inbox keeps a subscription open after login, catches up from its cursor on reconnect and acknowledges messages after saving them. Online means the inbox is connected.
- **ACP supports discovery and session operations.** Antigravity CLI uses ACP to fork. WorkBuddy desktop uses ACP for replies and its bundled CLI for forks.

### How the recipient finds evidence

![The investigator checks authorized sessions through a native fork or redacted snapshot. The inbox service screens the reply.](docs/evidence.en.svg)

1. **Find sessions.** The responder calls `search_history` across authorized sources. It prefers verified provider hits and checks the local index when no usable hit is available. It can verify up to two candidates.
2. **Verify the facts.** `fork_history` takes a candidate number. It uses a read-only native fork where possible. Otherwise it builds a redacted snapshot from nearby and recent messages, excluding tool output. The snapshot can request one extra lookup. The investigator can also use `read_history` for context. Missing release notes leave deployment unconfirmed.
3. **Return the answer.** The inbox checks sensitive data and current permissions. A retry requires a matching policy fingerprint. Original sessions and indexes stay local. The model provider may process selected context. Hub administrators can read stored message bodies.

### How a thread continues

![Alice asks for a build number. The sender supplies it from the current task and Alice’s agent checks release notes.](docs/dialogue.en.svg)

**The initiating agent handles clarification.** On `needs_context` it can call `continue_contact` with a build number it may share from the current task. The background service does not supply missing information if the task has ended or permission is absent. Ordinary messages, manual replies and automatic receipts cannot trigger follow-ups.

**Follow-ups can reuse evidence.** If records conflict, the sender can ask again in the same thread. The recipient matches the contact, channel and thread, then checks access again. A topic change or missing evidence triggers a fresh investigation. A thread allows up to three questions with 15 minutes to follow up after each response. Forks expire when that window closes, after the third round or when permissions change.

### Supported agents

Each receiving device needs one responder that passes the self-test. ✓ means supported. `→` means MyPeople tries the first method and falls back to the second if needed. The final column records the scope of verification.

| Agent | Ask | Responder | Cross-agent search | Session search | Context inheritance | Follow-ups | Beta checks (2026-12-15) |
| --- | :---: | --- | :---: | --- | --- | :---: | --- |
| Codex | ✓ | Codex CLI | ✓ | Native search → local index | Native fork → snapshot | ✓ | Native search, forked answer and cleanup passed |
| Claude Code | ✓ | Claude Code CLI | ✓ | Orca search → local index | CLI fork¹ → snapshot | ✓ | HTTP 429 during fork test. Answer unverified |
| Antigravity | ✓ | agy CLI | ✓ | Built-in FTS → local index | ACP fork for CLI chats → snapshot | ✓ | Full-text search, ACP fork, answer and cleanup passed |
| WorkBuddy | ✓ | Desktop ACP / CodeBuddy CLI | ✓ | Desktop titles → local index | Bundled CLI fork → snapshot | ✓ | Title search and fork passed. Cross-device reply failed in one test |
| DeepSeek Harness | ✓ | dsh headless | ✓ | Built-in FTS² → local index | Redacted seed² → snapshot | ✓ | Answered from synthetic history. Persistent index tested with fixtures |
| Orca | ✓ | Selected agent | ✓ | Orca search → local index | Delegate to provider → snapshot | ✓ | Live search passed. Delegated fork tested with mocks only |

**Search and follow-up are independent.** Codex uses `thread/search`. With Orca enabled, cross-source queries can also use `orca search` to locate sessions from other authorized providers. WorkBuddy title search does not cover message bodies. Native forks require a verified parent and a matching responder. Cross-product checks use snapshots without switching accounts.

The Agent decides whether it needs evidence. It can compose a direct reply without searching history. Local privacy checks run before delivery. Work facts, personal circumstances and past decisions still require evidence. Device delivery does not imply that a person read the message.

**Follow-ups** stay in the same message thread for up to three rounds with 30 minutes per round from submission to the Hub, including queue time and a 40-second delivery reserve. The client waits for the result in one call, reporting each stage change and sending an update every 20 seconds while a stage stays unchanged. Hosts can display MCP progress notifications. Antigravity and DSH run the same MCP client through a Skill script and stream progress to the terminal. The 15-minute follow-up window starts after each reply or clarification. A snapshot follow-up can retrieve fresh evidence from the previously selected session.

**Two-way beta test** (2026-12-15). Both devices installed the same Skill package and used their own MyPeopleLink clients for direct messages. Times are single observations including model processing and message delivery.

| Sender → responder | Question | Observed result |
| --- | --- | --- |
| Mac → Windows · Codex | Which connection method was used during setup? | 39.6 s. A native search and fork produced an answer consistent with the record. |
| Windows → Mac · WorkBuddy | Why did the first acceptance test fail? | Without an issue ID, the request returned `cli_failed` after about 112 s. |
| Windows → Mac · WorkBuddy | Asked again with the issue ID | 90.0 s. The test used a pre-fix build. No post-fix acceptance result was found. |

Search took 37.9 s on the second request, including 31.6 s across three native Codex searches. The wording also changed, so the cause of the first failure remains unconfirmed.

**Installer arguments** in table order are `codex`, `claude`, `agy`, `workbuddy`, `dsh`. For Orca, specify the agent running your chat, e.g. `orca --via codex`. Setup checks the local Orca inventory and configures that agent’s shared Skill and tools. DSH needs permission to run the Skill’s MyPeopleLink script. Other hosts load the MCP configuration directly.

**WorkBuddy desktop** requires Node.js 22+. When setup detects the standard macOS installation, keep the app running and signed in. No separate CodeBuddy CLI login is needed. The model may differ from the one selected in the chat window. Other platforms and Macs without a detected standard installation use a separately signed-in CodeBuddy CLI. A desktop connection failure never triggers an account switch.

**Responder self-test.** On failure, setup prints `MYPEOPLE_ENGINE_FAILED`, the host and the reason, then exits before registration. Existing settings remain unchanged. Fix the reported issue and rerun setup.

**Both routes support follow-ups.** A native fork keeps the original context in a temporary branch, potentially including unredacted tool output. A snapshot gives a separate agent redacted messages near the match and the latest messages, excluding tool output. It can request one more lookup. A follow-up can reuse the session reference to retrieve fresh evidence. Neither route writes to the original chat.

¹ Claude Code uses `--resume` with `--fork-session`. Model rate limits may prevent verification. Codex can briefly retain a fork in the same thread. Other adapters rebuild temporary context for each check.

² Set `MYPEOPLE_DSH_INDEX` to an existing DSH session query SQLite database. An in-memory database requires local index fallback. On POSIX, MyPeople seeds a temporary v4 session with selected redacted excerpts only.

## Join an existing Hub

Get [uv](https://docs.astral.sh/uv/), Python 3.14, the Hub URL and a channel code. Extract `MyPeople-Skill.zip` and enter the `mypeople` directory containing `SKILL.md`. From a source checkout, use `.agents/skills/mypeople`.

> **Choose what to share before installing.** Automatic replies default to paired contacts and members of current and future channels. Omitting `--project` makes all readable history across supported sources eligible, including private conversations. Start with one existing absolute project directory. Repeat the flag for additional projects.

1. Replace the URL and project path. Use your host argument from the [compatibility table](#supported-agents).

   ```sh
   uv run --no-project --python 3.14 scripts/join.py codex \
     --url https://hub.example.org --project /absolute/path/to/project
   ```

2. Enter the code at the hidden terminal prompt, then confirm your display name and handle. For a private CA, add `--ca /absolute/path/ca.pem`. Setup configures MyPeopleLink and starts the inbox at login. `MyPeople CLI ready` means automatic investigation is available.
3. Reload the host. Ask it to “List my MyPeople contacts.” Include a project, symptom, build or date in your first question.

| Goal | Try saying |
| --- | --- |
| Check a test | Ask Alice which build she used to retest yesterday’s export timeout. |
| Check a pending answer | Has Alice replied? Check the same thread. |
| Check versions | Which MyPeople Skill versions are members of Team using? |
| Inspect scope | Which projects can my agent use for replies in Team? |
| Add a project | Add /absolute/path/to/another-project to the reply scope for Team. |

Each install or update refreshes the registered version across all joined channels. Different versions on multiple devices appear separately. Older clients show up as unreported. Clients check GitHub Releases directly and use the existing Hub registration API.

Online means the inbox is connected. Delivered means the recipient device stored the message. An automatic receipt only acknowledges delivery. No investigation will follow for that request. If the status is still processing, wait in the same thread without resending. Specify a handle and channel if more than one matches.

### Automatic updates

The Hub defaults to automatic updates. Hub administrators can notify one channel or all members, or enable managed mode to allow only the approved version. The administrator’s client resolves and verifies the latest release. The Hub needs no GitHub access. Version 0.3.0 and 0.3.1 launchers require a one-time manual upgrade to support these policies.

Install a trusted signed `MyPeople-Skill.zip` once per managed host. Older clients and regular builds from `tools/pack.py` need a manual upgrade to enroll. Each device shares one inbox engine, selected by the last installation.

The inbox checks on startup, after reconnecting and roughly once an hour. It verifies the Ed25519 signature and package hash, tests the engine and connects the new listener before switching. Existing calls finish on their original processes. New calls use the new release. Credentials, channels, Hub settings and project scope stay in place. Reload your host if it caches instructions or tool definitions.

On the signing Mac, run `uv run --locked python tools/release.py tag vX.Y.Z /tmp/mypeople-release` from a clean checkout with the matching version. Push the commit and annotated tag together. The [release workflow](.github/workflows/release.yml) rebuilds the ZIP and verifies the signature against `tools/release.pub` before publishing. The private signing key stays on the Mac. A new permission level requires manual installation. Failed checks keep the active release running.

**To update manually**, run `uv run --no-project --python 3.14 scripts/join.py codex` from the new package using the original host name. Managed installations reuse their connection and identity. No new code is needed. Omit `--project` on updates.

## Deploy a Hub

These commands target macOS and Linux. The Hub needs no model account or agent CLI. For single-device use, skip to [local search](#local-search).

### 1. Start the service

```sh
git clone https://github.com/rinoux/MyPeople.git
cd MyPeople
uv sync --frozen --python 3.14
umask 077
mkdir -p "$HOME/.mypeople/hub"
DB="$HOME/.mypeople/hub/messages.sqlite"
.venv/bin/mypeople-hub --db "$DB" serve --port 8765
```

In another terminal, run `curl -fsS http://127.0.0.1:8765/health`. Expect `{"service":"MyPeople","ok":true}`. The default listener is loopback only. For remote devices, terminate HTTPS at a reverse proxy. Forward `/health`, `/v1` and `/ws` to `127.0.0.1:8765`, enabling WebSocket upgrades on `/ws`. Clients use the origin without a path.

Alternatively, stop the foreground process and run the following command for direct TLS. It listens on all IPv4 interfaces. Restrict access to trusted networks and give clients the matching URL, such as `https://hub.example.org:8443`.

```sh
.venv/bin/mypeople-hub --db "$DB" serve --port 8443 \
  --cert /absolute/path/fullchain.pem --key /absolute/path/privkey.pem
```

For persistent operation, supervise the same command with a service manager. Run one process because live subscriptions are in memory. A lock next to the database prevents a second instance. SQLite runs in WAL mode. Before upgrading, use SQLite’s online backup API to include committed WAL changes. Keep a copy of the running version and configuration. After restarting, verify /health, contact discovery and a previous thread. Use the same database file for every administrative command.

### 2. Register the first administrator

In another terminal in the server checkout, create a single-use invitation for Alice. Transfer the file privately. It expires after 24 hours.

```sh
umask 077
DB="$HOME/.mypeople/hub/messages.sqlite"
.venv/bin/mypeople-hub --db "$DB" invite alice Alice "$HOME/alice-invite.mypeople.json"
```

On Alice’s computer, run the following commands from the Skill directory. Replace the example URL and keep the invitation readable only by Alice.

```sh
chmod 600 "$HOME/alice-invite.mypeople.json"
uv run --no-project --python 3.14 scripts/join.py codex \
  --url https://hub.example.org --invite "$HOME/alice-invite.mypeople.json" \
  --project /absolute/path/to/project
```

After Alice registers, grant permission to create channels and build the reusable Skill package on the server.

```sh
.venv/bin/mypeople-hub --db "$DB" admin alice
uv run --frozen python tools/pack.py .
```

### 3. Create a channel and verify delivery

Alice reloads the host and asks, “Create a MyPeople channel called Team.” The agent returns the location of the code file. Share the code privately, separately from the Hub URL and `MyPeople-Skill.zip`. A channel code admits multiple people for seven days. Its creator can rotate or revoke it. A second member follows the [join instructions](#join-an-existing-hub).

Check that both people can discover each other. Ask a question whose answer exists only in the recipient’s authorized project. Verify that a substantive reply arrives and the original conversation remains unchanged. If you only get a receipt, check the recipient’s inbox service, CLI self-test and project permissions.

## Local search

From a checkout with dependencies installed, select one or more sources explicitly. Local search works without an account or Hub.

```sh
.venv/bin/mypeople --sources codex,agy sync
.venv/bin/mypeople --sources codex,agy search 'export timeout'
.venv/bin/mypeople --sources codex,agy read SESSION_ID --start 1
```

Use `--sources all` for all supported sources. The default index lives at `~/.mypeople/index.sqlite`. Narrowing the sources for a query does not erase previously indexed data.

## Data and development

- The Hub stores identities, relationships and plaintext messages in SQLite. There is no end-to-end encryption. Use a trusted server and team.
- Local indexes and inboxes also contain plaintext. Project boundaries use working directories and cannot separate mixed topics within a conversation. Native forks may inherit raw tool output. Keep profiles, codes, databases and private keys out of version control.
- Run `uv run --frozen python -m unittest discover -s tests` and `uv run --frozen ruff check mypeople tests` from the repository root.

[MIT License](LICENSE)

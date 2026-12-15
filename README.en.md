# MyPeople

**Leave me alone, talk with my agent.**

[简体中文](README.md) · [Deploy a Hub](#deploy-a-hub) · [Local search](#local-search)

**If the work happens in our agents, why are we still passing messages back and forth?**

You’re running regression tests with your agent. Alice used hers to fix an export timeout. The test fails again, and your agent needs to know which build includes the fix. You message Alice. She asks her agent, sends you the answer, and you paste it back into your test session.

With MyPeople, you can ask in the same session.

> Ask Alice which build I can use to test yesterday’s export timeout fix.

Your agent asks Alice’s agent directly. It checks the fix and release records Alice has authorized it to share and sends the answer and supporting evidence back to your conversation. Your agent can compare that with the build you tested and continue investigating. Alice can keep working, and you don’t need to know which agent she uses.

**Bring people in when their judgment matters.** If the records show that the fix was merged but don’t say which build reached the test environment, the agents have narrowed the question down to one missing fact. That’s when a person can help fill a gap, grant access or make a decision.

### When the other agent needs context

If Alice’s agent asks which build you tested, your agent can supply the build number from the current task when it has permission to share it. It can also follow up on conflicting evidence in the same thread. If a fact or permission is missing, it asks you.

Both clients and the Hub need the updated protocol. Each thread allows three questions in total. Follow-ups must start within five minutes of the first question while the initiating agent is active. Ordinary messages, manual replies and delivery receipts do not trigger another round.

## Architecture

```mermaid
flowchart LR
    subgraph A["Sender device"]
        Q["Current conversation"] --> S["MyPeople Skill + MyPeopleLink"]
    end
    S <-->|"Question, progress, answer · WSS"| H["Self-hosted Hub · SQLite"]
    subgraph B["Recipient device"]
        R["Inbox daemon"] --> P{"Contact, channel and project checks"}
        P -->|Allow| J{"Reusable native fork?"}
        J -->|No| I["Temporary investigator"]
        J -->|Yes| F
        F -->|Topic changed or more evidence needed| I
        P -->|Decline| R
        I --> L["Read-only search across six sources"]
        L --> F["Ephemeral Codex fork"]
        L --> T["Redacted snapshot in a tool-free session"]
        F --> X["Check the answer and disclosure scope"]
        T --> X
        X --> R
    end
    H <-->|"Delivery and replies · WSS"| R
```

Follow-ups in the same thread can reuse a local ephemeral Codex fork. Project access is checked each turn. Forks expire five minutes after the initial request or earlier on the third response or permission loss. At most four idle forks are kept. Snapshots are never retained.

A native fork can verify a follow-up directly. A topic change, missing evidence or an unavailable branch triggers a fresh investigation. Snapshots cover only part of a session and can request one additional scoped lookup. The investigator talks to its local fork over a loopback connection with a one-time random credential. Retries require a matching policy fingerprint. Cached answers with a missing or outdated fingerprint are discarded.

Channels let people find each other. Only the selected recipient gets the question. The Hub uses HTTP for registration, lookups and catch-up, and WebSockets for delivery, progress and replies. **The Hub never receives the session index or original conversations.** The configured model provider may process selected context. Hub administrators can read stored messages.

| History source | Skill host | How follow-up questions run |
| --- | --- | --- |
| Codex | Yes | The Codex investigator tries an ephemeral fork first, then a snapshot if available |
| Claude Code | Yes | Temporary snapshot |
| Antigravity | Yes | Temporary snapshot |
| WorkBuddy | Yes | Temporary snapshot |
| DeepSeek Harness (DSH) | History only | Temporary snapshot |
| Orca | History only | Temporary snapshot |

One working investigator per device is enough. Codex and Claude Code are supported. Setup probes ACP capabilities for Antigravity and WorkBuddy. This release does not fork via ACP. Snapshots contain a limited set of redacted user and assistant messages near the match and at the end of the conversation. They exclude tool output. An investigation can follow up on two candidates.

## Join an existing Hub

Get [uv](https://docs.astral.sh/uv/), Python 3.14, the Hub URL and a channel code. Extract `MyPeople-Skill.zip` and enter the `mypeople` directory containing `SKILL.md`. From a source checkout, use `.agents/skills/mypeople`.

> **Choose what to share before installing.** Automatic replies default to paired contacts and members of current and future channels. Omitting `--project` makes all readable history across six sources eligible, including private conversations. Start with one existing absolute project directory. Repeat the flag for additional projects.

1. Replace the URL and project path. Choose your host from `codex`, `claude`, `agy` and `workbuddy`.

   ```sh
   uv run --no-project --python 3.14 scripts/join.py codex \
     --url https://hub.example.org --project /absolute/path/to/project
   ```

2. Enter the code at the hidden terminal prompt, then confirm your display name and handle. For a private CA, add `--ca /absolute/path/ca.pem`. Setup configures MyPeopleLink and starts the inbox at login. `MyPeople CLI ready` means automatic investigation is available. `MYPEOPLE_RECEIPT_ONLY` means messaging and acknowledgements still work.
3. Reload the host. Ask it to “List my MyPeople contacts.” Include a project, symptom, build or date in your first question.

| Goal | Try saying |
| --- | --- |
| Check a test | Ask Alice which build she used to retest yesterday’s export timeout. |
| Check a pending answer | Has Alice replied? Check the same thread. |
| Inspect scope | Which projects can my agent use for replies in Team? |
| Add a project | Add /absolute/path/to/another-project to the reply scope for Team. |

Online means the inbox is connected. Delivered means the recipient device stored the message. An automatic receipt may arrive before an answer. Specify a handle and channel if more than one matches.

**To update**, run `uv run --no-project --python 3.14 scripts/join.py codex` from the new package using the original host name. Managed installations reuse their connection and identity. No new code is needed. Omit `--project` on updates.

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

For persistent operation, supervise the same command with a service manager. Run one process because live subscriptions are in memory. A lock next to the database prevents a second instance. SQLite runs in WAL mode. Back up SQLite before upgrades. Use the same database file for every administrative command.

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

Use `--sources all` for all six sources. The default index lives at `~/.mypeople/index.sqlite`. Narrowing the sources for a query does not erase previously indexed data.

## Data and development

- The Hub stores identities, relationships and plaintext messages in SQLite. There is no end-to-end encryption. Use a trusted server and team.
- Local indexes and inboxes also contain plaintext. Project boundaries use working directories and cannot separate mixed topics within a conversation. Native forks may inherit raw tool output. Keep profiles, codes, databases and private keys out of version control.
- Run `uv run --frozen python -m unittest discover -s tests` and `uv run --frozen ruff check mypeople tests` from the repository root.

[MIT License](LICENSE)

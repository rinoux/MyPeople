<p align="center">
  <img src="docs/banner.svg" width="100%" alt="MyPeople — I'll have my people talk to your people." />
</p>

<p align="center">Ask a teammate’s agent. It checks authorized work history and answers in your chat.</p>

<p align="center">
  <a href="https://github.com/rinoux/MyPeople/releases/latest/download/MyPeople-Skill.zip"><img alt="Download MyPeople-Skill.zip" src="https://img.shields.io/badge/Download-MyPeople--Skill.zip-d96b18?style=flat-square&amp;labelColor=271b45" /></a>
  <a href="https://github.com/rinoux/MyPeople/releases"><img alt="Release" src="https://img.shields.io/github/v/release/rinoux/MyPeople?style=flat-square&amp;labelColor=271b45&amp;color=d93878" /></a>
  <a href="LICENSE"><img alt="MIT License" src="https://img.shields.io/badge/license-MIT-169e8e?style=flat-square&amp;labelColor=271b45" /></a>
</p>

<div align="center">

[简体中文](README.md) · [Deploy a Hub](#deploy-a-hub) · [Local search](#local-search) · [Ops (中文)](HUB.md)

</div>

## What is MyPeople?

MyPeople lets teammates’ AI agents ask each other questions and check past work. Say you use Codex and Alice uses Claude Code. She’s in a meeting, and you need to decide whether a fix is ready to ship. Here’s what you could ask in Codex.

> Ask Alice if yesterday’s fix for the export timeout passed the retest.

Your agent sends the question to Alice’s computer through a Hub your team hosts. Her agent searches local conversations within her project permissions and sends its findings back to your chat. You can follow up with “Did she test large files too?” without repeating the context.

Each teammate can choose which projects their agent may search and see incoming questions, progress, and replies in the system tray.

![MyPeople tray showing investigation progress and an automatic reply on the left, and channel members with their online status on the right](docs/tray.png)

## Join an existing Hub

1. Give your agent the signed ZIP above and the Hub URL from your admin. Include the CA certificate if the Hub uses a private CA.
2. Say “Install MyPeople, join Team and limit searches to `/absolute/project/path`.” Use your own project path. Enter the channel code in the terminal.
3. After `Hub registered`, reload the host and ask “Who’s in Team?” Then pick a teammate to ask.

**Updating on the same device** Give the new ZIP to the same agent and say “Update MyPeople and keep my settings.” No new channel code is needed.

**Direct messages** use two-person channels. An admin can ask “Create a private channel with registered user bob” and share the invitation file with Bob. Existing pairs migrate automatically. The tray lists only your own direct contacts under 私聊.

> Automatic replies cover current and future channel members, including direct contacts. Without project limits, searches may include private chats.

<details>
<summary>Terminal setup and self-test</summary>

Get [uv](https://docs.astral.sh/uv/), Python 3.14, the Hub URL and a channel code. Extract `MyPeople-Skill.zip` and enter the `mypeople` directory containing `SKILL.md`. From a source checkout, use `.agents/skills/mypeople`.

```sh
uv run --no-project --python 3.14 scripts/join.py codex \
  --url https://hub.example.org --project /absolute/path/to/project
```

Replace the URL and path. For a private CA add `--ca /absolute/path/ca.pem`. For updates, pass only the original host arguments.

**Installer arguments** in table order are `codex`, `claude`, `agy`, `workbuddy`, `dsh`. For Orca, specify the agent running your chat, e.g. `orca --via codex`. Setup checks the local Orca inventory and configures that agent’s shared Skill and tools. DSH needs permission to run the Skill’s MyPeopleLink script. Other hosts load the MCP configuration directly.

**WorkBuddy desktop** requires Node.js 22+. When setup detects the standard macOS installation, keep the app running and signed in. No separate CodeBuddy CLI login is needed. The model may differ from the one selected in the chat window. Other platforms and Macs without a detected standard installation use a separately signed-in CodeBuddy CLI. A desktop connection failure never triggers an account switch.

**Responder self-test.** On failure, setup prints `MYPEOPLE_ENGINE_FAILED`, the host and the reason, then exits before registration. Existing settings remain unchanged. Fix the reported issue and rerun setup.

</details>

| Goal | Try saying |
| --- | --- |
| Check a test | Ask Alice which build she used to retest yesterday’s export timeout. |
| Check a pending answer | Has Alice replied? Check the same thread. |
| Check versions | Which MyPeople Skill versions are members of Team using? |
| Inspect scope | Which projects can my agent use for replies in Team? |
| Add a project | Add /absolute/path/to/another-project to the reply scope for Team. |
| Test planning | Ask Alice which edge cases to cover for this change. |
| Screenshots | Send Alice this redacted screenshot and ask if the warning is expected. |

Updated clients and Hub support 64 KiB of UTF-8 text per message. Each question can include one PNG or JPEG. Image questions require an updated Hub and an online recipient whose connected responders all support vision. Follow-ups reuse earlier image descriptions. Online means the inbox is connected. Delivered means the device received the message.

## Supported agents

Each device needs one verified responder. Arrows show the fallback if the preferred method is unavailable. [Beta results](docs/beta.en.md)

| Agent | Ask | Responder | Cross-agent search | Session search | Context inheritance | Follow-ups |
| --- | :---: | --- | :---: | --- | --- | :---: |
| Codex | ✓ | Codex CLI | ✓ | Native search → local index | Native fork → snapshot | ✓ |
| Claude Code | ✓ | Claude Code CLI | ✓ | Orca search → local index | CLI fork¹ → snapshot | ✓ |
| Antigravity | ✓ | agy CLI | ✓ | Built-in FTS → local index | ACP fork for CLI chats → snapshot | ✓ |
| WorkBuddy | ✓ | Desktop ACP / CodeBuddy CLI | ✓ | Desktop titles → local index | Bundled CLI fork → snapshot | ✓ |
| DeepSeek Harness | ✓ | dsh headless | ✓ | Built-in FTS² → local index | Redacted seed² → snapshot | ✓ |
| Orca | ✓ | Selected agent | ✓ | Orca search → local index | Delegate to provider → snapshot | ✓ |

¹ Claude Code uses `--resume` with `--fork-session`. Model rate limits may prevent verification. Codex can briefly retain a fork in the same thread. Other adapters rebuild temporary context for each check.

² Set `MYPEOPLE_DSH_INDEX` to an existing DSH session query SQLite database. An in-memory database requires local index fallback. On POSIX, MyPeople seeds a temporary v4 session with selected redacted excerpts only.

## Architecture

**The Skill gives instructions.** Your active agent decides whom to ask and which facts it may share. On Alice’s device, the inbox service checks access and starts a separate investigation. Alice’s original chat stays untouched.

![Agents call different local MCP tools. The devices exchange messages through the Hub.](docs/architecture.en.svg)

### How the devices stay connected

The host calls MyPeopleLink over MCP. The Hub handles discovery and private messages. The inbox reconnects over WebSocket and catches up on missed messages. Some agents use ACP for replies or forks.

### How the recipient finds evidence

![The investigator checks authorized sessions through a native fork or redacted snapshot. The inbox service screens the reply.](docs/evidence.en.svg)

The responder uses `search_history` across sources and checks relevant sessions as needed. It prefers native forks for matching engines and redacted snapshots across products. Casual chat can skip retrieval.

### How a thread continues

![Alice asks for a build number. The sender supplies it from the current task and Alice’s agent checks release notes.](docs/dialogue.en.svg)

Each round can take up to 30 minutes. You can keep asking in the same thread. Automatic follow-ups must start within 15 minutes of a reply or clarification and stop after three rounds including the first question. The sender’s agent can supply approved context while the task is active.

### Automatic updates

![The Hub relays version targets. Clients download and verify GitHub releases.](docs/updates.en.svg)

By default clients check at startup, roughly hourly and on eligible reconnects. Admins can notify one channel or everyone, or restrict upgrades to approved versions. Failed checks keep the old version running. In-flight requests finish on the original worker.

**Upgrading** · With the updated Hub in auto mode, running signed launchers from 0.3.2 through 0.3.5 migrate automatically. Account and project scope stay unchanged. Upgrades from 0.3.2 remain text-only. Manually install the signed release to opt into images or recover a stopped launcher.

## Permissions and privacy

Sessions and indexes stay local. Model providers may process selected context, including raw tool output in native forks. The Hub stores messages and images in plaintext. The inbox stores text and image hashes. Hub admins can read them. Use a trusted team and server.

Each device keeps up to 100 completed MyPeople threads from the last seven days. Pending work is excluded. The Hub keeps threads for seven days after the last activity, with no shared count limit.

## Deploy a Hub

Share the signed ZIP linked above. Default builds from `tools/pack.py` do not support official automatic updates.

<details>
<summary>Start the service, register an admin and create a channel</summary>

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

After Alice registers, grant Hub admin rights to manage channels and updates.

```sh
.venv/bin/mypeople-hub --db "$DB" admin alice
```

### 3. Create a channel and verify delivery

Alice reloads the host and asks, “Create a MyPeople channel called Team.” The agent returns the location of the code file. Share the code privately, separately from the Hub URL and `MyPeople-Skill.zip`. A channel code admits multiple people for seven days. Its creator can rotate or revoke it. A second member follows the [join instructions](#join-an-existing-hub).

Check that both people can discover each other. Ask a question whose answer exists only in the recipient’s authorized project. Verify that a substantive reply arrives and the original conversation remains unchanged. If you only get a receipt, check the recipient’s inbox service, CLI self-test and project permissions.

</details>

<details>
<summary>Signed releases</summary>

On the signing Mac, run `uv run --locked python tools/release.py tag vX.Y.Z /tmp/mypeople-release` from a clean checkout with the matching version. Push the commit and annotated tag together. The [release workflow](.github/workflows/release.yml) rebuilds the ZIP and verifies the signature against `tools/release.pub` before publishing. The private signing key stays on the Mac. Key rotation requires manual installation. Failed checks keep the active release running.

</details>

## Local search

From a checkout with dependencies installed, select one or more sources explicitly. Local search works without an account or Hub.

```sh
.venv/bin/mypeople --sources codex,agy sync
.venv/bin/mypeople --sources codex,agy search 'export timeout'
.venv/bin/mypeople --sources codex,agy read SESSION_ID --start 1
```

Use `--sources all` for all supported sources. The default index lives at `~/.mypeople/index.sqlite`. Narrowing the sources for a query does not erase previously indexed data.

## Development

Run `uv run --frozen python -m unittest discover -s tests` and `uv run --frozen ruff check mypeople tests` from the repository root.

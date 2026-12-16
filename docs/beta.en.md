# Beta results

| Agent | Beta checks (2026-12-15) |
| --- | --- |
| Codex | Native search, forked answer and cleanup passed |
| Claude Code | HTTP 429 during fork test. Answer unverified |
| Antigravity | Full-text search, ACP fork, answer and cleanup passed |
| WorkBuddy | Title search and fork passed. Cross-device reply failed in one test |
| DeepSeek Harness | Answered from synthetic history. Persistent index tested with fixtures |
| Orca | Live search passed. Delegated fork tested with mocks only |

**Two-way beta test** (2026-12-15). Both devices installed the same Skill package and used their own MyPeopleLink clients for direct messages. Times are single observations including model processing and message delivery.

| Sender → responder | Question | Observed result |
| --- | --- | --- |
| Mac → Windows · Codex | Which connection method was used during setup? | 39.6 s. A native search and fork produced an answer consistent with the record. |
| Windows → Mac · WorkBuddy | Why did the first acceptance test fail? | Without an issue ID, the request returned `cli_failed` after about 112 s. |
| Windows → Mac · WorkBuddy | Asked again with the issue ID | 90.0 s. The test used a pre-fix build. No post-fix acceptance result was found. |

Search took 37.9 s on the second request, including 31.6 s across three native Codex searches. The wording also changed, so the cause of the first failure remains unconfirmed.

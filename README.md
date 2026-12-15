# MyPeople

**Leave me alone, talk with my agent.**

[English](README.en.md) · [部署 Hub](#部署-hub) · [本地检索](LOCAL.md) · [运维手册](HUB.md)

**工作都在 Agent 里，为什么还要人来回传话？**

你用 Agent 做回归测试，Alice 用她的 Agent 修复导出超时。复测又失败了，你的 Agent 需要知道哪个版本包含修复。于是你把问题发给 Alice，她转问自己的 Agent，再把答案发给你，你又把答案贴回测试会话。

用 MyPeople，你在当前会话里说一句就行。

> 问下 Alice，昨天修的导出超时，最早在哪个版本里能测？

你的 Agent 会直接向 Alice 的 Agent 提问。对方在 Alice 授权的项目历史里核对修复和发布记录，把结论和依据发回当前会话。你的 Agent 就能对照复测版本，继续排查。Alice 不用中断手头的工作，你也不用知道她用的是哪个 Agent。

**把需要判断的事留给人。** 如果记录只显示代码已合并，仍然无法确认测试环境部署了哪个版本，双方的 Agent 就有了一个明确的待确认项。需要补充信息、扩大授权或做决定时，再请人介入。

### 当对方需要补充信息

Alice 的 Agent 问「你复测的是哪个版本？」时，你的 Agent 可以从当前任务里找出已获准分享的版本号，在原线程补充。若双方记录有明确冲突，也可以追问核对。缺少信息或权限时才交给你。

双方需要新版客户端和 Hub。每个线程最多三轮，首问后五分钟内可以追问。提问方的 Agent 需要保持当前任务活跃。普通留言、人工回复和自动回执不会触发自动追问。

## 架构

```mermaid
flowchart LR
    subgraph A["提问者设备"]
        Q["当前对话"] --> S["MyPeople Skill + MyPeopleLink"]
    end
    S <-->|"问题、状态、答复 · WSS"| H["自建 Hub · SQLite"]
    subgraph B["接收者设备"]
        R["常驻收信进程"] --> P{"联系人、频道和项目授权"}
        P -->|允许| J{"本轮可复用原生分支？"}
        J -->|否| I["临时调查 Agent"]
        J -->|是| F
        F -->|证据不足或话题变化| I
        P -->|拒绝| R
        I --> L["只读检索六种历史来源"]
        L --> F["Codex 原生临时分支"]
        L --> T["脱敏消息快照 · 无工具临时会话"]
        F --> X["检查答案和披露范围"]
        T --> X
        X --> R
    end
    H <-->|"投递与回传 · WSS"| R
```

同线程追问可复用本机 Codex 临时分支，每轮复核项目权限。首问起 5 分钟后、第三轮结束或授权失效时释放。最多保留 4 个空闲分支，快照不保留。

原生分支可直接核验同一话题的追问。分支不可用、话题变化或证据不足时，调查器重新查找证据。快照只包含部分历史，可在同一授权会话内按需补查一次。调查器与本机分支通过带一次性随机凭据的回环连接通信。重试发送前会核对生成答复时的授权指纹，已变更或无法核对的缓存答复不会发出。

频道用于发现成员。问题只发给选中的联系人。Hub 通过 HTTP 处理注册、查询和断线补拉，通过 WebSocket 转发问题、进度与答案。**原会话和索引留在接收者设备上**。模型服务可能处理所选上下文，Hub 管理员能读取存储的消息正文。

| 历史来源 | 可安装 Skill | 接收者如何追问 |
| --- | --- | --- |
| Codex | 是 | Codex 调查器优先使用原生临时分支，失败时尝试快照 |
| Claude Code | 是 | 临时快照 |
| Antigravity | 是 | 临时快照 |
| WorkBuddy | 是 | 临时快照 |
| DeepSeek Harness（DSH） | 只读历史 | 临时快照 |
| Orca | 只读历史 | 临时快照 |

一台设备只需要一个通过自检的调查引擎，目前支持 Codex 或 Claude Code。安装时探测 AGY 和 WorkBuddy 的 ACP 能力，当前版本没有通过 ACP 分叉。快照只取命中附近及最近的用户和助手消息，不含工具输出。一次调查最多追问两个候选。

## 加入已有 Hub

准备好 [uv](https://docs.astral.sh/uv/)、Python 3.14、管理员提供的 Hub 地址和频道码。拿到 `MyPeople-Skill.zip` 后，解压并进入包含 `SKILL.md` 的 `mypeople` 目录。使用源码时进入 `.agents/skills/mypeople`。

> **安装前确认授权范围。** 默认向配对联系人和当前及未来频道成员自动回复。省略 `--project` 会搜索六个来源中所有可读的历史，包括私人记录。建议首次安装时指定已有项目的绝对路径，多个项目可重复传入该参数。

1. 把下面的域名和项目路径换成实际值。宿主可选 `codex`、`claude`、`agy`、`workbuddy`。

   ```sh
   uv run --no-project --python 3.14 scripts/join.py codex \
     --url https://hub.example.org --project /absolute/path/to/project
   ```

2. 在终端隐藏输入频道码，填写昵称并确认英文账号。私有 CA 需追加 `--ca /absolute/path/ca.pem`。安装器会配置 MyPeopleLink 和登录自启收信。看到 `MyPeople CLI ready` 表示自动调查可用。`MYPEOPLE_RECEIPT_ONLY` 表示只能收发和回执。
3. 重载宿主，在对话里说「列出 MyPeople 联系人」，然后试试下面的问法。给出项目、现象、版本或时间中的一两项，通常就够了。

| 你想做什么 | 在 Agent 里说 |
| --- | --- |
| 核对验收 | 问下 Alice，昨天导出超时的修复，复测用的哪个版本？ |
| 查看后续 | 刚才问 Alice 的事有结果了吗？查原线程。 |
| 查看权限 | 查看工作频道的自动答复项目范围。 |
| 追加项目 | 给工作频道的答复范围加上 /absolute/path/to/another-project。 |

在线表示收信进程已连接。已送达表示对方设备已收件。收到自动回执时，调查可能还没有完成。若同名联系人或共同频道有多个，请给出账号和频道。

**更新**时进入新版包的同一目录，运行 `uv run --no-project --python 3.14 scripts/join.py codex`，使用原宿主名称。已由安装器管理的配置会复用连接和身份，无需再输入频道码。更新时不要重复传入 `--project`。

## 部署 Hub

以下命令以 macOS 或 Linux 为例。Hub 不需要模型账号或 Agent CLI。只想检索本机历史可直接看[本地模式](LOCAL.md)。

### 1. 启动服务

```sh
git clone https://github.com/rinoux/MyPeople.git
cd MyPeople
uv sync --frozen --python 3.14
umask 077
mkdir -p "$HOME/.mypeople/hub"
DB="$HOME/.mypeople/hub/messages.sqlite"
.venv/bin/mypeople-hub --db "$DB" serve --port 8765
```

另开终端执行 `curl -fsS http://127.0.0.1:8765/health`，预期返回 `{"service":"MyPeople","ok":true}`。默认只监听本机。跨设备部署时，在反向代理上配置 HTTPS，转发 `/health`、`/v1` 和支持 WebSocket 升级的 `/ws` 到 `127.0.0.1:8765`。客户端填写根地址，不附加路径。

也可以停掉上面的前台进程，直接使用 TLS。以下命令监听所有 IPv4 接口，只向可信网络开放端口。客户端地址相应改为 `https://hub.example.org:8443`。

```sh
.venv/bin/mypeople-hub --db "$DB" serve --port 8443 \
  --cert /absolute/path/fullchain.pem --key /absolute/path/privkey.pem
```

长期运行请用系统服务管理器托管同一条启动命令。保持单进程，在线订阅保存在进程内。服务通过同库文件锁拒绝第二个实例，SQLite 使用 WAL。升级前备份 SQLite 数据库，所有管理命令使用同一个数据库文件。

### 2. 注册首位管理员

在服务端另一个终端进入仓库，为 Alice 创建一次性邀请。通过可信渠道交付邀请文件，24 小时内有效。

```sh
umask 077
DB="$HOME/.mypeople/hub/messages.sqlite"
.venv/bin/mypeople-hub --db "$DB" invite alice Alice "$HOME/alice-invite.mypeople.json"
```

Alice 在自己电脑上的 Skill 目录运行以下命令。使用实际 Hub 地址，确保邀请文件仅本人可读。

```sh
chmod 600 "$HOME/alice-invite.mypeople.json"
uv run --no-project --python 3.14 scripts/join.py codex \
  --url https://hub.example.org --invite "$HOME/alice-invite.mypeople.json" \
  --project /absolute/path/to/project
```

确认 Alice 已注册后，在服务端执行以下命令授予建频道权限并生成通用安装包。

```sh
.venv/bin/mypeople-hub --db "$DB" admin alice
uv run --frozen python tools/pack.py .
```

### 3. 创建频道并验收

Alice 重载宿主后说「用 MyPeople 创建工作频道」。Agent 返回共享码文件的位置。私下交付频道码，另发 Hub 地址和 `MyPeople-Skill.zip`。共享码七天内可多人使用，创建者可轮换或撤销。第二位成员按[加入步骤](#加入已有-hub)安装。

确认两人互相可见，再提一个只有接收者授权项目里有答案的问题。检查是否收到实际结论，以及原会话是否保持不变。若只有回执，请在接收端检查登录收信进程、CLI 自检和项目范围。

## 数据与开发

- Hub 使用 SQLite 存储身份、关系和明文消息。没有端到端加密。只在信任的团队和服务器上使用。
- 本机索引和收件箱也含明文。项目限制按工作目录判断，无法拆分同一会话里的混合话题。原生分支可能继承未脱敏的工具结果。不要提交个人配置、邀请码、数据库或私钥。
- 在仓库根目录运行 `uv run --frozen python -m unittest discover -s tests` 和 `uv run --frozen ruff check mypeople tests`。

[MIT License](LICENSE)

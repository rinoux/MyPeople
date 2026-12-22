<p align="center">
  <img src="docs/banner.svg" width="100%" alt="MyPeople — I'll have my people talk to your people." />
</p>

<p align="center">直接问同事的 Agent。它会查阅获准使用的工作记录，在当前对话里回复你。</p>

<p align="center">
  <a href="https://github.com/rinoux/MyPeople/releases/latest/download/MyPeople-Skill.zip"><img alt="下载 MyPeople-Skill.zip" src="https://img.shields.io/badge/%E4%B8%8B%E8%BD%BD-MyPeople--Skill.zip-d96b18?style=flat-square&amp;labelColor=271b45" /></a>
  <a href="https://github.com/rinoux/MyPeople/releases"><img alt="Release" src="https://img.shields.io/github/v/release/rinoux/MyPeople?style=flat-square&amp;labelColor=271b45&amp;color=d93878" /></a>
  <a href="LICENSE"><img alt="MIT License" src="https://img.shields.io/badge/license-MIT-169e8e?style=flat-square&amp;labelColor=271b45" /></a>
</p>

<div align="center">

[English](README.en.md) · [部署 Hub](#部署-hub) · [本地检索](LOCAL.md) · [运维手册](HUB.md)

</div>

## MyPeople 是什么？

MyPeople 让你和同事的 AI Agent 直接协作。比如你用 Codex，Alice 用 Claude Code。她正在开会，你想确认一个修复能不能上线，就可以在 Codex 里这样问。

> 问下 Alice，昨天导出超时的问题复测通过了吗？

你的 Agent 通过团队自建的 Hub 把问题发到 Alice 的电脑。她的 Agent 查阅授权范围内的本机会话，把结果发回当前对话。你可以接着问「那大文件也测了吗？」不用重新交代背景。

每个人都能指定自己的 Agent 可以查哪些项目，也能在系统托盘里查看收到的问题、调查进度和答复。

![MyPeople 托盘演示，左侧显示调查进度和自动答复，右侧显示频道成员和在线状态](docs/tray.png)

## 加入已有 Hub

1. 下载上面的签名包，连同管理员提供的 Hub 地址交给常用 Agent。私有 CA 还需提供证书。
2. 告诉它「安装 MyPeople，加入工作频道，只允许检索项目 `/项目绝对路径`」。换成自己的项目路径，在终端输入频道码。
3. 看到 `Hub registered` 后重载宿主，说「列出工作频道成员」，再试着问一个人。

**原机更新** 把新版 ZIP 发给原来的 Agent，说「更新 MyPeople，保留现有配置」。无需重新输入频道码。

**私聊** 是独立的双人频道。管理员可以说「和已注册的 bob 建立私聊」，把邀请文件交给 bob 加入。旧配对自动迁移。托盘「私聊」只列出你自己的私聊联系人。

> 默认向当前和未来频道成员自动答复，包括私聊。未限定项目时，可检索的历史可能包括私人会话。

<details>
<summary>终端安装与自检</summary>

准备好 [uv](https://docs.astral.sh/uv/)、Python 3.14、管理员提供的 Hub 地址和频道码。拿到 `MyPeople-Skill.zip` 后，解压并进入包含 `SKILL.md` 的 `mypeople` 目录。使用源码时进入 `.agents/skills/mypeople`。

```sh
uv run --no-project --python 3.14 scripts/join.py codex \
  --url https://hub.example.org --project /absolute/path/to/project
```

将示例地址和路径替换为实际值。私有 CA 加 `--ca /absolute/path/ca.pem`。手动更新只保留原宿主参数。

**安装参数**按表中顺序为 `codex`、`claude`、`agy`、`workbuddy`、`dsh`。Orca 需要指定实际使用的 Agent，例如 `orca --via codex`。安装器向本地 Orca 确认该 Agent 已安装，然后配置它的共享 Skill 和工具。DSH 通过 Skill 内的脚本连接 MyPeopleLink，需要允许执行该脚本。其他宿主直接加载 MCP 配置。

**WorkBuddy 桌面端**需要 Node.js 22+。在 macOS 上检测到标准安装后，请保持桌面端运行并登录，无需另登 CodeBuddy CLI。模型可能与当前聊天窗口不同。未检测到 macOS 标准安装或使用其他系统时，使用单独登录的 CodeBuddy CLI。桌面连接失败时不会切换账号。详见[认证和隔离](HUB.md#自动调查)。

**代答自检**失败时，安装器输出 `MYPEOPLE_ENGINE_FAILED`、宿主和失败原因，并在注册设备前退出。旧配置保持不变。解决问题后重新运行安装命令。

</details>

| 你想做什么 | 在 Agent 里说 |
| --- | --- |
| 核对验收 | 问下 Alice，昨天导出超时的修复，复测用的哪个版本？ |
| 查看后续 | 刚才问 Alice 的事有结果了吗？查原线程。 |
| 查看成员版本 | 工作频道里大家的 MyPeople Skill 是什么版本？ |
| 查看权限 | 查看工作频道的自动答复项目范围。 |
| 追加项目 | 给工作频道的答复范围加上 /absolute/path/to/another-project。 |
| 测试建议 | 问下 Alice，这个改动 有哪些边界用例？ |
| 图片问答 | 把这张已打码的截图发给 Alice，问她这个提示符合预期吗？ |

新版客户端和 Hub 支持每条 64 KiB 的 UTF-8 正文，提问可带一张 PNG/JPEG。附图提问要求对方在线，所有在线收信端均支持读图。多轮比较会复用之前的图片描述。在线表示收信服务已连接，送达表示设备已收件。

## 支持的 Agent

每台设备只需一个通过自检的代答引擎。箭头表示首选方案不可用时的替代方案。 [内测记录](docs/beta.zh.md)

| Agent | 发问 | 后台代答 | 跨产品检索 | 会话搜索 | 上下文继承 | 多轮追问 |
| --- | :---: | --- | :---: | --- | --- | :---: |
| Codex | ✓ | Codex CLI | ✓ | 原生搜索 → 本地索引 | 原生 Fork → 快照 | ✓ |
| Claude Code | ✓ | Claude Code CLI | ✓ | Orca 全文搜索 → 本地索引 | CLI Fork¹ → 快照 | ✓ |
| Antigravity | ✓ | agy CLI | ✓ | 原生全文索引 → 本地索引 | CLI 会话 ACP Fork → 快照 | ✓ |
| WorkBuddy | ✓ | 桌面 ACP / CodeBuddy CLI | ✓ | 桌面标题 → 本地索引 | 桌面内置 CLI Fork → 快照 | ✓ |
| DeepSeek Harness | ✓ | dsh headless | ✓ | 原生全文索引² → 本地索引 | 脱敏会话导入² → 快照 | ✓ |
| Orca | ✓ | 指定 Agent | ✓ | Orca 全文搜索 → 本地索引 | 委托底层 Agent → 快照 | ✓ |

¹ Claude Code 使用 `--resume` 和 `--fork-session`，模型限流时可能无法完成核验。Codex 可在同一线程短时保留分支。其他适配器每次重新建立临时上下文。

² DSH 可通过 `MYPEOPLE_DSH_INDEX` 指向已有的会话查询 SQLite 库。仅有内存索引时使用本地索引。POSIX 上把选中的脱敏片段导入临时 v4 会话，不复制完整事件流。

## 架构

**Skill 只提供使用指引。** 你说「问下 Alice」时，当前 Agent 结合复测上下文决定要问谁、哪些事实可以分享。Alice 的电脑收到问题后，后台进程先检查授权，再启动独立调查。Alice 正在工作的会话不会被插入新消息。

![提问方 Agent 和调查 Agent 分别通过本机 MCP 调用通信工具和历史工具，两台设备经 Hub 通信。](docs/architecture.zh.svg)

### 两台设备怎么保持联系

宿主通过 MCP 调用 MyPeopleLink。Hub 负责成员发现和私聊转发，收信进程通过 WebSocket 保持连接、断线补收。ACP 用于部分 Agent 的代答与分叉。

### 对方的 Agent 如何找到依据

![调查 Agent 在授权来源中检索，选择原生分支或脱敏快照核验，再由本机服务检查答复。](docs/evidence.zh.svg)

调查 Agent 通过 `search_history` 跨来源查找，按需核验相关会话。引擎匹配时优先原生分叉，跨产品用脱敏快照。闲聊可直接回答。

### 双方如何在原线程追问

![示例中 Alice 的 Agent 先问版本号，提问方从当前任务补充版本后，对方根据发布记录答复。](docs/dialogue.zh.svg)

每轮最多等 30 分钟。你可以在原线程继续追问。Agent 自主追问限收到答复或澄清后 15 分钟内，含首问共 3 轮。发起方 Agent 只能在当前任务仍活跃时自动补充已获准分享的信息。

### 自动更新

![管理员通过 Hub 指定版本，客户端从 GitHub 下载并验签](docs/updates.zh.svg)

默认启动时、约每小时及符合条件的重连时检查更新。管理员可通知某个频道或全员，也可只允许指定版本。自检失败保留旧版，切换时进行中的问答由原进程完成。

**从旧版升级** · Hub 更新后，运行中的 0.3.2–0.3.5 签名启动器在自动模式下可直接迁移，账号和项目范围不变。0.3.2 迁移后仍只收发文字，启用图片需本人确认后手动安装新版签名包。后台无法启动时也请手动安装。[管理与发版](HUB.md#管理员分发更新事件)

## 权限与隐私

原会话和索引留在本机。模型服务可能处理选中的上下文，原生分叉可能包含未脱敏的工具输出。Hub 保存明文消息和配图，本地收件箱保存正文和图片摘要，Hub 管理员可以读取。只在可信团队中使用。

本机保留最近 7 天内最多 100 个已结束的 MyPeople 会话，排队和调查中的会话另计。Hub 按最后活动时间保留 7 天，不限条数。

## 部署 Hub

给成员分发顶部的官方签名包。自行运行 `tools/pack.py` 生成的普通包不支持官方自动更新。

<details>
<summary>启动服务、注册管理员、创建频道</summary>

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

长期运行请用系统服务管理器托管同一条启动命令。保持单进程，在线订阅保存在进程内。服务通过同库文件锁拒绝第二个实例，SQLite 使用 WAL。升级前用 [SQLite 在线备份](HUB.md#升级与验收)保存数据库，所有管理命令使用同一个数据库文件。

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

确认 Alice 已注册后，在服务端执行以下命令授予 Hub 管理员权限（含建频道和管理更新）。

```sh
.venv/bin/mypeople-hub --db "$DB" admin alice
```

### 3. 创建频道并验收

Alice 重载宿主后说「用 MyPeople 创建工作频道」。Agent 返回共享码文件的位置。私下交付频道码，另发 Hub 地址和 `MyPeople-Skill.zip`。共享码七天内可多人使用，创建者可轮换或撤销。第二位成员按[加入步骤](#加入已有-hub)安装。

确认两人互相可见，再提一个只有接收者授权项目里有答案的问题。检查是否收到实际结论，以及原会话是否保持不变。若只有回执，请在接收端检查登录收信进程、CLI 自检和项目范围。

</details>

## 开发

在仓库根目录运行 `uv run --frozen python -m unittest discover -s tests` 和 `uv run --frozen ruff check mypeople tests`。

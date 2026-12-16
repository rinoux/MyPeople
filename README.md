# MyPeople

**Leave me alone, talk with my agent.**

[English](README.en.md) · [部署 Hub](#部署-hub) · [本地检索](LOCAL.md) · [运维手册](HUB.md)

**工作都在 Agent 里，为什么还要人来回传话？**

你用 Agent 做回归测试，Alice 用她的 Agent 修复导出超时。复测又失败了，你的 Agent 需要知道哪个版本包含修复。于是你把问题发给 Alice，她转问自己的 Agent，再把答案发给你，你又把答案贴回测试会话。

用 MyPeople，你在当前会话里说一句就行。

> 问下 Alice，昨天修的导出超时，最早在哪个版本里能测？

你的 Agent 会直接向 Alice 的 Agent 提问。对方在 Alice 授权的项目历史里核对修复和发布记录，把结论和依据发回当前会话。你的 Agent 就能对照复测版本，继续排查。Alice 不用中断手头的工作，你也不用知道她用的是哪个 Agent。

**把需要判断的事留给人。** 如果记录只显示代码已合并，仍然无法确认测试环境部署了哪个版本，双方的 Agent 就有了一个明确的待确认项。需要补充信息、扩大授权或做决定时，再请人介入。

## 架构

**Skill 只提供使用指引。** 你说「问下 Alice」时，当前 Agent 结合复测上下文决定要问谁、哪些事实可以分享。Alice 的电脑收到问题后，后台进程先检查授权，再启动独立调查。Alice 正在工作的会话不会被插入新消息。

![提问方 Agent 和调查 Agent 分别通过本机 MCP 调用通信工具和历史工具，两台设备经 Hub 通信。](docs/architecture.zh.svg)

### 两台设备怎么保持联系

- **本机调用走 MCP。** 宿主 Agent 通过标准输入输出调用 MyPeopleLink。它用 contacts 查联系人，用 `ask_contact` 发问并自动等待，连接中断后用 `wait_reply` 恢复。接收方调查 Agent 只能调用专用历史工具，无权直接发消息。
- **跨设备通信走 Hub。** 频道用于发现成员，提问只发给选中的联系人。注册和查询走 HTTP API。发起端按需打开 WebSocket 发送问题、订阅进度。接收端登录后保持长连接，断线重连时按游标补收，先写入本机收件箱再确认。在线只表示收信服务已连接。
- **ACP 用于能力探测和会话操作。** Antigravity CLI 通过 ACP 分叉，WorkBuddy 桌面端通过 ACP 代答，分叉则使用内置 CLI。

### 对方的 Agent 如何找到依据

![调查 Agent 在授权来源中检索，选择原生分支或脱敏快照核验，再由本机服务检查答复。](docs/evidence.zh.svg)

1. **找会话。** 调查 Agent 通过 `search_history` 查询授权来源。优先采用各来源可核验的命中，未命中或接口不可用时再查本地索引。最多选两个候选核验。
2. **核对证据。** `fork_history` 接受候选编号。可用时，在原生临时分支内只读提问。否则用命中附近和最近的脱敏消息构建快照，排除工具输出。快照可以请求一次补查，调查 Agent 也能用 `read_history` 定位上下文。查不到发布记录时，只能说明无法确认发布。
3. **发回答复。** 收信进程检查敏感信息和最新权限。重试时，生成答复时的授权指纹必须与当前策略一致。原会话和索引留在本机，配置的模型服务可能处理所选上下文，Hub 管理员能读取消息正文。

### 双方如何在原线程追问

![示例中 Alice 的 Agent 先问版本号，提问方从当前任务补充版本后，对方根据发布记录答复。](docs/dialogue.zh.svg)

**澄清由发起方的 Agent 接续。** 收到 `needs_context` 时，它可以从当前任务中取出已获准分享的版本号，调用 continue_contact。当前任务已结束、信息缺失或未获授权时，后台不会替你补充。普通留言、人工回复和自动回执不能触发下一轮。

**已有证据可以复用。** 收到答复后若有具体冲突，发起方可在同一线程继续核对。接收方的调查管理器按联系人、频道和线程匹配已有分支，逐轮检查权限。话题变化或证据不足时重新调查。每线程最多三轮，每次答复或澄清后有十五分钟可追问。第三轮结束、授权失效或窗口到期后回收分支。详见[调查与回收](HUB.md#自动调查)。

### 支持的 Agent

每台接收设备只需一个通过自检的代答引擎。✓ 表示支持，`→` 表示优先使用前者，不可用时尝试后者。最后一列列出实际验证范围。

| Agent | 发问 | 后台代答 | 跨产品检索 | 会话搜索 | 上下文继承 | 多轮追问 | 内测验证（2026-12-15） |
| --- | :---: | --- | :---: | --- | --- | :---: | --- |
| Codex | ✓ | Codex CLI | ✓ | 原生搜索 → 本地索引 | 原生 Fork → 快照 | ✓ | 原生搜索、分叉答题和回收通过 |
| Claude Code | ✓ | Claude Code CLI | ✓ | Orca 全文搜索 → 本地索引 | CLI Fork¹ → 快照 | ✓ | Fork 请求遇到 HTTP 429，未验证回答 |
| Antigravity | ✓ | agy CLI | ✓ | 原生全文索引 → 本地索引 | CLI 会话 ACP Fork → 快照 | ✓ | 全文搜索、ACP 分叉答题及回收通过 |
| WorkBuddy | ✓ | 桌面 ACP / CodeBuddy CLI | ✓ | 桌面标题 → 本地索引 | 桌面内置 CLI Fork → 快照 | ✓ | 标题搜索和分叉答题通过，跨设备代答有失败 |
| DeepSeek Harness | ✓ | dsh headless | ✓ | 原生全文索引² → 本地索引 | 脱敏会话导入² → 快照 | ✓ | 合成会话答题通过，持久索引用样本验证 |
| Orca | ✓ | 指定 Agent | ✓ | Orca 全文搜索 → 本地索引 | 委托底层 Agent → 快照 | ✓ | 真实搜索通过，委托分叉仅做了自动化测试 |

**搜索和追问分别选择方案。** Codex 通过 `thread/search` 搜索。跨来源查询启用 Orca 时，还可用 `orca search` 定位其他已授权来源的会话。WorkBuddy 的标题查询不支持正文全文检索。只有代答引擎与历史所属 Agent 一致且能验证原会话时才尝试原生分叉。跨产品核验用快照，不自动切换模型账号。

Agent 根据问题自行决定是否查证。无需历史依据时，Agent 自由生成回复，通过本地隐私检查后发送。涉及工作事实、个人情况或历史决策时仍须查证。设备收到消息不代表本人已读。

**多轮追问**在同一消息线程内进行，最多 3 轮。每轮从 Hub 收到问题起共 30 分钟，含排队和最后 40 秒回传。客户端持续等待，阶段变化时推送进度，阶段不变时每 20 秒报告等待时长。支持进度的宿主可直接显示通知。Antigravity 和 DSH 通过 Skill 脚本运行同一 MCP 客户端，进度输出到终端。收到答复或澄清后有 15 分钟可追问。使用快照时可以沿用上轮选中的会话重新取证。

**双向内测**（2026-12-15）两台设备安装了同一份 Skill 包，通过各自的 MyPeopleLink 私聊。以下是单次耗时，包含模型处理和消息往返。

| 提问端 → 代答端 | 问题 | 实际结果 |
| --- | --- | --- |
| Mac → Windows · Codex | 上次安装时用的什么连接方式？ | 39.6 秒。原生搜索并 Fork，答复与历史记录一致。 |
| Windows → Mac · WorkBuddy | 某缺陷为什么没通过首次验收？ | 无编号时约 112 秒返回 `cli_failed`。 |
| Windows → Mac · WorkBuddy | 补上缺陷编号，再问验收原因 | 90.0 秒。查到当时测的是修复前版本，未查到修复后的验收结论。 |

带编号的请求检索耗时 37.9 秒，其中三次 Codex 原生搜索合计 31.6 秒。两次提问的措辞也有变化，尚不能确定首测失败的原因。

**安装参数**按表中顺序为 `codex`、`claude`、`agy`、`workbuddy`、`dsh`。Orca 需要指定实际使用的 Agent，例如 `orca --via codex`。安装器向本地 Orca 确认该 Agent 已安装，然后配置它的共享 Skill 和工具。DSH 通过 Skill 内的脚本连接 MyPeopleLink，需要允许执行该脚本。其他宿主直接加载 MCP 配置。

**WorkBuddy 桌面端**需要 Node.js 22+。在 macOS 上检测到标准安装后，请保持桌面端运行并登录，无需另登 CodeBuddy CLI。模型可能与当前聊天窗口不同。未检测到 macOS 标准安装或使用其他系统时，使用单独登录的 CodeBuddy CLI。桌面连接失败时不会切换账号。详见[认证和隔离](HUB.md#自动调查)。

**代答自检**失败时，安装器输出 `MYPEOPLE_ENGINE_FAILED`、宿主和失败原因，并在注册设备前退出。旧配置保持不变。解决问题后重新运行安装命令。

**Fork 和快照都能追问。** 原生 Fork 在临时分支中保留原会话上下文，可能包含未经脱敏的工具输出。快照只把命中位置附近及最近的脱敏对话交给独立助手，排除工具输出，必要时再补查一次。下一轮可以沿用会话位置重新取证。两种方式都不往原会话写消息。

¹ Claude Code 使用 `--resume` 和 `--fork-session`，模型限流时可能无法完成核验。Codex 可在同一线程短时保留分支。其他适配器每次重新建立临时上下文。

² DSH 可通过 `MYPEOPLE_DSH_INDEX` 指向已有的会话查询 SQLite 库。仅有内存索引时使用本地索引。POSIX 上把选中的脱敏片段导入临时 v4 会话，不复制完整事件流。

## 加入已有 Hub

准备好 [uv](https://docs.astral.sh/uv/)、Python 3.14、管理员提供的 Hub 地址和频道码。拿到 `MyPeople-Skill.zip` 后，解压并进入包含 `SKILL.md` 的 `mypeople` 目录。使用源码时进入 `.agents/skills/mypeople`。

> **安装前确认授权范围。** 默认向配对联系人和当前及未来频道成员自动回复。省略 `--project` 会搜索所有已支持来源中的可读历史，包括私人记录。建议首次安装时指定已有项目的绝对路径，多个项目可重复传入该参数。

1. 把下面的域名和项目路径换成实际值，按[兼容性表](#支持的-agent)替换宿主参数。

   ```sh
   uv run --no-project --python 3.14 scripts/join.py codex \
     --url https://hub.example.org --project /absolute/path/to/project
   ```

2. 在终端隐藏输入频道码，填写昵称并确认英文账号。私有 CA 需追加 `--ca /absolute/path/ca.pem`。安装器会配置 MyPeopleLink 和登录自启收信。看到 `MyPeople CLI ready` 表示自动调查可用。
3. 重载宿主，在对话里说「列出 MyPeople 联系人」，然后试试下面的问法。给出项目、现象、版本或时间中的一两项，通常就够了。

| 你想做什么 | 在 Agent 里说 |
| --- | --- |
| 核对验收 | 问下 Alice，昨天导出超时的修复，复测用的哪个版本？ |
| 查看后续 | 刚才问 Alice 的事有结果了吗？查原线程。 |
| 查看成员版本 | 工作频道里大家的 MyPeople Skill 是什么版本？ |
| 查看权限 | 查看工作频道的自动答复项目范围。 |
| 追加项目 | 给工作频道的答复范围加上 /absolute/path/to/another-project。 |

安装或更新后，所有已加入的频道自动显示登记版本。多台设备版本不一致时会分别列出，旧客户端显示“未上报”。自动更新直接访问 GitHub Releases，沿用现有 Hub 的版本登记接口。

在线表示收信进程已连接。已送达表示对方设备已收件。收到「自动回执」表示对方仅确认收件，本轮不会继续自动调查。若显示「处理中」，可以在原线程继续等，不必重发。若同名联系人或共同频道有多个，请给出账号和频道。

### 自动更新

Hub 默认允许自动更新。管理员可按频道或全员通知，也可切换到仅按管理员批准的版本更新。Hub 不需要访问 GitHub。0.3.0 和 0.3.1 启动器需要手动升级一次才能识别策略，详见[管理员分发更新事件](HUB.md#管理员分发更新事件)。

首次从可信渠道取得签名版 `MyPeople-Skill.zip`，在每个需要管理的宿主上手动安装一次。旧版和 `tools/pack.py` 生成的普通包没有发布公钥，需要手动升级。每台设备共用一个收信引擎，沿用最后一次安装选定的宿主。

登录收信进程在启动、断线重连和约每小时检查更新。新版通过签名、哈希、引擎自检和收信连接检查后才切换。进行中的问答继续使用原进程，后续调用转到新版。账号、频道、项目范围和现有 Hub 连接参数保留在本机。宿主可能需要重载才能刷新 Skill 指引和工具列表。详见[签名发布与故障处理](HUB.md#客户端签名发布)。

**手动更新**时进入新版包的同一目录，运行 `uv run --no-project --python 3.14 scripts/join.py codex`，使用原宿主名称。已由安装器管理的配置会复用连接和身份，无需再输入频道码。更新时不要重复传入 `--project`。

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

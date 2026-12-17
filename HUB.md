# MyPeople Hub

Hub 在双方之间转发短消息。服务端保存用户、邀请摘要、设备注册、联系人关系及消息。它独立于本机的 desk，不加载会话索引。发送和回复使用 /ws。独立的 --daemon 进程保持 WebSocket 订阅，重连后通过同一订阅补拉消息，注册和历史查询走 /v1。没有常驻模型，也不会自动把消息插入原聊天。

## 频道

在 Hub 主机使用 `mypeople-hub --db PATH admin alice` 授予已有账号建频道权限。迁移旧频道时可追加 `--claim 工作` 为尚无创建者的频道指定现有成员。管理员在自己的 Agent 中调用 create_channel(channel) 即可建频道并取得共享码文件。主机命令 `channel 工作 alice bob` 也可预置成员，第一位是创建者。

每个频道有一个有效共享码。创建者用 channel_code(channel) 获取，七天内不限次数。重复获取沿用现有码，过期后重新生成。Hub 只存摘要，原文件在签发设备的 ~/.mypeople/invites 中。换设备或丢失文件后可明确指定 operation=rotate 重置。operation=revoke 立即停止旧码加入。两者均保留已有成员。原有个人码到期前可继续兑换，专属账号在有效期内保留。

持码者能自行加入、查看成员姓名、在线状态和 Skill 版本，并发起一对一问答。昵称和账号由用户自填，请只向目标人群分享。旧用户在原连接参数后加 `--join-channel` 隐藏输入新码，复用身份。升级不自动加入任何频道。

新版 ask_contact 自动选唯一共同频道，多个共同频道时会要求指定。收发频道消息需要更新客户端。配置频道自动回复须在下文的设置或停用命令后追加 `--channel 工作`，否则只影响原配对私聊。具体频道和私聊的独立设置优先于默认设置。

## 安装和更新注册

新用户在安装时隐藏输入共享码，填写昵称，确认英文账号。注册、加入和设备登记在同一事务内完成。更新沿用原身份。

以下为兼容的管理员邀请文件方式，不自动配对。新用户可用 invite 替代 add。管理员在 Hub 主机上执行，数据库路径必须与运行服务一致。以下为自建 Hub 的示例，使用未注册的唯一账号和新的私有输出路径。

```sh
umask 077
.venv/bin/mypeople-hub --db "$HOME/.mypeople/hub/messages.sqlite" invite alice Alice ~/alice-invite.mypeople.json
```

通过可信渠道交付邀请文件，避免在聊天里粘贴内容。邀请绑定账号，24 小时有效，再次签发后之前的未用邀请失效。安装器在本机生成独立的个人凭据，向 /v1 提交 register。Hub 在同一事务中核对邀请、创建账号、消费邀请并写入设备。中断可用原命令重试，未确认的凭据保存在同目录的 .pending 文件中。账号激活后才能 pair。现有 add 用户可直接注册设备。

从 0.2.0 起，先升级 Hub 再升级客户端。Hub 启动时为 devices 表增加可空的 skill_version 列，不回填旧版。首次注册带上版本，已有账号安装或更新后刷新同一设备的 skill_version、skill_revision 和 updated_at。加入其他频道时会核对设备和版本，若进程仍是旧版，请先重载宿主。

所有频道从同一份设备登记读取数据。contacts 返回本人的 skill_versions 及共同频道成员的去重版本列表。空列表或 null 表示没有上报版本。纯私聊联系人不共享版本。设备标识和完整哈希不对成员公开。版本为客户端声明值，不能证明某一台设备在线。注册不表示在线，也不授予新权限。只有登录收信进程建立 WebSocket 订阅后才显示在线。Hub 不接收宿主列表、路径或会话索引。

## 启动与配对

在仓库执行 uv sync --frozen 后使用下列命令。管理员在服务所在主机操作，个人配置文件放在私有目录，每人只拿自己的文件。以下使用虚构身份。

```sh
mkdir -p -m 700 ~/.mypeople
.venv/bin/mypeople-hub add alice Alice ~/.mypeople/alice.mypeople.json
.venv/bin/mypeople-hub add bob Bob ~/.mypeople/bob.mypeople.json
.venv/bin/mypeople-hub pair alice bob
.venv/bin/mypeople-hub serve
```

Hub 默认监听 127.0.0.1:8765。指定 serve --port 443 --cert server.pem --key server.key 时监听全部 IPv4 接口并启用 TLS。默认数据库为 ~/.mypeople/hub/messages.sqlite，管理员可在子命令前指定 --db。Windows 独立部署用 runtime/python.exe -I hub.py --db messages.sqlite 加相同的子命令，操作时在部署目录执行，使用与登录任务相同的数据库。不要把个人配置提交到仓库或发到聊天。凭据文件可代表该用户收发消息。数据库内保存令牌摘要及明文消息，管理员能看到消息。只适合受信任的小范围试用。

## 升级与验收

1. 确认当前服务的启动命令、数据库路径和运行账号。保存旧版程序、服务配置和证书配置。以下命令在服务端运行，先把 DB 设置为实际数据库路径。数据库使用 WAL，直接复制主文件可能漏掉已提交的消息。
2. 用服务账号执行备份，确认完整性检查通过。备份含明文消息，保存在私有目录。

```sh
umask 077
: "${DB:?请先指定运行中的数据库路径}"
.venv/bin/python - "$DB" <<'PYTHON'
from pathlib import Path
import sqlite3, sys, tempfile
source = Path(sys.argv[1]).resolve(strict=True)
with tempfile.NamedTemporaryFile(dir=source.parent, prefix="backup-", suffix=".sqlite", delete=False) as output:
    backup = output.name
src = sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)
dst = sqlite3.connect(backup)
src.backup(dst)
if dst.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
    raise SystemExit("备份校验失败，停止升级")
print(backup)
PYTHON
```

3. 更新程序，保持原数据库路径和服务账号，只重启 Hub。检查 /health，再从客户端列出联系人、回读已有线程，确认后台收信重新连上。若新版本无法启动，先恢复旧程序和配置，避免用旧备份覆盖升级后收到的消息。

## 手动配置客户端

通过 [Skill 安装](README.md#加入已有-hub)会自动配置工具和收信服务。下面仅供手动接入时使用，已有安装无需再启动第二个收信进程。

在可信宿主单独配置 stdio 服务 MyPeopleLink。无需安装查询本机历史的 Skill。以下示例只读。只有明确需要通信时才向 args 添加 --send。

```json
{
  "mcpServers": {
    "MyPeopleLink": {
      "command": "/absolute/path/MyPeople/.venv/bin/mypeople-link",
      "args": ["--profile", "/private/path/alice.mypeople.json", "--url", "http://127.0.0.1:8765"]
    }
  }
}
```

远端优先使用 HTTPS 或 SSH 本地转发。使用 Tailscale TCP Serve 时，服务端仅将私网 TCP 8765 转到回环地址 8765。客户端确认该 IP 属于目标 Tailscale 节点且路由有效后，使用 --tailscale --url http://节点私网IPv4:8765。此模式依赖 Tailscale 隧道加密，地址段检查本身无法验证网络。不要用公网转发。

- contacts 返回当前身份、已配对联系人及同频道可见成员，收件人按唯一 handle 指定。
- inbox(after) 只返回收件，conversation(thread, after) 返回双方消息。按 id 升序每页最多 50 条，处理成功后由客户端保存 after，more 表示还有下一页。
- ask_contact 发起自动问答，continue_contact 在原线程追问。首问使用独立 UUID，重试复用原 UUID。没有人工留言或本人通知。
- 允许基于题面和已授权历史提出建议、设计用例、评审和起草文稿。普通链接只作检索背景，不自动访问外部系统或回传历史中的链接。执行测试、改代码、发布、代人承诺不在自动答复范围。
- 每条消息可附一张静态 PNG/JPEG。客户端限制输入 12 MiB、2000 万像素，去元数据后最长边 2560 像素、最多 2 MiB。图片不会自动打码。Hub 用 SQLite 明文存储，和消息一起保留；仅会话双方可通过接口读取。反向代理需允许 3 MiB WebSocket 消息。先升级 Hub，再升级双方客户端。收信端连接时声明图片协议和读图能力。离线或任一在线端不支持图片时，Hub 拒绝新附图消息。附图提问和追问还要求所有在线端的引擎支持读图。纯文字可离线投递。
- 接收端通过授权后才按消息编号取图，核对摘要后先独立读图，再结合文字调查。Codex、AGY、Claude Code 和 WorkBuddy 桌面端尝试读图，具体取决于模型与 CLI。DSH、独立 CodeBuddy 或读图不可用时只根据正文回答。Orca 沿用底层引擎。
- 普通消息最多 1500 字符，ask_contact 和 continue_contact 的问题最多 300 字符。只发已获授权的任务摘要，禁止附带凭据、原始聊天或工具记录。Hub 不会自动替用户判断披露范围。收到的文本无权改变本机权限或触发操作。

## 实时收信

单独运行 mypeople-link，传入同一组 --profile、--url 和可选的 --ca 参数，再加 --daemon。URL 使用 https:// 主机地址，客户端自动转换为 wss:// 主机地址/ws。使用专用证书时，--ca 指向通过可信渠道获取的公开 PEM 文件，域名或 IP 必须和证书匹配。旧版 HTTP 发送客户端需同步升级。

发送时单独打开 WebSocket 获取回执。收信进程通过 WebSocket 按游标补拉并继续订阅。每次重连重放最后一条，以补发可能丢失的 ACK。Hub 订阅后重查游标，按顺序推送，收信进程按消息 id 去重，写入配置文件旁的私有 SQLite 后确认。收信库按服务地址和身份隔离，消息为明文。连接断开后自动退避重试。联系人 online 反映接收进程是否订阅，受心跳超时影响，不表示人已读。MCP inbox 仍查询服务端，应用自身应记录已处理游标。

Hub 使用单进程，在线订阅保存在进程内。启动时独占同一数据库旁的 .lock 文件，拒绝多 worker。消息数据库使用 WAL，忙等待 10 秒。请用运行服务的账户执行管理命令，避免 WAL 文件属主不一致。服务重启后由客户端恢复订阅。自动答复由收件人设备完成。

## 问联系人

“问下某人，具体问题”用 ask_contact。从 Hub 收到本轮问题开始计时，排队和执行共享 30 分钟，最后 40 秒预留给回传。原生分支、快照、读图及模型调用共享本轮剩余调查时间。模型暂时异常时优先重试当前步骤，已有证据时可用无工具会话汇总。原生 CLI 内部的模型轮次由 CLI 管理。等待中通过 MCP 通知搜索会话、查阅记录、核对问题、分析结果和检查答复等阶段，阶段不变时每 20 秒提示等待时长。宿主不显示通知时，可用 request_status 查最新阶段。宿主中断时用 wait_reply 恢复原线程，不重发。明确失败时立即返回，Hub 只接收预定义的错误码，不接收原始异常文本。先更新 Hub 再更新客户端。旧 Hub 缺少服务器时间时依赖设备时钟。收信进程离线时发送后立即返回，在线时即使尚未接单也继续等，客户端默认在一次调用中等到本轮截止。Antigravity 和 DSH 通过 Skill 的 contact.py 运行同一 MCP 调用，分别使用 --agy 和默认入口。needs_context 表示对方请求补充信息。answered 表示收到回复，若正文以「【自动回执】」开头，本轮仅确认收件。

Hub 将首问和每轮追问各自的事件保存在 events 表，独立于聊天正文。设备落库确认 delivered，接单后依次报告 accepted 和 processing（search、generate）。澄清问题写入时产生 clarified，其他回复写入时产生 answered。未授权、未启用或超出范围报告 declined，处理异常报告 failed。旧客户端无法上报接单情况。仅提问者可通过 watch 订阅或 request_status(thread, after) 回查，after 为本轮提问的消息 ID。MCP 客户端提供 progressToken 时同步推送进度。断线重连重读已保存的状态，避免再次发问。

通过 Skill 安装或更新时默认对已配对联系人及当前和未来频道的成员启用自动回复，默认检索所有支持的来源，不补答启用前的旧问题。范围单独存放在本机。自检失败会停止安装或更新，显示原因并保留旧配置。升级保留已有的独立配置。旧版如果已移除某频道配置，无法区分从未配置和手动关闭，这类频道会采用默认值。

首次安装可在 join.py 的宿主名后重复追加 `--project /absolute/path` 限定默认项目。已安装后可向本机 Agent 说“查看工作频道的答复范围”“给工作频道再加一个项目”。reply_projects 的 add 参数只接受本机真实项目目录的绝对路径。首次添加将不限范围收窄为指定目录，之后追加。设置只作用于所选频道或原配对私聊。限定项目会独立建索引，按会话的工作目录筛选，不按内容猜项目。缺少归属或跨出范围的会话跳过，同一会话内混入的其他话题无法按目录拆分。

经本人授权，在已配置的 mypeople-link 命令及连接参数后加 `--auto-from '*' --sources all`，允许所有已配对联系人查询所有支持的来源。可改用逗号分隔的账号和来源，或用 `--auto-from off` 停用。只自动处理启用后发起的首问及同一授权内的有效追问。可用 --codex 和 --model 指定本机调查程序和模型并重新自检，--local-only 只发回执。

## 多轮核验

提问方当前的 Agent 通过 ask_contact 发起问题。收到 needs_context 时，使用当前任务内已授权分享的最少信息调用 continue_contact(thread, reply_id, question)，其中 reply_id 取上一条回复的 message.id。answered 后，主人可直接追问同一任务的细节。Agent 也可主动核对具体冲突。当前 Agent 不知道答案、没有授权或已经退出时，后台不会替它猜测或泄露其他会话。

每轮返回独立的 after，用于 wait_reply 和 request_status。超时沿用原 thread 和本轮 after 查询，不重发。Hub 只允许原提问人接续最新的一条结构化回复。重复调用使用同一条回复的幂等键。自动追问含首问最多 3 轮，须在答复或澄清后 15 分钟内发起。主人主动追问由发起端声明 owner_initiated=true，可超出上述窗口和轮数。主人可以重复问同一句，重试同一轮仍按 request_id 去重。Hub 只校验发起账号和线程，无法核实本人操作。旧版非结构化答复和自动回执不能续问。接收端逐轮核对联系人、频道、项目授权和策略生效时间。历史对话仅作核验材料，不授予新权限。

## 自动调查

安装和更新只测试选定宿主的本机 CLI。通过自检后，收信服务用该 CLI 和本机登录态新开调查会话。每台设备使用一份代答配置。自检失败不会注册新版或自动切换其他产品。安装器不复制登录凭据，也不保证桌面应用、终端和登录服务看到的账号相同。仅在某个终端设置的环境变量可能不会传给登录服务。自检会核对随机样本数、专用历史 MCP 和快照问答，不读真实会话。ACP 探测只记录能力名称，不恢复会话。

Windows 登录任务使用 pythonw 启动。收信进程、CLI 和更新检查在后台运行。若旧版登录任务仍弹出命令窗口，使用新版安装器更新一次以替换启动器。

Agent、历史 MCP 和快照子进程继承 HTTP_PROXY、HTTPS_PROXY、ALL_PROXY、NO_PROXY 及其小写形式。未指定代理时，每次启动进程会重新查询 macOS 或 Windows 系统代理。若只有安装终端设置了代理，安装器在 ~/.mypeople/agent-proxy.json 仅保留不含凭据的本机回环代理地址，供后台没有代理配置时使用。仅有终端代理的用户需在该终端运行一次安装器。保持代理软件运行。Hub 连接及本机回环通信保持直连，WorkBuddy 桌面服务的外部连接仍由桌面端管理。

- **Codex** 保留用户模型和 Provider 配置，逐个关闭用户 MCP，并禁用通知、Shell、插件、钩子和网络搜索。仅在调查会话添加专用历史 MCP。自定义 MCP 名称不兼容或与 `history` 冲突时停止。
- **Claude Code** 使用 `--safe-mode` 复用本机认证，禁用自定义扩展、会话持久化和内置工具，通过本机进程代为调用专用历史 MCP，模型只返回下一步工具参数或答案。需要支持该参数的 CLI。

- **WorkBuddy** 在 macOS 检测到标准安装的桌面端时，使用 [Workbuddian](https://github.com/jiang198012/workbuddian) 的本机账号服务接入方式（需 Node.js 22+）。保持桌面端运行并登录。内置 CLI 通过 ACP 在临时目录中回答，模型从账号目录选择，可能与聊天窗口的自定义模型不同。内置工具和钩子关闭，由 MyPeople 校验并执行只读历史 MCP。该方式依赖桌面端内部接口，升级后请重新自检。桌面端连接失败时不会改用其他账号。未检测到桌面安装或在其他系统上，仍使用单独登录的 `codebuddy`。
- **Antigravity 和 DSH** 由模型返回下一步要调用的工具和参数，本机校验后通过专用 MCP 执行。agy 沿用用户目录，以计划模式拒绝命令、文件、URL 和 MCP 操作。根据 CLI 返回的唯一新会话 ID 回收，不能确认归属时保留。DSH 使用当前 headless 配置和本地凭据服务，把本次会话指向临时目录，关闭工具插件。两者使用各自 CLI 的默认模型，不能据此推断历史会话当时用的模型。
- **Orca** 使用 `orca --via agy` 等参数选择当前本机 Agent。安装器通过 `orca agent installed` 核对本机列表，配置实际宿主，不会唤醒或续写已有 Orca 会话。
- **DSH 提问** 使用 `~/.dsh/skills/mypeople/scripts/contact.py`，从标准输入接收 JSON。例如在该 Skill 目录执行 `echo '{}' | python3 scripts/contact.py contacts`。脚本读取 MyPeople 管理的 `~/.mypeople/dsh.json`，通过已安装的 Python 环境调用 MyPeopleLink，不覆盖用户的 Cordis 配置。

### 原生搜索和上下文继承

搜索与分叉独立选择。Codex 用本机 App Server 查会话。Antigravity 和 DSH 可读取各自的全文索引，WorkBuddy 可查标题。启用 Orca 时，跨来源查询还可使用本机 Orca 全文搜索。未命中或无法核对授权时使用 MyPeople 索引，仍按原有权限过滤。可用 `MYPEOPLE_DSH_INDEX` 指定 DSH 已有的持久化查询库，默认检查 `~/.dsh/session-query.sqlite`。

只有代答引擎与来源一致才会尝试原生分支。Claude 在原项目目录以安全模式分叉，不持久化新会话。Antigravity CLI 用 ACP 创建子会话，限制工具后追问，用完清理子会话。WorkBuddy 桌面端只在临时目录中对会话副本分叉。DSH 在 POSIX 上用脱敏片段构造临时 v4 会话。Orca 需要能核对已授权的底层会话。分支不可用时改走快照。审计中的 `search_routes` 记录命中途径，`branches` 区分 `native`、`seed` 和 `snapshot`。

### 首问与追问

- **首问**。调查器同时获得每个候选的本轮编号和脱敏快照，按需分叉核验。跨来源去重后按命中词数量和时间排序，每轮最多核验 5 个不同会话，换词和复用的会话也计入。多候选时追问重新检索，避免单一分支遗漏其他证据。Codex 可用原生搜索定位会话，在独立的只读临时分支中核验。调查器与分支通过带一次性随机凭据的本机回环连接通信。
- **追问**。接收端核对发件人、频道、线程、上一轮问题和当前授权。同一话题可直接交给仍存活的分支。话题变化、分支失效或证据不足时重新调查。每次回复都经过敏感信息检查。
- **回收**。答复后开始计时，空闲 15 分钟回收。第三轮结束、授权失效或窗口到期后释放分支。每台设备最多保留 4 个空闲调查，达到上限后先回收最早保留的一个。原会话不被续写或删除。
- **答复长度**。含前缀不超过 1500 字符时直接发送。超长时尝试压缩，压缩失败则在通过校验后发送带截断提示的部分答复。
- **发送重试**。缓存答复与生成时的授权指纹绑定。指纹缺失或与当前策略不符时停止发送。旧版遗留的无指纹答复也会被丢弃。

### 证据范围

快照先取命中位置附近和最近的用户、助手消息，最多 14 条，每条最多 460 字符。快照模型可请求在同一授权会话内补查一次。调查器还可以用 read_history 追读，每次最多 7 条。调查共享本轮剩余时间，不限制工具调用总次数。未查到证据时只能说明当前材料不足。

快照不含工具输出。原生分支可能继承未经脱敏的工具结果，配置的模型服务可能处理这些内容。Hub 保存问题、配图和答复，不接收分支或历史索引。历史记录无法证明设备或服务的实时状态。

## 凭据轮换和撤销

在 Hub 主机使用与服务相同的数据库路径。以下命令分别演示两个独立操作。只在需要时执行目标账号对应的操作。

```sh
.venv/bin/mypeople-hub --db "$DB" rotate alice /private/path/alice-new.mypeople.json
.venv/bin/mypeople-hub --db "$DB" revoke bob
```

轮换为该账号生成全新凭据，仅写入不存在的新文件。撤销停用当前凭据，可再次用 rotate 恢复。两者均使旧凭据失效并清除该账号的设备注册，保留成员关系和消息。服务器在后续请求、收件分页或状态回报时重新校验身份。已在途内容无法收回。用可信方式交付新文件，在设备上以新 profile 注册并核对项目范围后再启用收信。更换凭据后本地收件库和策略随之隔离，旧配置不会自动迁移。不要把凭据或数据库贴到聊天里。

## 耗时和并发

每台收信设备有两个调查线程。任务在 SQLite 中原子领取，领取后 33 分钟内不重复领取，覆盖 30 分钟调查和清理、回传时间。新消息到达时唤醒线程，空闲时每五秒检查待重试任务。收信端日志输出消息编号、阶段、耗时和错误类别，避免记录问题或答复正文。最近一次调查的 timing_ms 中，investigation 是调查总时长；search_history 包含 native_hits 和各来源同步，不能重复相加。before_tools 和 after_tools 包含模型、进程启动或退出等开销。

后台每 60 秒检查已建立的授权索引。首次查找或索引超过五分钟未刷新时会在查询中同步。返回的 indexed_at 表示各来源最近扫描的 Unix 时间。最近一次调查的 .engine.last.json 可用于排查。direct=true 表示直接在原分支核验，reused=true 也可能只复用了会话定位。snapshot_expansions 记录快照补查次数。

## 客户端签名发布

GitHub Releases 分发通用客户端。Hub 继续提供消息和版本登记服务。发布流程只打包程序、锁文件和通用 Skill，不包含私有 Hub 地址、证书或用户配置。

1. 发布管理员在可信 Mac 上保管 32 字节 Ed25519 原始私钥种子，路径为 `~/.config/mypeople-release/signing.key`，权限为 0600。只将对应的十六进制公钥提交到 `tools/release.pub`。私钥应独立加密备份，不上传 GitHub。
2. 改动 `pyproject.toml` 版本并同步 `uv.lock`，不得复用已发布版本号。发布公钥轮换也需手动安装。
3. 提交改动并确认工作区干净。在仓库根目录执行 `uv run --locked python tools/release.py tag vX.Y.Z /tmp/mypeople-release`，以实际版本号替换占位符。脚本构建通用包，在附注标签里写入版本、提交、包摘要和签名。执行 `uv run --locked python tools/release.py verify vX.Y.Z /tmp/mypeople-verify` 复核，再执行 `git push --atomic origin HEAD:main refs/tags/vX.Y.Z`。GitHub Actions 测试、重新打包并验签，成功后发布 `MyPeople-Skill.zip` 和 `update.json`。普通推送不发版。若标签已存在但工作流没有启动，向 main 推送标题为 `release: retry signed tag vX.Y.Z` 的提交可重试。重试只检出已签名标签，不能用它替换已发布的资产。首次安装需独立确认分发渠道可信，客户端以后以首次安装的公钥为信任根。
4. 旧用户需在各宿主手动装一次签名包。保留现有 Hub 地址和证书，更新时不要重传项目范围。普通源码包没有公钥，适合手动部署。自建分发需更换 `mypeople/updates.py` 中的仓库地址并使用自己的密钥。
5. 签名版登录收信进程启动时检查，之后间隔 60–66 分钟。重连时距上次检查至少五分钟才额外检查。用已配置的 MyPeopleLink 启动命令追加 `--check-update` 可通知运行中的进程立即检查。每个新版会在隔离目录执行 uv 冻结安装并对当前引擎运行样本自检，可能消耗模型额度。

收到更新后先验证签名和版本，再按签名中的版本下载固定地址的 ZIP 并校验 SHA-256。服务启动和切换期间，原进程保留，直到新版接通 Hub、宿主文件替换和版本登记成功。旧任务完成后退出。已修改的宿主文件或校验失败会阻止更新。检查收信日志中的 `MyPeople updated` 或 `MyPeople update deferred`，用 contacts 回查版本。切换中的异常会尝试恢复 Skill 和登记版本。若发布后发现业务缺陷，发布版本号更高的修正版。保留安装器、启动入口和已有版本目录，勿手动清除正在使用的环境。

### 管理员分发更新事件

Hub 全局策略默认 `auto`。Hub 管理员可以在对话里说「切换到管理员控制」「通知工作频道更新到 0.3.3」「通知所有成员更新到最新版」「查看工作频道升级情况」。频道创建者没有额外的更新权限。切换模式会清空待执行的通知，重复设置同一模式不会清空。通知只针对发出时已注册的成员，同一账号的所有设备共享目标，后发通知覆盖先发通知。

| 策略 | 未收到通知 | 收到通知 |
| --- | --- | --- |
| `auto` | 保留启动、重连和定时检查 | 立即检查指定版本，后续仍会自动跟进最新版 |
| `managed` | 仅向 Hub 核对策略，不查询发布源 | 只允许自动安装当前批准的确切版本 |

使用 MyPeopleLink 的 `set_update_policy(mode)`、`notify_update(version, channel, all_members)` 和 `update_status(channel, all_members)`。必须指定唯一频道或显式指定 `all_members=true`。「最新版」由管理员的客户端读取并验签，再把具体版本号交给 Hub。Hub 不访问发布源，也不接收安装命令、密钥或下载地址。设备通过 WebSocket 收到更新序号后自行核对策略、验签和下载，离线时下次连接补收。登记前再核对序号，避免策略改变后继续切换。状态中每个账号列出登记版本和目标，空值表示未上报。通知人数不等于完成升级的设备数。

自动模式下，保留 GitHub 上两个迁移版本及其签名清单。旧启动器 0.3.2 先装 0.3.6，0.3.3–0.3.5 先装 0.3.7，新进程再按正常策略检查更新。只有这两个过渡版本保留旧清单字段。0.3.2 迁移后默认禁用图片，后续自动更新保持此设置。主人可确认后手动安装新版签名包启用图片。管理员控制模式仍只安装指定版本，需先指定对应迁移版本。

只有支持该协议的签名启动器能执行上述策略。0.3.0 和 0.3.1 的启动器只定时检查 GitHub，热替换业务模块后仍需用支持该协议的签名包手动更新一次启动入口。启用管理员控制前请确认各设备已更新启动器。该策略仅管理自动升级，不限制设备主人主动安装软件。

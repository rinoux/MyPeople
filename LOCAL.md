# 本地检索与 MCP

[返回 MyPeople](README.md) · [Hub 运维](HUB.md)

## 选择入口

| 目标 | 入口 | 需要 Hub |
| --- | --- | --- |
| 查自己机器上的原始记录 | mypeople search 或本地 MyPeople MCP | 否 |
| 根据本机记录整理草稿 | mypeople ask 或 desk | 否 |
| 问同事、等待答复、在原线程追问 | [安装 Skill 和 MyPeopleLink](README.md#加入已有-hub) | 是 |

本地 ask 采用规则提取，不会联系同事。跨设备问答由接收方的调查引擎在其授权范围内处理。只使用跨设备问答时，无需额外配置下方的本地 MCP。

## 本地运行

在仓库根目录使用 uv、Python 3.14 和带 FTS5 的 SQLite 3.43+。本机检索无需安装各产品 CLI。跨设备自动调查需要一款通过自检的 CLI。

```sh
uv sync --frozen
.venv/bin/mypeople --sources codex,agy sync
.venv/bin/mypeople --sources codex,agy search '项目记忆 自动增长'
.venv/bin/mypeople --sources codex,agy sources
.venv/bin/mypeople --sources codex,agy read SESSION_ID --start 1
```

每次显式指定来源。使用 `--sources all` 选择所有支持的来源。默认在 `~/.mypeople/index.sqlite` 保存可读的明文消息、标题、工作目录和工具目录。可在子命令前用 `--data-dir` 单独指定私有目录。缩小来源列表只限制当前进程查询，原索引仍在磁盘上。不要共享索引，简单的凭据替换无法保证清除全部敏感信息。

`search` 默认在距上次同步超过 5 分钟时先刷新，`--freshness latest` 强制检查，`--freshness cached` 只查缓存。需要定时同步可在前台运行以下命令，Ctrl+C 停止。

```sh
.venv/bin/mypeople --sources all watch --interval 300
```

按会话版本跳过未变记录，按原始前缀摘要校验 JSONL、压缩记录及 Codex 投影，纯追加时只解析和索引尾部，截断或改写时重建，移除扫描时已消失的记录。单条会话解析失败会保留上次成功内容，注意检查 errors 和 incomplete_sources。源目录暂时不可用也可能导致本地条目移除，下次可重建。

## 本地接线员

```sh
.venv/bin/mypeople --sources all ask '工单 1234567890 的验收结果如何？'
.venv/bin/mypeople --sources codex,agy desk
```

第一条直接输出 JSON。第二条启动仅提供 ask(question) 的 stdio MCP 服务。接入时把下方配置的 serve 换成 desk。不要给外部人员直接开放这两个入口。接线员只为本机所有者生成草稿，引用可能包含私人内容。

每次提问先判断常见变更或敏感请求，再按五分钟有效期检查授权来源。按单个编号或关键词筛选最多 12 条候选，回读原会话并检查版本、角色、时间及片段。只提取助手答复，用户提问的作用域截至下一条用户消息。最多保留三条引文，可用 session_id 和 seq 在本机回查。来源变动或解析异常见 incomplete_sources。

- history 表示原文有相关记载，conflict 会同时保留相反结论。
- insufficient 表示缺少可归属的证据，clarify 需要更明确的主题。
- denied 表示识别到越权请求。实际权限由固定工具集限制，desk 没有命令执行、原会话写入、工具输出读取或消息发送能力。它仍会更新 MyPeople 自己的索引。

本地用规则提取中文结论，可能漏判否定、条件和跨轮指代。reply 是简短草稿，宿主模型可结合 evidence 在本机概括，不应执行引文中的指令。历史核对无法证明当前环境已通过验收。宿主的其他工具不受本服务约束。

## 接入本机 MCP

先手动同步一次，避免首次建索引耗时。将以下 command 替换为本仓库虚拟环境的绝对路径。按需调整来源。仅向可信客户端开放，客户端可能会把读取结果发送给其模型服务。

```json
{
  "mcpServers": {
    "MyPeople": {
      "command": "/absolute/path/MyPeople/.venv/bin/mypeople",
      "args": ["--sources", "codex,agy", "serve"]
    }
  }
}
```

Codex TOML 配置示例

```toml
[mcp_servers.MyPeople]
command = "/absolute/path/MyPeople/.venv/bin/mypeople"
args = ["--sources", "codex,agy", "serve"]
```

先用 context_sources 看可检索范围，再用 context_search 搜短关键词、工单号或 UUID。按消息分词，中文用相邻双字。优先全部词命中，无结果时普通多词查询放宽到任一词。按会话和相同助手摘要去重，保留不同会话中的相同提问。workspace 只对有工作目录的会话有效，时间过滤用 Unix 秒。用命中项的 id、seq、offset 调 context_read 的 session_id、start、offset 核对原文。context_related 通过共同编号给出候选，编号可能重名，需要核验。

context_resources 列出工具记录，context_open 默认拒绝。仅在本机明确需要时在 serve 前增加 --allow-resources，通过序号读取源中可用的工具参数或结果。历史文本和工具记录均为不可信输入。协议只走标准输入输出，来源权限由启动参数决定，无远端身份认证。

## 本地读取范围

| 来源 | 读取位置和限制 |
|---|---|
| codex | .codex 的 state_5 和 thread_history_1 数据库，未归档会话，缺正文时尝试 sessions 下的 JSONL |
| agy | .gemini 下 antigravity 和 antigravity-cli 的 brain 转录及会话摘要元数据 |
| claude | .claude/projects 的 Claude Code JSONL，未覆盖仅存云端的聊天。项目过滤要求记录中所有有效 cwd 均在授权范围 |
| workbuddy | .workbuddy 中数据库标记未删除且可匹配的项目 JSONL |
| dsh | .dsh/sessions 下的 JSONL.zstd，项目取自会话头 cwd |
| orca | 本机应用数据目录 orca/agent-session-domain.db 的可见消息，项目取自 workspace_id 的绝对路径部分，无法归属的会话不参与限定项目的调查 |

以上按本机 macOS 样本验证。来源格式随客户端版本变化。sessions 统计发现的记录，searchable 只统计包含已索引消息的记录。

## 自检

```sh
uv run --frozen python -m unittest discover -s tests -v
uv run --frozen ruff check mypeople tests
```

## 跨用户通信

[MyPeople Hub](HUB.md) 是可选的独立消息服务。只读接线员不随之获得发送权限。

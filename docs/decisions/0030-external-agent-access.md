# 0030 — 外部 Agent 接入:CLI + Skill

- Status: Accepted
- Date: 2026-12-16
- Amends: [0029](./0029-cognitive-contract.md) §4 原则 1(仅限外部 Agent 场景)

## Context

[ADR-0003](./0003-wedge-pivot-ai-memory-layer.md) 把"任何 AI 工具都能检索用户的知识库"定为破局点,原计划阶段三以 MCP server 实现。现实中用户更习惯在独立的官方 Agent(Claude Code、Codex、Antigravity 等)里工作,而不是 knowlet 内置聊天。这些 Agent 都能跑 shell,也都支持开放的 Agent Skills 格式(`SKILL.md`)。Obsidian 在 2026 年走了同一条路:1.12 推出官方 CLI,11 月发布基于 Agent Skills 的官方连接器。

knowlet 已有 CLI([ADR-0008](./0008-cli-parity-discipline.md) 要求每个 UI 能力都有 CLI 入口),桌面版也已内置完整 CLI 二进制,但它是给人用的:输出是表格、部分命令要交互、只认当前目录或环境变量里的 vault,且缺少搜索 / 读 / 写单篇笔记这几个最基本的命令。

## Decision

### 1. 接口形态:CLI + Skill,MCP 往后放

外部 Agent 通过 `knowlet` CLI 读写知识库,knowlet 附带一份 `SKILL.md` 教 Agent 怎么用。CLI 直接读写 vault 文件,**不依赖 App 运行**(这一点与 Obsidian 的 CLI 不同)。App 开着时通过审计日志游标感知外部改动并刷新界面:只有其它进程(CLI、Agent)写入的事件才算,App 自己的自动保存不会触发刷新。MCP 入口留到以后,工具注册表本来就是 MCP 风格的 schema,届时成本很低。

### 2. 面向机器的输出契约

- 数据层命令都支持 `--json`:成功时 stdout 只有一个 JSON 文档;失败时 stderr 输出 `{"error": {"code", "message", "hint"}}`,退出码非 0。
- `--json` 模式下不出现交互提示;需要确认的破坏性操作缺少 `--yes` 时直接报 `confirmation_required`,不挂起。
- JSON 里始终给完整 ID。

### 3. 写入契约(修订 ADR-0029 原则 1)

原则 1 要求"AI 产物先进 `drafts/`,不直接写 `notes/`"。对外部 Agent,改为**直接写,但留痕**:

- 用户在外部 Agent 的对话里看过内容并明确要求写入,这本身就是"人过最后一个字节";Skill 要求 Agent 只在用户明确要求时写。
- Agent 写入的笔记打来源标记:新建 `_origin: ai-drafted`,修改 `_origin: ai-revised`,并记录 `_origin_agent`。这是原则 8 规划过的字段,首次落地。
- 审计日志记 `actor: llm` 并附 Agent 名;覆盖已有笔记前照常备份([ADR-0018](./0018-data-durability.md))。
- 用户之后在 App 里改了这篇笔记的标题或正文,标记即清除:人已经过了一遍。历史仍在审计日志和备份里。
- CLI 拒绝改写 frontmatter 已损坏的笔记(改写会丢掉标题、标签和自定义属性),也拒绝用空内容覆盖正文(多半是管道或 heredoc 出错),除非显式 `--allow-empty`。
- Agent 身份来源:`--agent` 参数 > `KNOWLET_AGENT` 环境变量 > 自动识别(`CLAUDECODE=1` → `claude-code`)。

App 内置 AI 的写入路径不变,仍按原则 1 走草稿 / diff 确认。

### 4. 首版范围

先把数据层做完整:检索、阅读、新建 / 修改、整理、草稿、卡片、标签、图谱、用户档案。依赖 knowlet 自身模型的命令(discuss、check-note、URL 摘要、挖掘、digest)照常可用,但不纳入机器输出契约,Skill 也不主推:外部 Agent 自己就是模型。

### 5. 分发

- 桌面版设置页提供"安装 knowlet 命令"(写一个指向 App 内置 CLI 的脚本到 `~/.local/bin/knowlet`)和"为 Agent 安装 Skill"。
- CLI 找 vault 的顺序:`KNOWLET_VAULT` → 当前目录向上 → 桌面版最近打开的 vault。最后一步只在 App 安装的 `knowlet` 命令里生效(它设置 `KNOWLET_DESKTOP_RECENT_VAULTS`):开发者在仓库里 `uv run knowlet …` 不能悄悄写进用户的真实知识库。
- 内置 CLI 从 PyInstaller onefile 改为 onedir,去掉每次调用的解压开销。

## Consequences

- knowlet 成为用户所有 AI 工作流共享的长期记忆,而不只是 App 内置聊天能用的知识库。
- 写入安全靠三层兜底:Agent 端的授权确认、来源标记 + 审计日志、覆盖前备份。CLI 本身无法验证"用户是否真的要求了",这是有意接受的取舍。
- 新增的命令要同时维护人类输出和 JSON 输出,后续新增数据层命令也要遵守第 2 条。

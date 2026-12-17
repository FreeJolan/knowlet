# 外部 Agent 接入:CLI + Skill — 设计与进度

决策见 [ADR-0030](../decisions/0030-external-agent-access.md)。本文是该阶段的路径清单(范围契约)和进度追踪。

**问题定义**(用户 2026-12-16 确认):让用户惯用的外部 AI Agent(Claude Code、Codex、Antigravity 等)能像用户本人一样检索、阅读和整理 knowlet 里的知识,使 knowlet 成为用户所有 AI 工作流共享的长期记忆,而不只是 App 内置聊天才能用的知识库。

## 先例

- **VS Code**:命令面板里的 *Shell Command: Install 'code' command in PATH*,把 App 包里自带的 CLI 链到 PATH。共同点:CLI 随 App 分发,在 App 里一键装进 PATH。
- **Obsidian 1.12 CLI + obsidian-skills(2026-11)**:设置里打开开关即注册 `obsidian` 命令;官方以 Agent Skills 格式给 Claude Code / Codex / Antigravity 提供连接器。共同点:同一个问题(本地知识库 + 外部 Agent),同一个解法形态。差异:Obsidian 的 CLI 必须连着运行中的 App,失败也返回退出码 0;knowlet 的 CLI 不依赖 App,失败返回非 0。
- **gh CLI**:`--json` 输出结构化结果,是 Agent 友好输出的事实标准。

## 依赖选择

| 逻辑 | 选择 | 考虑过的包 |
|---|---|---|
| 命令行框架 | 沿用 typer | typer 0.25.1(锁定版本;最新 0.29.3,2026-11-26) |
| JSON 输出 | 标准库 `json` | rich 15.0.0 `print_json`(已有依赖):带颜色和缩进,是给人看的,不用 |
| Skill 安装 | 自己实现(复制一个目录) | npm `skills` 1.11.0(2026-12-14):需要 Node 运行时,桌面版只带 Python,不用 |
| 感知外部改动 | 审计日志游标(O(1)) | watchdog 6.0.0(已有依赖;最新 7.1.1,2026-11-21):要常驻线程,且只能感知文件,不用 |
| 冷启动 | PyInstaller onedir | pyinstaller 6.20.0(构建脚本锁定;最新 6.22.3,2026-09-12) |

## 路径清单

标记:□ 未完成 ☑ 完成 ✓ 已实测 ⏸ 推迟

### Agent 通过 CLI

```
P1  定位 vault — 任意目录下运行,自动找到桌面版当前 vault;`vault current` 说明来源
    分支:哪里都找不到 → vault_not_found + 提示,退出码 2
    ☑ implemented   ☑ tested   ✓ dogfooded
P2  搜索 — `search <q> --json` 返回完整 ID、标题、文件夹、片段
    分支:空查询 → invalid_input;无结果 → 空数组
    ☑ implemented   ☑ tested   ✓ dogfooded
P3  阅读 — `notes show <id|前缀> --json`
    分支:不存在 → not_found(1);前缀撞了 → ambiguous_id(2) 并列出候选
    ☑ implemented   ☑ tested   ✓ dogfooded
P4  新建 — `notes new --title … --body-file - [--folder --tag --kind --agent] --json`
    落盘 + 索引 + 同步记账 + 来源标记 + 审计 actor=llm
    分支:空标题 / 文件夹越界 → invalid_input,什么都不写
    ☑ implemented   ☑ tested   ✓ dogfooded
P5  修改 — `notes update <id> (--body-file | --append …) [--base-updated-at] --json`
    分支:基准时间对不上 → conflict,什么都不写;改前自动备份
    ☑ implemented   ☑ tested   ✓ dogfooded
P6  浏览 — `ls --json [--folder --all]`、`notes folders`、`tags list/show`、`notes backlinks`
    分支:文件夹不存在 → not_found
    ☑ implemented   ☑ tested   ✓ dogfooded
P7  整理 — `notes mv / mkdir / rnfolder / mvfolder / rmfolder / delete / restore / trash --json`
    分支:非交互下删除缺 --yes → confirmation_required,不挂起;restore 撤销删除
    ☑ implemented   ☑ tested   ✓ dogfooded
P8  草稿 — `drafts list / show / new / commit / reject --json`
    分支:reject 进归档,可恢复
    ☑ implemented   ☑ tested   ✓ dogfooded
P9  卡片 — `cards new / due / show / rate --json`
    分支:卡片不存在 → not_found;评分非法 → invalid_input
    ☑ implemented   ☑ tested   ✓ dogfooded
P10 用户档案 — `user show --json`、`user set --body-file -`
    分支:档案不存在 → exists: false
    ☑ implemented   ☑ tested   ✓ dogfooded
P11 安装 Skill — `agent install [--target]`、`agent status`、`agent uninstall`
    分支:目标位置已有同名但非 knowlet 管理的 Skill → 拒绝覆盖
    ☑ implemented   ☑ tested   ✓ dogfooded
```

### 用户在 App 里

```
P12 一键安装命令 — 设置 → Agent 接入 → 安装 knowlet 命令
    分支:~/.local/bin 不在 PATH → 显示怎么加;卸载
    PATH 检查要跑用户的登录 shell(实测可达 7 s),单独请求,不挡状态和按钮
    ☑ implemented   ☑ tested   ✓ dogfooded
P13 一键安装 Skill — 同一页,按 Agent 安装 / 卸载,显示是否过期
    分支:卸载;App 升级后 Skill 版本落后 → 提示更新
    ☑ implemented   ☑ tested   ✓ dogfooded
P14 实时看到外部改动 — App 开着,Agent 新建 / 修改笔记,几秒内出现在文件树和编辑器里
    分支:编辑器里有未保存的改动 → 沿用现有冲突提示,不丢数据
    ☑ implemented   ☑ tested   ✓ dogfooded
P15 来源标记可见 — 打开 Agent 写的笔记,标题区显示"由 Claude Code 写入"
    分支:用户改了标题或正文 → 标记消失,frontmatter 同步清除
    ☑ implemented   ☑ tested   ✓ dogfooded
P16 冷启动 — 通过安装的命令调用,单次 < 1.5 s(onefile 实测 3.8–5.4 s)
    ☑ implemented   ☑ tested   ✓ dogfooded
```

### 路径 × 测试(E.1)

```
P1  tests/test_agent_cli.py:95, :101, :124, :644
P2  tests/test_agent_cli.py:137, :150, :155
P3  tests/test_agent_cli.py:163, :172, :177, :540, :555
P4  tests/test_agent_cli.py:193, :226, :234, :242, :250
P5  tests/test_agent_cli.py:262, :279, :289, :306, :321, :333, :341, :580, :595
P6  tests/test_agent_cli.py:350, :360, :365, :373
P7  tests/test_agent_cli.py:389, :396, :412, :427, :626, :673
P8  tests/test_agent_cli.py:439, :462
P9  tests/test_agent_cli.py:472, :482, :662
P10 tests/test_agent_cli.py:495, :635
P11 tests/test_agent_access.py:47, :58, :80, :89, :329
P12 tests/test_agent_access.py:115, :143, :152, :261, :286, :320
    frontend/scripts/e2e/agent-access.mjs:232, :278, :311
P13 tests/test_agent_access.py:261
    frontend/scripts/e2e/agent-access.mjs:263, :289
P14 tests/test_agent_access.py:201, :214, :230
    frontend/scripts/e2e/agent-access.mjs:82, :120, :148
P15 tests/test_agent_access.py:239
    frontend/scripts/e2e/agent-access.mjs:110, :135
P16 实测(打包后的 onedir CLI):真实 vault 副本上每条命令 0.33-0.45 s;测试版 App 在虚拟机里装好的 `knowlet` 命令 0.37 s
JSON 契约兜底 tests/test_agent_cli.py:606, :614
App 后端 tests/test_agent_cli.py:520(`knowlet web` 永远以用户身份写入)
```

dogfood:真实 vault 副本(先删同步凭证)上跑了读 / 追加 / 新建 / 删除 / 恢复 / 搜索,原有 frontmatter 字段一个不少、正文原样保留、覆盖前有备份,原 vault 文件未被触碰;测试版 App 在 jotlet-test 虚拟机里走通了安装命令 / 安装 Skill / Agent 新建笔记出现在文件树 / 来源标记 / 打开中的笔记被 Agent 追加后自动刷新。

### 推迟

- ⏸ 依赖 knowlet 模型的命令(discuss、check-note、URL 摘要、挖掘、digest、quiz)的 JSON 输出:ADR-0030 §4,外部 Agent 自己就是模型。
- ⏸ MCP 入口:ADR-0030 §1。
- ⏸ 收藏、模板管理、快捷操作、附件、digest 条目的 CLI:不属于首版数据层核心,Agent 用不到或已有替代路径。

## 人设走查

- **新用户 × P1/P12/P13**:装了 App,想在 Claude Code 里用。设置页要一句话说清这是干什么的,装完给一句可以直接复制给 Agent 的示例。卡点:`~/.local/bin` 不在 PATH,装完命令找不到 → 状态里必须检测并给出修复办法。
- **小红 × P2–P10/P14/P15**:让 Claude Code "找找我上周关于 X 的笔记"→ 搜索 + 阅读。卡点:Agent 用错 vault → Skill 要求先 `vault current` 并告诉用户用的是哪个库。让 Agent "把这段总结存进 knowlet"→ App 里要立刻看得到(P14),还要分得清哪篇是 Agent 写的(P15)。
- **小张 × P5/P7/P8/P9/P16**:"把今天的会议记录追加到周记"→ `--append`,不用整篇重写;"把 inbox 文件夹按主题归档"→ 连续几十次 `mv`,冷启动必须快(P16),且 JSON 里必须是完整 ID,避免前缀撞车。

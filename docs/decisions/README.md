# Architecture Decision Records (ADR)

> [English](./README.en.md) | **中文**

本目录记录 Knowlet 项目重要的架构与产品决策。每条 ADR 一旦合入即视为不可变,后续若被推翻,新增一篇并在新 ADR 中声明 `Supersedes: NNNN`。

## 目录

<!-- 新增 ADR 时同步更新此处索引 -->

- [0002 — 三条核心原则](./0002-core-principles.md)
- [0003 — Wedge 破局点修订:AI 长期记忆层 + 减负型 PKM](./0003-wedge-pivot-ai-memory-layer.md)
- [0004 — AI 编排 + 原子执行(AI compose, code execute)](./0004-ai-compose-code-execute.md)
- [0005 — LLM 接入策略](./0005-llm-integration-strategy.md)
- [0006 — 数据存储与同步策略](./0006-storage-and-sync.md)
- [0008 — CLI / UI 平价开发纪律](./0008-cli-parity-discipline.md)
- [0009 — Mining tasks 与 drafts](./0009-mining-tasks-and-drafts.md)
- [0010 — i18n 策略](./0010-i18n.md)
- [0011 — Web UI 重设计:笔记软件本位 + Focus Modes](./0011-web-ui-redesign.md)
- [0012 — 笔记本位 / AI 是可选增强](./0012-notes-first-ai-optional.md)
- [0013 — 知识管理契约 / 碎片化治理三层框架](./0013-knowledge-management-contract.md)
- [0014 — 笔记考试模式 / Scope-driven 主动召回](./0014-note-quiz-mode.md)
- [0015 — Hover quote / 选区引用 / 来源胶囊](./0015-hover-quote-and-source-citations.md)
- [0016 — URL Capture · 浏览习惯 → 笔记入口](./0016-url-capture.md)
- [0017 — Web Search 工具(LLM-callable)](./0017-web-search.md)
- [0018 — 数据耐久性契约](./0018-data-durability.md)
- [0019 — Frontend stack:React 19 + Vite + TS + Tailwind + shadcn/ui](./0019-frontend-stack.md)
- [0020 — Backend Python discipline:mypy strict + ruff strict + CI](./0020-backend-python-discipline.md)
- [0021 — Knowledge-base-first roadmap(实施顺序)](./0021-knowledge-base-first-roadmap.md)
- [0022 — 产品阶段:开发期 / 灰度期 / 上线期](./0022-product-lifecycle-phases.md)
- [0023 — LLM Wiki 对比 + 吸纳 7 特性](./0023-llm-wiki-comparison-and-takeaways.md)
- [0024 — AI 协助边界 + 系统 prompt 分层架构](./0024-ai-assist-envelope.md)
- [0025 — 快捷操作 vs 工作流:两种叙事 + 共享 runner](./0025-quick-actions-and-workflows.md)
- [0026 — Command palette:一个对话框 × 两个前缀模式](./0026-command-palette-prefix-mode.md)
- [0027 — 多设备同步:Google Drive API as remote authority](./0027-sync-via-drive-api.md)
- [0028 — AI 输出质量机制契约](./0028-ai-quality-mechanism.md)
- [0029 — knowlet 的认知契约](./0029-cognitive-contract.md)
- [0030 — 外部 Agent 接入:CLI + Skill](./0030-external-agent-access.md)

历史 / 已不代表当前方向的 ADR 见 [`archive/`](./archive/)。

## ADR 模板

```markdown
# NNNN — 标题

- Status: Accepted | Proposed | Superseded by NNNN
- Date: YYYY-MM-DD

## Context
做这个决策时面临的问题与背景。

## Decision
最终选择了什么。

## Consequences
带来的好处、代价与后续约束。
```

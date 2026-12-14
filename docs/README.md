# 文档中心

`docs/` 目录按功能分区整理，方便查阅。历史上的设计稿与计划稿已清理（它们描述的实现多数已被重构），**现行文档以本页为准**。

## 目录索引

### 架构

- [`ARCHITECTURE.md`](./ARCHITECTURE.md)：分层架构图与规模实测（v4.7.0 校对；§10 为现状更新）
- 图：`architecture-overview.svg` / `architecture-overview.png`（由 `.opencode/scripts/gen_architecture_svg.py` 生成）

> 更细的开发者规范在仓库根 [`../CLAUDE.md`](../CLAUDE.md)（`AGENTS.md` 是其逐字节镜像）。

### 使用指南

- [`guides/getting-started.md`](./guides/getting-started.md)：新手完全指南（安装 → 第一本书，手把手）
- [`guides/commands.md`](./guides/commands.md)：Skill 命令与 CLI 子命令速查
- [`guides/custom-style-prompts.md`](./guides/custom-style-prompts.md)：自定义文风提示词与约束层级
- [`guides/rag-and-config.md`](./guides/rag-and-config.md)：RAG 检索链路、环境变量与配置
- [`guides/genres.md`](./guides/genres.md)：37 个题材模板与复合题材规则
- [`guides/changes-tour.md`](./guides/changes-tour.md)：`changes` 变更审计命令导览（list / diff / audit / trace）
- [`guides/consistency-and-audit.md`](./guides/consistency-and-audit.md)：一致性校验与审计（ssot verify / canon / run-log）
- [`guides/pitfalls.md`](./guides/pitfalls.md)：这个项目反复踩的七类坑（维护者必读）

### 运维

- [operations/release-token.md](./operations/release-token.md)：自动发版开关 `SEMVER_PUSH_TOKEN`（为什么需要、怎么建、怎么验证、常见故障）
- [operations/auto-fix-workflow.md](./operations/auto-fix-workflow.md)：自动修复问题章节工作流（heal / delete-chapters / override / ssot verify）

### 记忆系统

- [`memory/long-term-memory-architecture-v2.md`](./memory/long-term-memory-architecture-v2.md)：长期记忆架构说明

### 研究与外部方案

- [`research/long-term-memory-research-report.md`](./research/long-term-memory-research-report.md)：长期记忆论文与开源方案调研
- [`research/storyteller-paper-summary.md`](./research/storyteller-paper-summary.md)：STORYTELLER 论文总结
- [`research/2026-04-14-ui-ux-pro-max-skill-architecture-research.md`](./research/2026-04-14-ui-ux-pro-max-skill-architecture-research.md)：UI/UX skill 架构调研

### Specs

- [specs/plugin-runtime-hardening-spec.md](./specs/plugin-runtime-hardening-spec.md)：插件运行时加固规范（写保护）
- [specs/user-prompts-folder-spec.md](./specs/user-prompts-folder-spec.md)：用户提示词目录规范

### Plans

- [plans/architecture-hardening-v1.md](./plans/architecture-hardening-v1.md)：架构加固 v1（8 项全部完成：事件 upcaster / verify 方向 / upsert 保列 / 投影快照 / 证据审计 / mixin 拆分 / 多样本审查 / 阈值文档）

## 分类原则

- `guides/`：使用者需要查阅的命令、配置、题材说明
- `memory/`：长期记忆架构说明
- `research/`：论文总结与外部方案调研（参考资料，不是现行实现描述）
- `specs/`：仍被测试或现行功能引用的规范
- `plans/`：近期架构加固计划与进度记录

### 已清理的历史文档（2026-12）

以下内容已过期，从工作树删除（需要时可在 git 历史中找回）：

- `superpowers/`（约 57 份 2026-04～06 的 plan / spec 历史档案）——其中描述的实现细节多数已被重构
- `architecture/`（2026-04～06 的旧架构分析、诊断/审查报告与 HTML 原型）——现行架构见 `ARCHITECTURE.md`
- `operations/architecture-review-2026-05-25.md`、`operations/2026-09-16-upstream-sync-merge.md`——一次性审查/合并记录
- `specs/review-polish-refactor-spec.md`——已实施的重构方案（决策记录）

## OpenCode 宿主适配

本项目**只适配 OpenCode 2.x**（V2-only；1.x 已不支持，继续用 1.x 请用 v3.1.x 及更早版本）。适配面包括：

| 资产 | 位置 |
|------|------|
| 项目配置 | `.opencode/opencode.json` |
| 写保护插件（V2 `execute.before` 运行时钩子） | `.opencode/plugins/write-guard.js` |
| 只读诊断斜杠命令 | `.opencode/commands/wn-*.md` |
| Agent 权限（v2 `permissions:`） | `.opencode/agents/*.md` |
| 项目说明 | `AGENTS.md`（由 `CLAUDE.md` 经 `sync-agents-md` 镜像） |

DeepSeek Harness 原生化由上游 `lingfengQAQ/webnovel-writer` 的 v8 分支负责，
本仓库不再维护 DSH 适配层。详见 [`../CLAUDE.md`](../CLAUDE.md) 的
"OpenCode Integration" 一节。

## 推荐阅读顺序

1. 先看 [`../README.md`](../README.md) 了解安装与基本使用
2. 新手直接走 [`guides/getting-started.md`](./guides/getting-started.md)
3. 再看 [`ARCHITECTURE.md`](./ARCHITECTURE.md) 了解整体架构
4. 需要配置检索时看 [`guides/rag-and-config.md`](./guides/rag-and-config.md)
5. 需要使用命令时看 [`guides/commands.md`](./guides/commands.md)
6. 系统运行健康状态用 `preflight` 和 `status` 命令诊断，详见 [commands.md](./guides/commands.md) 运维子命令

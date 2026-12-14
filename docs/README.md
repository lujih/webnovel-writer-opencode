# 文档中心

`docs/` 目录按功能分区整理，方便查阅。

## 目录索引

### 架构

- [`ARCHITECTURE.md`](./ARCHITECTURE.md)：分层架构图与规模实测（v4.2.0 快照；现行数字见文末「现状更新」）
- [`architecture/overview.md`](./architecture/overview.md)：系统架构、Agent 分工、Story System 设计
- [`architecture/current-system-diagnosis.md`](./architecture/current-system-diagnosis.md)：当前系统状态诊断
- [architecture/system-architecture.md](./architecture/system-architecture.md)：详细系统架构与模块说明
- [architecture/scripts-backend-flow.md](./architecture/scripts-backend-flow.md)：`.opencode/scripts` 后端脚本流程梳理（双入口、数据流、模块清单）
- [architecture/frontend-backend-collab-review.md](./architecture/frontend-backend-collab-review.md)：前后端协作审查报告（写作/审查/Dashboard/初始化/SSOT 逐流程分析）
- [architecture/writing-workflow-analysis.md](./architecture/writing-workflow-analysis.md)：写作工作流详细分析报告（4 阶段 + 6 Agent + 数据流）
- [architecture/workflow-review-report.md](./architecture/workflow-review-report.md)：工作流审查报告（6 严重 + 23 中等 + 15 低）
- [architecture/story-system-phase4.md](./architecture/story-system-phase4.md)：Story System Phase 4 设计
- [architecture/story-system-phase5.md](./architecture/story-system-phase5.md)：Story System Phase 5 设计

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

- [operations/architecture-review-2026-05-25.md](./operations/architecture-review-2026-05-25.md)：2026-05 分层架构审查报告与修复计划
- [operations/auto-fix-workflow.md](./operations/auto-fix-workflow.md)：自动修复工作流
- [operations/release-token.md](./operations/release-token.md)：自动发版开关 `SEMVER_PUSH_TOKEN`（为什么需要、怎么建、怎么验证、常见故障）
- [operations/2026-09-16-upstream-sync-merge.md](./operations/2026-09-16-upstream-sync-merge.md)：2026-09 上游同步合并记录（#130/#131/#125 三笔 fix + P0/P1/P2 五项审查修复）

### 记忆系统

- [`memory/long-term-memory-architecture-v2.md`](./memory/long-term-memory-architecture-v2.md)：长期记忆架构说明

### 研究与外部方案

- [`research/long-term-memory-research-report.md`](./research/long-term-memory-research-report.md)：长期记忆论文与开源方案调研
- [`research/storyteller-paper-summary.md`](./research/storyteller-paper-summary.md)：STORYTELLER 论文总结
- [`research/2026-04-14-ui-ux-pro-max-skill-architecture-research.md`](./research/2026-04-14-ui-ux-pro-max-skill-architecture-research.md)：UI/UX skill 架构调研

### Specs

- [specs/user-prompts-folder-spec.md](./specs/user-prompts-folder-spec.md)：用户提示词目录规范
- [specs/plugin-runtime-hardening-spec.md](./specs/plugin-runtime-hardening-spec.md)：插件运行时加固规范（写保护）
- [specs/review-polish-refactor-spec.md](./specs/review-polish-refactor-spec.md)：审查/润色环节重构规范
- [`superpowers/README.md`](./superpowers/README.md)：架构 spec 与设计文档导航
- [superpowers/specs/2026-05-25-inkos-inspired-improvements-design.md](./superpowers/specs/2026-05-25-inkos-inspired-improvements-design.md)：inkOS 借鉴改进设计文档
- [superpowers/specs/2026-06-06-dashboard-development-roadmap.md](./superpowers/specs/2026-06-06-dashboard-development-roadmap.md)：看板发展规划（Phase 4-11，含实施状态）

### Plans

- [superpowers/plans/2026-05-25-inkos-inspired-improvements-plan.md](./superpowers/plans/2026-05-25-inkos-inspired-improvements-plan.md)：inkOS 借鉴改进实现计划
- [superpowers/plans/2026-05-25-dashboard-evolution-plan.md](./superpowers/plans/2026-05-25-dashboard-evolution-plan.md)：看板演进实现计划（Phase 1-3，已完成）
- [superpowers/plans/2026-06-07-original-project-sync-plan.md](./superpowers/plans/2026-06-07-original-project-sync-plan.md)：原项目同步计划（P0 已完成，P1/P3 待执行）
- [superpowers/plans/2026-06-07-p1-p3-detailed-plan.md](./superpowers/plans/2026-06-07-p1-p3-detailed-plan.md)：P1/P3 详细实施计划
- [superpowers/plans/2026-06-08-project-phase-sync-plan.md](./superpowers/plans/2026-06-08-project-phase-sync-plan.md)：project_phase.py 同步计划
- [plans/architecture-hardening-v1.md](./plans/architecture-hardening-v1.md)：架构加固 v1（8 项全部完成：事件 upcaster / verify 方向 / upsert 保列 / 投影快照 / 证据审计 / mixin 拆分 / 多样本审查 / 阈值文档）

## 分类原则

- `architecture/`：系统结构与技术架构
- `guides/`：使用者需要查阅的命令、配置、题材说明
- `memory/`：长期记忆架构说明
- `research/`：论文总结与外部方案调研
- `specs/`：具体功能的设计规范
- `plans/`：近期的架构加固计划与进度记录（如 `architecture-hardening-v1.md`）
- `superpowers/`：架构 spec 与历史设计/计划文档（**历史记录，不随代码回改**）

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
3. 再看 [`architecture/overview.md`](./architecture/overview.md) 了解整体架构
4. 需要配置检索时看 [`guides/rag-and-config.md`](./guides/rag-and-config.md)
5. 需要使用命令时看 [`guides/commands.md`](./guides/commands.md)
6. 系统运行健康状态用 `preflight` 和 `status` 命令诊断，详见 [commands.md](./guides/commands.md) 运维子命令

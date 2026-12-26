# 架构图

> 基于当前代码（v4.2.0 快照，后在 v4.7.0 校对关键数字）实测生成，不是设计意图的复述。
> 文中数字均可在仓库内复核；与 `CLAUDE.md` 不一致处已在 §7 逐条标注，v4.7.0 之后的变化见 §10。

![架构总览](architecture-overview.svg)

> 上图由 `.opencode/scripts/gen_architecture_svg.py` 生成（纯 Python 拼 SVG，不依赖 mermaid / graphviz / matplotlib）。
> 下方各节是**同一系统的分层拆解**，按需查阅；每张图是 Mermaid 源码，GitHub / VS Code 可直接渲染。

---

## 1. 系统全景

```mermaid
flowchart TB
    subgraph HOST["宿主层 · OpenCode 2（唯一目标运行时）"]
        direction LR
        U["作者<br/>（TUI / 自然语言）"]
        SK["16 skills<br/>.opencode/skills/"]
        AG["6 agents<br/>.opencode/agents/"]
        CM["7 斜杠命令<br/>.opencode/commands/"]
        PL["1 插件 write-guard.js<br/>execute.before 运行时兜底"]
    end

    subgraph CFG["配置与权限"]
        C1["opencode.json<br/>7 条 edit deny + external_directory: ask"]
        C2["6 agents 各自 permissions<br/>deny-all 后逐条放行"]
    end

    subgraph EXEC["执行层 · Python"]
        CLI["webnovel.py 统一入口<br/>44 顶层命令 / 70 add_parser"]
        MOD["data_modules/ · 82 模块<br/>六层流水线（见 §2）"]
    end

    subgraph DATA["数据层 · 每本书独立"]
        direction LR
        D1[(".webnovel/<br/>state.json · index.db<br/>vectors.db · memory_scratchpad.json<br/>projection_log.jsonl")]
        D2[(".story-system/<br/>events/ · commits/<br/>chapters/ · reviews/<br/>volumes/ · canon_locks.json")]
        D3[("正文 · 大纲 · 设定<br/>story/ · 大纲/ · 设定/")]
    end

    subgraph UI["面板层"]
        API["FastAPI · app.py 2643 行<br/>50+ GET + 编辑/批量端点"]
        FE["React 19 + ECharts<br/>12 个页面 · 9 个前端测试文件"]
    end

    U --> SK
    U --> CM
    SK -->|"调用"| CLI
    SK -->|"委派"| AG
    AG -->|"读写"| DATA
    CM -->|"!\`shell\` 块注入 CLI 输出"| CLI
    CLI --> MOD
    MOD <--> D1
    MOD <--> D2
    MOD <--> D3
    PL -.->|"拦截对 SSOT 文件的写"| DATA
    C1 -.->|"权限判定阶段拦截"| DATA
    C2 -.->|"子 agent 独立规则集"| DATA
    API --> MOD
    FE --> API
```

**三层写保护**（`write-guard` 不是唯一防线，而是第三层）：

| 层 | 机制 | 作用范围 |
|---|---|---|
| ① 顶层 `permissions` | `opencode.json` 7 条 `edit` deny | 主 agent 也受约束，模型在权限判定阶段就看不到那些 edit |
| ② agent `permissions` | 6 个 agent 各自规则集 | 子 agent 用**自己的**规则集，不是父集的子集 |
| ③ 运行时插件 | `write-guard.js` 的 `execute.before` | 绕过权限配置直接调工具也拦得住 |

---

## 2. 六层数据流

```mermaid
flowchart LR
    subgraph L1["① Knowledge"]
        K1["references/<br/>24 个文件<br/>CSV 表 + MD 参考"]
        K2["BM25 检索<br/>reference_search.py"]
    end

    subgraph L2["② Reasoning"]
        R1["genres/<br/>6 个题材目录<br/>35 份题材参考 md"]
        R2["genre_profile_builder.py"]
        R3["context_ranker.py<br/>反模式排序"]
    end

    subgraph L3["③ Contract"]
        S1["MASTER_SETTING.json<br/>（SSOT）"]
        S2["story_system_engine.py<br/>story_contracts.py<br/>runtime_contract_builder.py"]
        S3["override_contract_engine.py<br/>版本化规则演进"]
    end

    subgraph L4["④ Context"]
        X1["context_manager.py 848 行<br/>+ context_sources.py 486 行<br/>_build_pack()"]
        X2["context_weights.py<br/>TEMPLATE_WEIGHTS"]
        X3["memory/orchestrator.py<br/>working / episodic / semantic"]
    end

    subgraph L5["⑤ Commit"]
        M1["review_pipeline.py<br/>代码检查 + LLM 6 维"]
        M2["review_schema.py · 826 行<br/>CED 三口径 + 19 子类型"]
        M3["chapter_commit_service.py · 541 行<br/>build_commit() → apply_projections()"]
        M4["canon_locks.py<br/>允许值集合比对"]
    end

    subgraph L6["⑥ Projection"]
        P1["state_projection_writer.py"]
        P2["index_projection_writer.py"]
        P3["summary_projection_writer.py"]
        P4["memory_projection_writer.py"]
        P5["vector_projection_writer.py"]
    end

    L1 --> L2 --> L3 --> L4 --> L5 --> L6
    K1 --> K2 --> X1
    R2 --> X1
    S2 --> X1
    X2 --> X1
    X3 --> X1
    M1 --> M2 --> M3
    M4 -->|"冲突即 rejected"| M3
    M3 --> P1 & P2 & P3 & P4 & P5
```

**层间产物**：每层把结果交给下一层，同时落盘留痕——`runtime/chapter-NNN.context.json`（上下文全文）与 `.trace.json`（段落取舍决策），供事后解释"AI 当时看到了什么"。

---

## 3. 写一章：端到端时序

```mermaid
sequenceDiagram
    autonumber
    participant A as 作者
    participant SK as skill<br/>webnovel-write
    participant CA as context-agent
    participant CM as context_manager
    participant LLM as 主模型
    participant RV as reviewer（单次调用，6 维度）
    participant CC as chapter_commit_service
    participant CL as canon_locks
    participant RT as event_projection_router
    participant W as 5 个 writer
    participant FS as 磁盘

    A->>SK: 「写第 N 章」
    SK->>CA: 委派上下文收集
    CA->>CM: build_context(N)
    CM->>FS: 读 state.json / index.db / 合同 / 记忆 / 关系
    CM-->>CA: context pack（含 meta.memory_stats）
    CA-->>SK: 结构化上下文摘要

    SK->>LLM: 起草正文（含 reader_signal 警戒段）
    LLM-->>SK: 章节草稿

    SK->>SK: 自检占位符 / 章纲节点覆盖
    SK->>RV: 一次调用审查 6 个维度
    RV-->>SK: issues[]（severity + error_type + evidence）
    SK->>FS: review_metrics（CED 三口径 + 分类计数）

    SK->>CC: chapter-commit
    CC->>CL: detect_conflicts(accepted_events)
    alt 违背锁定
        CL-->>CC: 冲突明细 → rejected
    else 通过
        CL-->>CC: 无冲突
    end
    CC->>CC: build_commit()<br/>技术故障才拒章（语义问题降级为 review_flags）
    CC->>RT: required_writers(payload)
    RT-->>CC: [state, index, summary, memory, vector]
    CC->>W: 依次投影
    W->>FS: state.json / index.db / summary / memory / vectors
    CC->>FS: commits/chapter_NNN.commit.json<br/>events/*.event.json<br/>projection_log.jsonl
    CC-->>A: accepted / rejected + 明细
```

**门禁分层的关键语义**：只有**技术故障**拒章——章纲节点缺失、实体消歧未决、审查输出不可解析、违背 canon lock。LLM 报的 blocking 级**语义问题**降级为 `review_flags`（`triage: null` 待仲裁），因为"语义有争议"与"技术上无法入库"不是一回事。

---

## 4. SSOT 与投影

```mermaid
flowchart TD
    subgraph SRC["事件源"]
        E0["publish_event()<br/>唯一写入口"]
        E1["10 种 StoryEvent<br/>character_state_changed · relationship_changed<br/>world_rule_revealed · world_rule_broken<br/>power_breakthrough · artifact_obtained<br/>promise_created · promise_paid_off<br/>open_loop_created · open_loop_closed"]
        E2["chapter_committed<br/>（commit 层封装事件）"]
    end

    subgraph LOG["事件日志"]
        L1[(".story-system/events/<br/>*.event.json")]
        L2[("SQLite story_events 表")]
    end

    subgraph DERIVE["派生"]
        V["ssot_enforcer.py · 1276 行<br/>verify_consistency() 检漂移<br/>rebuild_state_json() 确定性回放"]
        P["state_projection_writer.py · 490 行<br/>filelock 保护读改写"]
        N["_NON_EVENT_FIELDS 白名单（10 个）<br/>_SPECIAL_MERGE_FIELDS 专用合并<br/>progress / plot_threads / relationships"]
    end

    subgraph OUT["投影产物"]
        O1[("state.json 53 KB")]
        O2[("index.db 917 KB")]
        O3[("vectors.db 10.7 MB")]
        O4[("memory_scratchpad.json 241 KB")]
        O5[("story/*.md<br/>5 份人读投影")]
    end

    E0 --> E1 & E2
    E1 --> L1 --> L2
    E1 --> V
    V -->|"全量回放"| P
    P --> N --> O1
    L2 --> O2
    E1 --> O3 & O4 & O5
```

**`rebuild` 的陷阱**（已修但值得记住）：`rebuild_state_json()` 只回放事件，因此**任何不在 `_NON_EVENT_FIELDS` 白名单里的新顶层字段都会被静默擦除**。这就是 `canon_locks.json` 故意放在 `.story-system/` 而不是 `state.json` 的原因——作者的硬约束不该依赖投影层的记忆。

---

## 5. 模块地图（82 个模块按职责）

```mermaid
flowchart TB
    subgraph ENTRY["入口 / 调度 · 5"]
        a1["webnovel.py · 1109 行<br/>44 命令分发"]
        a2["orchestrate.py<br/>批量写作"]
        a3["skill_runner.py"]
        a4["project_locator.py<br/>根目录解析 6 级优先级"]
        a5["cli_args.py · cli_output.py"]
    end

    subgraph SCHEMA["Schema / 校验 · 8"]
        b1["schemas.py"]
        b2["story_contract_schema.py"]
        b3["story_event_schema.py"]
        b4["chapter_commit_schema.py"]
        b5["amend_proposal_schema.py"]
        b6["artifact_validator.py"]
        b7["state_validator.py"]
        b8["structural_checker.py"]
    end

    subgraph COMMIT["提交链 · 9"]
        c1["chapter_commit_service.py · 541"]
        c2["commit_artifacts.py"]
        c3["event_log_store.py · 246"]
        c4["event_projection_router.py"]
        c5["canon_locks.py · 281"]
        c6["review_schema.py · 826"]
        c7["flag_triage.py"]
        c8["prewrite_validator.py"]
        c9["chapter_delete_service.py"]
    end

    subgraph WRITERS["投影 writer · 5 + 渲染"]
        d1["state_projection_writer.py · 490"]
        d2["index_projection_writer.py"]
        d3["summary_projection_writer.py"]
        d4["memory_projection_writer.py"]
        d5["vector_projection_writer.py"]
        d6["state_projection_renderer.py<br/>story/*.md"]
    end

    subgraph IDX["索引层 · index_manager 1502 行 + 5 mixin"]
        e1["index_chapter_mixin"]
        e2["index_debt_mixin"]
        e3["index_entity_mixin"]
        e4["index_observability_mixin"]
        e5["index_reading_mixin"]
        e6["entity_linker · entity_index_utils"]
    end

    subgraph MEM["记忆 · memory/ 子包"]
        f1["orchestrator"]
        f2["budget · compactor"]
        f3["store · writer · schema · bootstrap"]
        f4["memory_contract · memory_contract_adapter"]
    end

    subgraph AUDIT["审计 / 运维 · 12"]
        g1["state_change_log.py · 736<br/>changes 6 子命令"]
        g2["projection_log.py"]
        g3["ssot_enforcer.py · 1276"]
        g4["doctor.py"]
        g5["effectiveness_stats.py"]
        g6["observability.py"]
        g7["story_runtime_health.py"]
        g8["debt_repair · urgency_utils"]
        g9["placeholder_scanner · entity_cleanup"]
        g10["backup_manager · archive_manager"]
        g11["chapter_rename · debt 相关"]
        g12["workflow_checkpoint · project_phase"]
    end

    subgraph STORY["设定 / 合同 / 规划"]
        h1["story_system_engine · story_contracts"]
        h2["runtime_contract_builder"]
        h3["override_contract_engine · override_ledger_service"]
        h4["narrative_forecast"]
        h5["writing_guidance_builder"]
        h6["story_runtime_sources"]
    end

    subgraph KNOW["知识 / 检索 / 文风"]
        i1["knowledge_query · query_router"]
        i2["rag_adapter · api_client"]
        i3["reference_search（BM25）"]
        i4["genre_profile_builder · genre_aliases"]
        i5["style_sampler · context_ranker · context_weights"]
    end

    subgraph CTX["上下文"]
        j1["context_manager.py · 848<br/>+ context_sources.py · 486"]
        j2["chapter_outline_loader · chapter_paths"]
        j3["extract_chapter_context"]
    end

    subgraph PERSIST["持久化 / 迁移"]
        k1["state_manager · sql_state_manager"]
        k2["migrate_state_to_sqlite"]
        k3["migrate_agents_v2_permissions"]
        k4["sync_agents_md · semver_bump<br/>gen_manifest · check_py311_compat"]
    end

    ENTRY --> COMMIT
    CTX --> COMMIT
    COMMIT --> WRITERS
    WRITERS --> IDX
    CTX --> MEM
    CTX --> KNOW
    CTX --> STORY
    COMMIT --> AUDIT
    AUDIT --> PERSIST
    WRITERS --> PERSIST
    SCHEMA -.-> COMMIT
    SCHEMA -.-> CTX
```

---

## 6. 三条入口汇聚到同一套模块

```mermaid
flowchart LR
    subgraph IN1["① 宿主内（作者日常）"]
        S["16 skills"]
        G["6 subagents"]
    end
    subgraph IN2["② 终端（运维/CI）"]
        C["44 CLI 命令"]
        SH["7 斜杠命令<br/>!\`shell\` 注入"]
    end
    subgraph IN3["③ 浏览器（诊断）"]
        W["12 页面<br/>React + ECharts"]
    end

    subgraph CORE["data_modules/"]
        MOD["82 模块<br/>同一份业务逻辑"]
    end

    S -->|"python webnovel.py"| MOD
    G -->|"python webnovel.py"| MOD
    C --> MOD
    SH --> C
    W -->|"HTTP"| API["FastAPI app.py"]
    API -->|"_ensure_scripts_dir_on_path"| MOD
```

**为什么强调"同一套"**：三条入口若各写一遍逻辑，就会出现"面板显示的和 CLI 算的不一样"。当前实现里 `changes`、`review analytics`、`canon` 三个域都是 CLI 与面板共用同一个函数（`state_change_log.collect_changes`、`review_schema.compute_ced`、`canon_locks.detect_conflicts`）。

---

## 7. 与 `CLAUDE.md` 的不一致（实测，已对齐）

写本图时核对了代码，以下三处文档说法与实现不符——**按代码为准**。v4.7.0 已把前两处改进 `CLAUDE.md`：

| 文档说法 | 实测 | 证据 |
|---|---|---|
| 「回放全部 **16** 事件类型」（已改） | `StoryEvent.event_type` 的 `Literal` 有 **12** 种（2026-12 修复 #33 时补入 `entity_created` / `entity_updated`） | `story_event_schema.py` 的 Literal；`ssot_enforcer.py` 的 `== "..."` 分支去重 |
| 「4 个带 edit 的 agent = 18 条规则」 | 未在本轮复核（依赖 `opencode debug agents` 实机输出，本机无 opencode 二进制） | — |
| `genres/` 是「题材路由」单一层 | 实为 **6 个题材目录**（dog-blood-romance / period-drama / realistic / rules-mystery / xuanhuan / zhihu-short）+ 各目录内题材参考 md（现共 35 份） | `Get-ChildItem .opencode/genres` |

---

## 8. 规模实测（v4.7.0）

| 维度 | 数值 |
|---|---|
| `data_modules/` 模块 | **82** 个 `.py` |
| 最大模块 | `state_manager.py` 1619 行、`rag_adapter.py` 1612 行、`index_manager.py` 1502 行、`ssot_enforcer.py` 1276 行、`webnovel.py` 1109 行（`context_manager.py` 848 行，已拆出 `context_sources.py` 486 行） |
| 后端用例 | **3072**（200 个测试文件 + 3 个辅助模块，4 skipped） |
| 前端 | 12 个页面 / 9 个测试文件（155 用例为 v4.2.0 时点读数，未重新计数） |
| CLI | 44 顶层命令 / 70 `add_parser` |
| 宿主资产 | 16 skills / 6 agents / 7 commands / 1 plugin |
| 真书数据量 | `state.json` 53 KB、`index.db` 917 KB、`vectors.db` 10.7 MB、`memory_scratchpad.json` 241 KB（58 章，v4.2.0 时点读数） |

---

## 9. 一句话概括

**一个以「事件日志」为唯一事实源、以「五路投影」为派生物、以「三层写保护 + 技术/语义分离的门禁」为可信边界的长篇写作系统**——宿主层（skills / agents / commands）负责编排，`data_modules/` 负责全部业务逻辑，三条入口（宿主 / 终端 / 浏览器）共用同一套实现。

---

## 10. 现状更新（v4.7.0）

§1–§8 的数字已按 v4.7.0 校对；以下是 v4.2.0 之后新增/变化的行为（细节以代码与 `CLAUDE.md` 为准）：

- **reviewer**：单次调用完成 6 维度审查（不是 6 路并行）。
- **SSOT**：`StoryEvent` Literal 12 种（含 `entity_created`/`entity_updated`）；新增 `event_upcaster.py`（按 `schema_version` 迁移旧事件，读时转换、不改盘）。
- **verify 方向**：`verify_consistency()` 的漂移带 `direction`/`action`；`foreshadowing` 读 `plot_threads.foreshadowing`（嵌套优先），跨章累积差额建议 `ssot rebuild`；`world_rules`/`reader_promises` 是事件专属字段（state 不持久化 → INFO）。
- **审查**：`review_samples` 可配多样本合并（默认 1）；pass 结论带证据审计（`audit_pass_evidence`）。
- **标题/章节解析**：`chapter_outline_loader` 支持 `章节起点（CBN）` 等别名、`**目标**：` 加粗字段，小数跨度不再被截断；`observer_settler` 的关系行 `A ↔ B：…` 支持括号内 `entity_id` 标注，状态描述逐分句提取多事实（评定/数值变化/剩余次数/通行签等），并兜底生成 `summary_text`/`scenes`/`dominant_strand`；丢弃事件带 `dropped_by_type`/`dropped_details`。
- **Bash 写守卫**：`write-guard.js` 按实际写入目标判定（重定向目标、写命令操作数、内联/heredoc Python 与 Node 写 API），不再以「整条命令同时出现受保护路径与写意图」共现误拦只读命令；禁用开关需在 OpenCode 宿主进程级设置。
- **打包**：npm 离线包只含运行时（371 文件 ≈ 1.75 MB），不分发 `AGENTS.md`/`CLAUDE.md`、测试、面板源码、evals、开发脚本；`verify-bundle.js` 反向断言。

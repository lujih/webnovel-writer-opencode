# 架构加固计划 v1

> 依据：2026-12-04 对 v4.2.0 代码的逐项核对 + 外部文献（事件溯源、LLM-as-judge、context engineering）。
> **本文件先做事实核对再列任务**——因为初版建议里有 4 处前提是错的（见 §7 自检）。

---

## 0. 事实核对（本次实际读代码的结果）

| # | 命题 | 结论 | 证据 |
|---|---|---|---|
| 1 | `StoryEvent` 无 `schema_version` | ✅ 成立 | `story_event_schema.py` 全文：`event_id / chapter / event_type: Literal[10 种] / subject / payload: Dict[str, Any]` |
| 2 | 事件读入无版本处理 | ✅ 成立 | `event_log_store.read_events()` 直接 `json.loads`，无 upcast 钩子 |
| 3 | `verify_consistency` 完全不分方向 | ⚠️ **部分错** | 已检测 `_unknown_events`（重放器不认识的事件）与 `progress.chapter_status` 缺口；缺的是**统一 `direction` 字段**与 CLI 建议 |
| 4 | `apply_projections` 无事件去重 | ❌ **错** | 有 `existing_events = read_events(chapter)` 守卫，非空即跳过 `publish_event`——不可变日志天然幂等 |
| 5 | summary 投影可能重复追加 | ❌ **错** | 按章文件 `.webnovel/summaries/ch0004.md` 用 `write_text` 覆盖 |
| 6 | reviewer 是 6 个并行实例 | ❌ **错** | `webnovel-review/SKILL.md` 只有**一次** `subagent_type: "reviewer"` 调用；`grep '6×\|并行调用\|parallel'` 在 skills/agents **零命中**。「6」指的是 **6 个审查维度**，不是 6 个实例 |
| 7 | `context_manager` 约 6 个职责 | ⚠️ **低估** | 实测 **17 个 `_load_*`** 方法 + 3 个公开方法，1106 行 |
| 8 | 投影幂等测试覆盖不足 | ✅ 成立 | `test_projection_retry.py::test_is_idempotent_for_event_log` 只比较 `read_events`，**不比较 state/index/summary/memory/vectors** |

---

## 一、P0-1 事件版本化（upcaster 链）

### 为什么先做这一件

你已有 **58 章真实事件**落盘，而 `StoryEvent.event_type` 是封闭 `Literal`。加第 11 种事件或改 payload 字段名时，历史事件会变成"旧形状 + 新代码"。行业做法是**事件携带 `schema_version`，加载时走 upcaster 链，翻译结果不回写**（[Event Schema Evolution](https://earezki.com/books/event-sourcing-and-cqrs-in-practice/ch12/)、[Alvyn](https://alvyn.dev/docs/schema-evolution)）。

现在做，upcaster 注册表可以是空的；500 章后做，就得给 500 章事件做兼容。

### 改动

| 文件 | 改动 |
|---|---|
| `data_modules/story_event_schema.py` | `StoryEvent` 加 `schema_version: int = Field(default=1, ge=1)` |
| `data_modules/event_upcaster.py`（新，~80 行） | `register(from_version, event_type, fn)`；`upcast(event) -> dict` 循环升级到 `CURRENT_VERSION`；未知类型原样返回并记 `_unknown` |
| `data_modules/event_log_store.py` | `read_events` / `list_recent` / `write_events` 全部过 `upcast()` |
| `data_modules/ssot_enforcer.py` | 回放前统一 `upcast()`；`_unknown_events` 只留**真未知**（类型不在注册表且版本 > CURRENT） |
| `data_modules/tests/test_event_upcaster.py`（新，~10 例） | 见验收 |

### 验收

1. v1 fixture 原样通过（`upcast` 幂等）；
2. 构造 `schema_version=0` 的旧形状 → upcast 后等于 v1 形状；
3. **upcast 不回写磁盘**（读后文件字节不变）；
4. 真书 58 章事件全部可读，`ssot verify` 漂移项不增加；
5. 现有 `test_projection_retry`、`test_canon_locks`、`test_state_change_log` 全绿。

### 风险与回滚

- **风险**：`read_events` 是热路径（`verify`、`rebuild`、`context` 都调）。每事件一次 dict 拷贝，58 章 × 10 事件可忽略；1000 章需实测。
- **回滚**：`schema_version` 有默认值，旧代码读新事件时 pydantic 忽略未知字段 → 可安全回退。

### 预估

3–4 小时（含测试）。**不改任何现有行为**，纯加载层。

---

## 二、P0-2 `ssot verify` 输出漂移方向与处置建议

### 现状（已核实）

`verify_consistency` 已经能区分两类信号：
- `_unknown_events` → 有事件但重放不了（投影不完整）
- `progress.chapter_status` 缺口 → 事件有、state 缺

但**漂移项没有统一的 `direction` 字段**，CLI 输出也没有"该做什么"的建议。文献的核心警告是「**不要用 rebuild 修写侧 bug**」（[Projection Operations](https://relay.nuvoralabs.com/articles/projection-operations/)）——因为 rebuild 会忠实重现错误事件。

### 改动

| 文件 | 改动 |
|---|---|
| `ssot_enforcer.py` | 每个 drift 加 `direction: "read_model_lagging" \| "event_missing" \| "unknown_event"` 与 `action: "retry" \| "backfill_event" \| "upgrade"` |
| `data_modules/ssot_enforcer.py` 的 CLI 侧 | `verify` 输出按 direction 分组，并打印对应命令（`projections retry --chapter N` / 补事件 / 升级） |
| `tests/test_ssot_verify_direction.py`（新，~8 例） | 见验收 |

### 验收

1. 构造"state 缺字段、事件有" → `direction=read_model_lagging`，建议 `retry`；
2. 构造"state 有字段、事件无" → `direction=event_missing`，建议 `backfill`，且输出含「rebuild 无法修复」；
3. 构造"未知事件类型" → `direction=unknown_event`，建议 `upgrade`（接 P0-1）；
4. 真书 `ssot verify` 的输出仍为 rc=1（现状：4 项漂移），但每项都带 direction。

### 风险

`direction` 是**启发式判断**（依据"字段在事件里存不存在"），可能判错。缓解：把判据写进 detail（"event log has X, state has Y"），让人能复核。

### 预估

2–3 小时。

---

## 三、P1-1 评审可靠性（**已修正前提**）

### 事实纠正

原建议基于"6 个并行 reviewer"，**不成立**——实际是**单次调用**，检查 6 个维度。所以问题不是"集成偏差"，而是：

1. **单模型单次评审**，自偏好与位置偏差无任何交叉验证；
2. **`pass` 不需证据**——只有解析失败才 fail-closed，而"给了 pass 但没证据"不会被发现；
3. **没有分歧度**——单次评审无法知道"这个判断稳不稳"。

文献：自一致性不等于正确（[When LLMs Agree, Are They Right?](https://arxiv.org/abs/2607.08065)、[Decomposing Wrong-Consensus](https://arxiv.org/abs/2608.18795)），跨运行自一致性差（[Rating Roulette](https://arxiv.org/abs/2510.27106)）。

### 改动（三小步，可独立上线）

| 步骤 | 改动 | 验收 |
|---|---|---|
| **A. 证据化 pass** | `review_schema` 要求每个维度结论带 `evidence`（原文引用 ≤ 80 字）；无 evidence 的 `pass` 降为 `medium` 并在 `review_flags` 留痕 | 注入已知错误的章 → 断言 recall 不降；`pass` 无证据 → 断言降级 |
| **B. 多次采样 + 分歧度** | SKILL 里对同一章跑 **3 次** reviewer（不是 6），记录 `review_divergence`（critical/high 票数分布）；≥2 票才 blocking | 同一章跑 3 次，断言 divergence 写入 `review_metrics`；单票 critical 不阻断 |
| **C. 盲评** | prompt 里移除会话历史与"这是你的作品"类上下文 | 对比盲评前后同一章的 issue 数（预期下降，因自偏好被削） |

### 风险

- B 会让审查成本 ×3（LLM 调用）。**建议做成可配置**（`review_samples: 1/3`，默认 1，作者按需开）。
- A 可能让 reviewer 为了凑 evidence 而编造引用。缓解：evidence 必须是**原文子串**，用 `in` 校验，校验失败按无证据处理。

### 预估

A 2h / B 3h / C 1h。**A 的收益最高**（编码成本最低，直接堵住"空口 pass"）。

---

## 四、P1-2 投影幂等测试扩面

### 现状

`apply_projections` 与各 writer 已有防重设计（事件守卫、按章覆盖），但测试只验证**事件日志**幂等。其余四路产物（state/index/summary/memory/vectors）**没有字节级比对**。

### 改动

在 `test_projection_retry.py` 加一例：

```python
def test_all_projections_are_byte_identical_after_retry(tmp_path):
    service = ChapterCommitService(project_root)
    service.persist_commit(payload)
    before = snapshot_tree(project_root)      # state.json / index.db / summaries/ / memory_scratchpad.json
    service.retry_projections(1)
    assert snapshot_tree(project_root) == before
```

`snapshot_tree` 排除 `commits/`（重跑会更新其中的 `projection_status`，这是设计意图）。

### 为什么值得做

这条测试**可能直接红**——如果红了，说明某路 writer 的"覆盖式投影"其实不覆盖（例如 `open_loop` 聚合、entity 版本追加、vector 重复 embedding）。**红比绿更有价值**：它会把一个只在 rebuild 时才暴露的问题提前到单测。

### 验收

- 绿 → 幂等性质被钉住；
- 红 → 记录差异文件与字段，作为 P1-3 单独修（不在本计划内盲修）。

### 实测结果（已在真书副本上跑过）

副本：真书 `.webnovel` + `.story-system` 共 15.7 MB，对第 20 章连跑 3 次 `retry_projections`。
探针脚本已入库：[`.opencode/scripts/idempotency_probe.py`](../../.opencode/scripts/idempotency_probe.py)（**只读书副本，绝不写原书**）。

| 产物 | 第 2 次是否变化 | 定位结果 |
|---|---|---|
| `state.json` | ❌ 不变 | **幂等** ✓ |
| `story/*.md`（3 份） | ❌ 不变 | **幂等** ✓ |
| 事件日志 | ❌ 不变 | 有 `existing_events` 守卫 ✓ |
| `memory_scratchpad.json` | ✅ 变 | **仅时间戳**：`meta.last_updated` + `open_loops[93..95].updated_at`（数组长度不变 → 覆盖式，无重复项） |
| `index.db` | ✅ 变 | **仅时间戳**：`chapters.created_at: 15:11:29 → 15:11:52` |
| `vectors.db` | ✅ 变 | **仅时间戳**：`rag_schema_meta.updated_at` |

**三条结论**：

1. **没有任何一路产生重复数据**——所有产物都是覆盖式，长度/行数不变。这是好消息：核心幂等性质成立。
2. **但 `chapters.created_at` 被重跑篡改**——`created_at` 按语义应当**首次写入后不再变化**，现在每次 retry 都会刷新它。这会让"章节首次提交时间"失去意义。**这是一个真 bug**（见 P1-3）。
3. **时间戳使得"字节一致"不能作为幂等判据**——所以 P1-2 的测试必须**归一化时间戳后比较**，否则永远红。

---

## 四·补、P1-3 `created_at` 不得被重跑篡改

### 问题

`index.db` 的 `chapters` 表在 UPSERT 时把 `created_at` 一并覆盖，导致每跑一次 `retry_projections` 就把"首次提交时间"改成当前时间。同理 `memory_scratchpad` 的 `open_loops[].updated_at` 在内容未变时也被 touch，会让"最近更新"排序失真。

### 改动

| 文件 | 改动 |
|---|---|
| `index_chapter_mixin.py` | UPSERT 改为保留原值：`created_at = COALESCE(chapters.created_at, excluded.created_at)`（SQLite 语义） |
| `memory_projection_writer.py` | 写 loop 前比对内容：内容相同则保留原 `updated_at` |
| `tests/test_projection_retry.py` | 新增两例：`created_at` 重跑后不变；`open_loops[].updated_at` 内容未变时不变 |

### 验收

1. 同上探针重跑 → `index.db` / `memory_scratchpad.json` 的字节哈希**在归一化后**与基线一致；
2. 真书 `retry` 后 `chapters.created_at` 保持原始时间；
3. 现有 `test_projection_retry` 全绿。

### 预估

1.5 小时。

---

---

## 五、P2-1 拆 `context_manager`（extract，不改行为）

### 现状

1106 行、**17 个 `_load_*`**、3 个公开方法。它同时做：读盘、加权、裁剪、关系注入、记忆编排、review flag 注入。

### 改法（纯搬移，测试零改动）

```
context_sources.py   ← 17 个 _load_*（读盘与降级）
context_budget.py    ← _clamp_section / 权重 / section 预算
context_pack.py      ← _build_pack 组装（保留在 context_manager 里做门面）
```

`ContextManager` 保留全部公开方法签名，内部委派。**验收标准：2888 用例零改动全绿**——若需改测试，说明搬移改变了行为，退回重做。

### 预估

4–5 小时。**P2 是因为它是纯重构，不带来新能力**——但会让后续 6 项改动都变容易。

---

## 六、P2-2 snapshot 阈值（只写文档 + 预留字段）

### 现状

58 章 rebuild 秒级。文献口径一致：**replay 变慢时才引入 snapshot**，且必须有保留策略（[Kurrent](https://kurrentdb.kurrent.io/blog/snapshots-in-event-sourcing/)、[CodeOpinion](https://codeopinion.com/event-sourcing-tips-dos-and-donts/)）。

### 动作

1. 在 `docs/guides/consistency-and-audit.md` 记一条：**> 200 章或单次 rebuild > 5s** 时引入 snapshot；
2. snapshot 格式**现在就写进设计**（含 `schema_version`、`events_consumed`、`created_at`），避免以后补；
3. 不实现代码。

### 预估

0.5 小时。

---

## 七、自检（对我自己上一轮建议的审查）

### 7.1 我上一轮说错的地方

| 我的说法 | 实际 | 性质 |
|---|---|---|
| 「6 个 reviewer 并行 → 需要去集成偏差」 | 只有 **1 次** reviewer 调用，6 是**维度数** | **前提错误**，据此设计的方案全废 |
| 「投影幂等可能直接红」 | 事件日志有守卫、summary 按章覆盖 → 大概率绿；真实缺口在**测试覆盖** | 判断偏移 |
| 「`verify_consistency` 只报漂移不分方向」 | 已区分 `_unknown_events` 与 chapter_status 缺口 | 低估现有实现 |
| 「context_manager 约 6 个职责」 | **17 个 `_load_*`** | 低估 |
| 引用「CLAUDE.md 说 16 事件类型」 | 我上一轮已纠正为 10/11，本轮复核确认 | 自我修正有效 |

**教训**：我上一轮的 4 条判断里，2 条基于文档（`CLAUDE.md`）而非代码。**文档偏差会直接污染建议**——这正是 `pitfalls.md` 第七类（文档腐烂）的下游影响。

### 7.2 本计划自身的风险

| 风险 | 影响 | 缓解 |
|---|---|---|
| `direction` 是启发式，可能判错 | 误导处置（该 retry 的被判为 backfill） | detail 里带两侧证据，人可复核；不自动执行任何 `action` |
| P1-1B 使审查成本 ×3 | 作者可能关掉，等于没做 | 默认 1 次；文档写明"何时值得开 3 次" |
| P1-1A 的 evidence 可能被编造 | 假证据比没证据更糟 | 必须原文子串校验（`evidence in chapter_text`），失败按无证据降级 |
| P2-1 拆分会撞 17 个 `_load_*` 的隐式耦合（共享 `self.config` / `self.state`） | 搬移后行为微变 | 先做**只读搬移**（函数加显式参数），不做参数合并；用例零改动是硬门槛 |
| 全部 6 项一起做 | 无法归因回归 | 严格按 P0→P1→P2 顺序，每项单独 commit + 全量用例 |

### 7.3 未验证的假设（计划依赖但本轮没证据）

1. **`schema_version` 默认值不会破坏既有 58 章事件**——pydantic 加默认字段应向后兼容，但**没有实测**。落地第一步就要跑真书 `ssot verify` 对比。
2. ~~`index.db` / `vectors.db` 的覆盖式投影是否真的覆盖~~ → **已实测：覆盖式成立，无重复数据**；但发现 `created_at` 被篡改（P1-3）。
3. **3 次采样能否提升 recall**——文献说"集成未必更好"，需要 A/B 才知道；所以 B 排在 A 之后，且默认关闭。
4. **200 章阈值**——按当前 58 章/4 个月外推，是估计值，非实测。

### 7.4 我建议**不做**的

| 提议 | 为什么不做 |
|---|---|
| 引入独立第二模型评审（交叉评审） | OpenCode 侧的模型由宿主配置决定，本项目无法指定第二模型；技术上不可控 |
| 微服务化 / 拆分进程 | 单人单机场景，[Start Boring](https://fullscale.io/blog/modular-monolith-vs-microservices/) 明确"先单体，痛了再拆"；当前的痛点是模块边界，不是部署形态 |
| 用 property-based 测试覆盖全部 6 类不变量 | 收益高但成本高（hypothesis 与现有 fixture 风格差异大）；先做 P1-2 那一条字节级幂等，性价比最高 |
| 补 snapshot 实现 | 58 章不需要；过早引入会带来"快照与事件不一致"的新问题（[wolinski](https://wolinski.com/blog/laravel-event-sourcing-snapshots-schema-evolution-rebuilds.html) 记录了这类竞态） |

---

## 八、执行顺序与总工时

| 阶段 | 内容 | 工时 | 独立可回滚 |
|---|---|---|---|
| 1 | P0-1 事件版本化 | 3–4h | ✅ |
| 2 | P0-2 verify 方向化 | 2–3h | ✅ |
| 3 | P1-3 `created_at` 不被篡改（**实测发现的真 bug**） | 1.5h | ✅ |
| 4 | P1-2 幂等测试扩面（归一化时间戳后比较） | 1.5h | ✅ |
| 5 | P1-1A 证据化 pass | 2h | ✅ |
| 6 | P2-1 拆 context_manager | 4–5h | ✅ |
| 7 | P1-1B/C 多采样 + 盲评（默认关闭） | 4h | ✅ |
| 8 | P2-2 snapshot 文档 | 0.5h | ✅ |

合计 **19–22 小时**，建议按 1→2→3→4 先走（约 8–10h）：前 4 项都是**只增不改行为**的加固，或修一个语义明确的 bug，风险最低。

第 5 项起会改变输出（pass 降级、评审次数），需先跑一轮真书对比 review 结果，再决定是否默认开启。

---

## 九、本计划的验证方式（怎么知道计划做对了）

| 里程碑 | 判据 |
|---|---|
| M1（阶段 1 完成） | 真书 58 章事件全部可读，`ssot verify` 漂移项数不变；`schema_version=0` 的合成旧事件能升级到 v1 |
| M2（阶段 2 完成） | 两种漂移构造出不同 `direction` 与 `action`，且 `event_missing` 的输出明确写"rebuild 无法修复" |
| M3（阶段 3–4 完成） | 幂等探针在**归一化时间戳**后字节一致；`created_at` 保持不变 |
| M4（阶段 5 完成） | 注入 3 个已知错误，reviewer recall 不降，且无证据的 pass 被降级 |
| M5（阶段 6 完成） | 2888 用例零改动全绿（拆分的硬门槛） |

**不做的判据**：如果 M4 显示"证据化 pass"导致 recall 下降超过 10%，则回退该改动——宁可保留空口 pass，也不要让 reviewer 漏报。

---

## 十、执行侧发现的两件事（不在原计划内）

### 10.1 三个工作树文件被外部删除，导致 6 个测试假红

跑全量时出现 7 个失败，恢复后全绿。根因不是代码：

```
 D CLAUDE.md
 D RELEASE_NOTES_v3.0.0.md
 D RELEASE_NOTES_v4.1.0.md
```

这三个文件在 `git ls-tree HEAD` 里**存在**，只是工作树副本消失（`git status` 显示 ` D`，未暂存）。`git checkout --` 恢复后：

| 失败项 | 原因 |
|---|---|
| `test_npm_bundle_*`（4 个） | `build-bundle.js` 要求 `CLAUDE.md` 存在，缺失即拒绝出包 |
| `test_opencode_v2_config::test_matches_claude_md` | 文件不存在，比较失败 |
| `test_readme_accuracy::test_agents_md_does_not_claim_auto_bump` | 同上 |
| `test_backup_manager_git` | 连带失败（git 索引与工作树不一致） |

**未找到删除源头**：本会话没有执行任何删除命令，`uninstall` 逻辑也不删 `RELEASE_NOTES_*.md`。最有可能是外部进程或人工操作。

**给后续排查者的提示**：看到"文件明明在 git 里、测试却说不存在"，先 `git status --short` 看 ` D` 标记，别急着怀疑测试。

### 10.2 `uninstall()` 缺少"禁止在源码仓库根运行"的守卫（潜在 P2）

`.npm-package/src/commands/uninstall.js`：

```js
const cwd = process.cwd();
const dest = join(cwd, '.opencode');
...
rmSync(dest, { recursive: true, force: true });          // 删整个 .opencode/
...
if (mirror) { rmSync(agents); rmSync(claude); }          // AGENTS==CLAUDE 时删两份说明
```

`cwd` 取 `process.cwd()`。若在**本仓库根**执行 `npx @cszx/webnovel-writer-opencode uninstall`，会删掉源码的 `.opencode/` 与 `CLAUDE.md`/`AGENTS.md`——用户自己的书不会受影响（书目录是独立目录），但开发者的工作副本会被清空。

现有测试用 tmp 目录，所以从未触发。**建议**：加一条守卫——检测 `cwd` 下同时存在 `.git` 与 `package.json` 且 `package.json` 的 `name` 是本包名时，拒绝执行并提示"这是源码仓库，不是书项目"。

**未做**：属于"危险操作加防护"，不在本次架构加固的主线上；但与 §10.1 的事件叠加，值得单独排期。

---

## 十一、执行进度

| # | 项 | 状态 | 实测 |
|---|---|---|---|
| 1 | P0-1 事件版本化 | ✅ **完成**（commit `feat(events)`） | 真书 `ssot verify` 漂移项**与升级前完全一致**（4 项），说明零行为变化；16 例新测试 + 既有 2906 例全绿 |
| 2 | P0-2 verify 方向化 | ✅ **完成**（commit `feat(ssot)`） | 每条漂移带 `direction`/`action`/`action_hint`；`verify --json` 输出结构化列表；2906 → **2914** 例全绿 |
| 3 | P1-3 `created_at` 不被篡改 | ✅ **完成**（commit `fix(index)`） | 根因是 `INSERT OR REPLACE`（= DELETE+INSERT）；改 UPSERT 后真书两次 retry 的 `created_at` 均为 `2026-05-07 14:34:56` 不变 |
| 4 | P1-2 幂等测试扩面 | ✅ **完成**（commit `test(projections)`） | 全部产物归一化后一致；过程中修掉 `AUTOINCREMENT` 序列漂移，并确认 SQLite 只能比逻辑内容 |
| 5 | P1-1A 证据化 pass | ✅ **完成**（commit `feat(review)`） | 给了证据但不是正文子串 -> medium；完全没给 -> low（旧契约无该字段）；11 例新测试 |
| 6 | P2-1 拆 context_manager | ✅ **完成**（commit `refactor(context)`） | 1106 -> 858 行；17 个 `_load_*` 进 `context_sources.py`（472 行）；2930 例**零改动**全绿 |
| 7 | P1-1B/C 多采样 + 盲评 | ✅ **完成（裁到可验证部分）**（commit `feat(review)`） | `review_samples` 默认 1；`compute_review_divergence` / `merge_review_samples` 纯函数 12 例 + config 6 例 |
| 8 | P2-2 snapshot 文档 | ✅ **完成**（commit `docs`） | 阈值（>5s / >200 章 / unknown_events 非空）+ 快照设计规格（含 schema_version / events_consumed / 保留策略） |

### 阶段 1 落地笔记

- `event_upcaster.py`（新，~150 行）：`register(from_version, event_type, fn)` + `upcast()` 纯函数 + `upcast_many()`。`event_type="*"` 表示全局升级。
- 两条读路径都要接：`EventLogStore.read_events`/`list_recent` 与 `ssot_enforcer.read_events`（后者有自己的遍历实现，不经过 store）。**只接一条会导致 audit 看到升级后、rebuild 看到原始版本**。
- `CURRENT_EVENT_SCHEMA_VERSION = 1`、链为空——所以这次上线**零行为变化**，真书 58 章事件原样可读。
- 写入路径 `normalize_events` 显式 `setdefault("schema_version", CURRENT)`，新事件永远带最新版本。
- **测试踩坑**：monkeypatch `CURRENT_EVENT_SCHEMA_VERSION` 时若另 `import data_modules.event_upcaster`，在全量跑里会拿到 `scripts.data_modules.event_upcaster` **另一个模块实例**，patch 打偏。改为对测试顶部已导入的 `up` 对象 patch（`monkeypatch.setattr(up, ...)`）后修复。

### 阶段 2 落地笔记

- `annotate_direction()` 给每条漂移补 `direction` / `action` / `action_hint`：`_unknown_events` -> `unknown_event/upgrade`，其余 -> `read_model_lagging/retry`；`detail` 含 "legacy dict" 的那条改判 `rebuild`（旧版 rebuild 产物的唯一修法）。`info` 级标 `direction="none"`、不带行动建议。
- `format_verify_report()` 按方向分组，并新增 `verify --json`（`webnovel.py` 侧也加了转发）。
- **一处检测被撤回**：初版新增了「state 标记已提交但事件日志无事件 -> `event_missing` -> rebuild 会删投影」。真书确实有 17 章命中（第 35 章起，`meta.status=accepted` 但 `accepted_events=[]`），但**这个判断是错的**——`rebuild_state_json()` 的 `_SPECIAL_MERGE_FIELDS` 会逐章合并保留 `chapter_status`，既有测试 `test_verify_state_superset_is_not_drift` 与 `test_rebuild_then_verify_is_clean` 明确把「state 超集」定义为合法。撤回检测，只保留方向化。
- **GBK 符号坑（真 bug）**：`↳`(U+21B3) 与 `⚠️`(U+26A0+VS16) 在 cp936 控制台编不出来，`webnovel.py ssot verify` 在默认 Windows 环境直接抛 `UnicodeEncodeError`。被 `test_cli_error_presentation::test_no_traceback` 抓到。**CLI 输出一律用 ASCII 符号**（`->`、`[!]`）。既有代码里仍有 `⚠️`（如 rebuild 分支），属同一隐患，未在本轮修。

### 阶段 3 落地笔记

- 根因不是「写错值」，而是 `INSERT OR REPLACE` 的语义：SQLite 把它实现为「DELETE 冲突行 + INSERT」，于是列默认值 `CURRENT_TIMESTAMP` 重新求值、**且本次未列出的列被重置为空**。
- 两处都改了：`index_chapter_mixin.add_chapter`（chapters）与 `index_reading_mixin.save_chapter_reading_power`（chapter_reading_power）。改成 `INSERT ... ON CONFLICT(<pk>) DO UPDATE SET <显式列>`。
- 顺带修掉一个更隐蔽的问题：真书的 `chapters` 表有 `content_hash` / `updated_at`（迁移加的列，`CREATE TABLE` 里没有）。REPLACE 会把它们清空，UPSERT 不会——测试用 `ALTER TABLE` 造出同样的列形状来钉住。
- 真书复验：`created_at` 两次 retry 后保持 `2026-05-07 14:34:56`。
- 剩余未修：`appearances` / `vectors` / `vectors_migrating` 仍用 `INSERT OR REPLACE`（这三张表没有 `created_at`，但 REPLACE 仍会清空未提供的列；是否要改取决于它们是否有迁移加列——未验证，留待需要时）。

### 阶段 4 落地笔记

新增 `projection_snapshot.py`（`normalize_timestamps` / `snapshot_tree` / `diff_snapshots`），测试与 `idempotency_probe.py` 共用同一实现——否则两处判据会漂移。

三个发现：

1. **`story_events` 的 `AUTOINCREMENT` 会推进序列**：`INSERT OR IGNORE` 虽然忽略冲突行，但 SQLite 在冲突前已分配 rowid，`sqlite_sequence` 递增 → 同一事件集重跑一次，`index.db` 字节就变。改为 `id INTEGER PRIMARY KEY`（事件由 `event_id` UNIQUE 标识，rowid 复用无害）。
2. **SQLite 不能比字节**：pytest 环境的 journal 模式与裸脚本不同，同一数据会产生不同页布局。判据改为对 `.db` 用 `iterdump()` 的逻辑哈希，对文本文件用归一化字节哈希。
3. **`chapters.created_at` 不豁免归一化**：它按语义首次写入后不该变，由 `test_index_upsert_preserves_created_at` 单独钉住；归一化掉它就看不出篡改。

### 阶段 5 落地笔记

- `review_schema.audit_pass_evidence(result, raw, chapter_text, require_evidence=False)`：遍历 `raw` 的六个维度，对 `status == pass` 的维度校验 `evidence`。
- **判据分成两档，故意不对称**：
  - 给了 evidence 但不是正文子串 -> 合成 **medium**（编造/概括的引文比没有证据更糟：看起来有据、却无法核验）；
  - 完全没给 -> 合成 **low**（`require_evidence=True` 时升 medium）。默认宽松的原因：`reviewer.md` 的旧契约里 pass 维度**没有** `evidence` 字段，一刀切降级会让存量输出全变噪音。
- 子串比较**去掉所有空白**后做——reviewer 常重排换行缩进，那不算改写。
- `reviewer.md` 契约已更新：维度结构加 `evidence`，并写明「概括或改写会被判为证据不符并降级」。
- `review_pipeline.build_review_artifacts` 在 `parse_review_output` 之后调用，正文由 `chapter_paths.find_chapter_file` 读取；读不到就跳过审计（不误判）。

**踩坑**：用 `edit` 替换 `def parse_review_output(...)` 那一行时，把新代码块连同「残缺的同名 def 行」一起塞了进去，随后删掉残缺行——结果 `parse_review_output` 的函数体失去了 def 行，成了上一个函数的续体。18 个测试在**收集阶段**报 `ImportError: cannot import name 'parse_review_output'`。靠 `python -c "from ... import ..."` 立刻抓到并补回。**教训：用 edit 插入函数时，old_string 不要选「def 行」这类结构边界，选空行或注释更安全。**

### 阶段 6 落地笔记

- 拆法：17 个 `_load_*` 抽成 `ContextSourcesMixin`，`ContextManager(ContextSourcesMixin)`。方法仍通过 `self` 访问 `config` / `index_manager`，**公开签名与调用点零改动**——原计划里"先 extract 不改行为"就是这么落地的。
- `context_manager.py` 1106 → **858 行**；`context_sources.py` **472 行**（含复制过来的 import 块与 `logger`）。
- **硬门槛达成**：2930 例**零修改**全绿。

**两次被降级路径抓到**（同一类问题的两个实例）：

1. 第一版漏了 `logger = logging.getLogger(__name__)`（我只复制到它之前）→ `test_index_error_degrades_without_raising` 红：`NameError: name 'logger' is not defined`。
2. 第二版漏了 `StateUnreadableError`（它定义在 class 之前，不在方法块里）→ `test_context_manager_state_loading` 两条红：损坏路径变成 `NameError`。

**教训**：搬移方法时必须连**它依赖的模块级符号**一起搬（logger、异常类、常量），否则「正常路径」照常工作、「降级/错误路径」静默坏掉——而后者恰好只有少数专门的测试覆盖。这也解释了为什么这类重构必须由**既有用例零改动**来守：它们就是唯一会喊疼的地方。

- `StateUnreadableError` 在 `context_manager.py` 保留 re-export，既有 `from data_modules.context_manager import StateUnreadableError` 不受影响。

### 阶段 7 落地笔记（有裁剪，说明在下面）

- 新增 `review_schema.compute_review_divergence(samples)`：各严重度票数分布、问题条数区间、**阻断票是否分歧**、解析成功票。**不给平均值**——平均会把不确定性藏起来。
- 新增 `review_schema.merge_review_samples(samples)`：只保留多数样本都报了的 issue（N=3 → 需 2 票；同一采样内的重复只计一票）。任一采样 `unparseable` → 合并结果仍标 `unparseable`；`declared_blocking_count` 取最大值。
- `config.review_samples`（默认 1，可用 `WEBNOVEL_REVIEW_SAMPLES` 覆盖；非法/<=0 回落 1）。N=1 时两个函数都退化为「原样返回」，行为与改动前一致。
- 文档：`docs/guides/consistency-and-audit.md` 新增「多采样评审」一节，写明「什么时候值得开」。

**两处裁剪，理由是「无法验证的东西不做」**：

1. **不做盲评的自动化**。盲评是 prompt 层的事（`reviewer.md` 里不出现会话历史），改了也无法量化收益（没有 A/B 基线）。已在文档写明其动机，但不假装它是"已实现的能力"。
2. **不做 `review_divergence` 落库**。目前没有"多次采样"的调用入口——skill 侧仍是单次调用。加一列却没人写，正是本项目反复出现的「算了但没人用」。等真正接入 N 次调用时再加，届时也有真实数据可验。

**顺带修**：`_env_int` 首次插入时被放到了 `@dataclass` 与 `class` 之间（`s.index("class DataModulesConfig")` 命中了被装饰的类定义行），导致 `AttributeError: 'function' object has no attribute '__mro__'`——`@dataclass` 被应用到了 helper 函数上。移到装饰器之前后正常。**教训**：往装饰器密集的模块插入顶层函数，锚点要选装饰器之前的位置，别选 `class` 行。

### 阶段 8 落地笔记

`docs/guides/consistency-and-audit.md` 新增「`ssot rebuild` 何时需要 snapshot」：

- **阈值**：单次 rebuild > 5 秒 / 事件对应章节 > 200 / `_unknown_events` 持续非空。三个信号各自对应不同的痛点（耐心边界、规模外推、回放可靠性）。
- **设计规格现在就定**：`.story-system/snapshots/<seq>.snapshot.json`，字段含 `schema_version`（必填，随事件版本演进）、`stream_id`、`events_consumed`（恢复锚点，不许"猜"）、`created_at`、`state`、`projections`。
- **保留策略**写在规格里**：只留每 stream 最新一份 + 最近 N 份。"从不删旧快照"是文献里点名的反模式。
- **不实现**：58 章是秒级；过早引入会带来「快照与事件不一致」的竞态（快照在事件落盘之后、并发症之前生成，可能被读到半应用状态），比"回放慢"更难排查。

## 十二、遗留项收尾（8 项完成后）

计划外补做两件「会静默损坏数据或工作副本」的事：

### 12.1 剩余三处 `INSERT OR REPLACE`

| 表 | 处置 | 理由 |
|---|---|---|
| `appearances` | `OR REPLACE` -> `OR IGNORE` | 插入前已有「已存在就 return」的守卫，所以正常情况下 REPLACE 永不冲突；但并发下冲突时 REPLACE 会删行重插、改变 `AUTOINCREMENT` 的 id |
| `vectors` | `OR REPLACE` -> `ON CONFLICT(chunk_id) DO UPDATE SET` | 同 `chapters`：REPLACE 会重置 `created_at` 并清空本次未列出的列 |
| `vectors_migrating` | **不改** | 一次性表重建迁移（新表为空、拷列不含 `created_at`），`OR REPLACE` 不会冲突 |

测试：`test_index_upsert_preserves_created_at` 加 2 例（appearances 行为测试 + vectors 的 SQL 源码断言——行为级验证需要 embedding 服务）。

### 12.2 `uninstall()` 的源码仓库守卫

`uninstall()` 无条件删 `cwd/.opencode/`，AGENTS==CLAUDE 时连两份说明一起删。在**本包源码仓库根**跑一次，工具链本身就被删掉。

- 新增 `isSourceCheckout(cwd)`：检查 `.npm-package/package.json`（源码布局）与根 `package.json`，name 精确等于 `@cszx/webnovel-writer-opencode` 时判为源码仓库，`uninstall` 直接中止。
- **初版判据错了**：只查 `cwd/package.json`，而源码仓库的 package.json 在 `.npm-package/` 下——真实仓库里恒返回 false。被 `test_detects_real_source_checkout` 当场抓到，改为候选列表。
- 测试 7 例（真实仓库 true / 书项目 false / 缺文件 false / 坏 JSON false / 根 package.json 也可识别 / 守卫在 `rmSync(dest` 之前 / 函数已导出）。

**没有跑真正的 `uninstall()`**：`confirm()` 在非 TTY 下默认取消，跑了也验不到守卫，反而要冒误删风险。

### 12.3 GBK 控制台安全（380 处 emoji 的真实风险）

扫描发现 `.opencode/scripts` 里有 **380 处非 GBK 字符、分布在 42 个文件**（`✅` 73、`❌` 64、`⚠️` 127）。

**但没有逐处改**——先定位了三条输出路径：

| 路径 | 编码处理 | 结论 |
|---|---|---|
| CLI（`webnovel.py` → `data_modules/webnovel.py`） | `_run_data_module` 已调 `enable_windows_utf8_stdio(skip_in_pytest=True)` | 真实使用不崩 |
| 子进程脚本（`_run_script`） | 已传 `-X utf8` + `PYTHONIOENCODING=utf-8` | 不崩 |
| **直跑 `data_modules/xxx.py`** | **无保护** | **会崩** |

所以真正需要修的是第三类。扫描出 11 个「有 `__main__` 块 + 含 emoji + 未启用 UTF-8 stdio」的脚本，在 `__main__` 块首行加启用调用（带 `ImportError` 回退，因为直跑 `data_modules/*.py` 时 `scripts/` 不在 `sys.path`）：

`migrate_state_to_sqlite` / `doctor` / `artifact_validator` / `gen_manifest` / `sync_agents_md` / `publisher/__init__` / `idempotency_probe` / `chapter_rename` / `migrate_agents_v2_permissions` / `structural_checker`（10 个打上；`state_change_log` 无 `__main__` 块，跳过）。

**新增 `test_cli_gbk_safety.py`（7 例）**：用 `PYTHONIOENCODING=gbk` 起子进程跑 `ssot verify` / `ssot verify --json` / `run-log list` / `changes audit` / `canon list` / `status` / `where`，断言不出现 `UnicodeEncodeError` 或 `codec can't encode`。全部通过——说明只读命令在 GBK 下是安全的。

**连带修**：`test_chapter_rename.py` 的子进程解码改为显式 `encoding="utf-8"`。加了 `enable_windows_utf8_stdio()` 后脚本输出**确定是 UTF-8**，测试若仍按默认（GBK）解码就会 mismatch——这不是"为了让测试变绿而改测试"，而是产品编码契约变了、断言要跟上。

### 12.4 CI（Linux）失败排查：help 失效时 emoji 会崩

CI 报「测试全红」，本地全绿。定位到两类**只在 CI 成立**的条件：

1. **`enable_windows_utf8_stdio()` 在非 Windows 直接 `return False`**，且 pytest 下还有 `skip_in_pytest`。于是 Linux CI 上它**从不生效**，而项目里 380 处 emoji 会 `UnicodeEncodeError`。
   实测（`PYTHONIOENCODING=gbk` + `PYTEST_CURRENT_TEST=1` 跑 `changes audit`）：
   ```
   UnicodeEncodeError: 'gbk' codec can't encode character '\u26a0'
   ```
   **修复**：新增 `runtime_compat.harden_stdio_encoding()`——把 stdout/stderr 的 `errors` 设为 `replace`，不可编码字符降级为 `?`。在两个 CLI 入口都调用（`data_modules/webnovel.py` 与薄入口 `scripts/webnovel.py`）。
   这是**根治**而非绕过：emoji 显示成 `?`、命令跑完、结果正确，比 traceback 好。中文与 ASCII 完全不受影响。

2. **`test_npm_uninstall_guard` 的 file URI 拼接**：手工拼 `"file:///" + path` 在 Linux 上得到 `file:////home/...`（四个斜杠）。改用 `Path.as_uri()`，两平台都正确。

修完后模拟 Linux 路径复测：`changes audit` 输出 emoji 变 `??`、exit 0、不再崩。

**教训**：`enable_windows_utf8_stdio` 的名字就写明了只对 Windows 生效，但代码里 380 处 emoji 默认"总有人会帮我转码"。这类**跨平台隐式依赖**只在别的平台上暴露，本地怎么跑都绿。

# 审查整改计划（2026-12-21）

> **基线**：`master` @ `688687fa`（工作区干净）。
> **来源**：2026-12-21 对全仓库的全面审查——OpenCode 官方文档与官方 schema 对照、全量测试、打包/发布链路、Dashboard、核心模块定向扫描。
> **原则**：先修「声明与实际不符」的边界，再修可靠性；每个工作项必须配一个**在修复前会失败**的新测试。没有可失败测试的修复不算完成。

---

## 0. 总览

### 0.1 问题统计

| 级别 | 数量 | 含义 |
|---|---|---|
| P0 | 0 | 数据损坏 / 远程代码执行 / 整套流程不可用 |
| P1 | 1 | 影响所有用户安装到的东西，或发布链路正确性 |
| P2 | 8 | 安全边界或可靠性在明确条件下变窄 |
| P3 | 16 | 文档漂移、死代码、误杀、可观测性 |

25 条记录中 `DOC-1` 与 `DASH-3` 是同一件事、`OC-5` 与 `PKG-4` 共用同一文件，合并后为 **23 个独立问题、13 个工作项**。

### 0.2 批次

| 批次 | 内容 | 目标 |
|---|---|---|
| **S0（立即）** | B1 发布 dist-tag；A1 权限模式；D1 文档事实修正 | 下一次发布前必须完成 |
| **S1** | A2 write-guard 加固；B2 init 原子安装；B3 随包依赖；C1 state 写盘顺序 | 一个迭代内 |
| **S2** | A3 守卫清理；B4 包元数据；D2/D3 文档与命令；E1 Dashboard 提示；C2 可观测性 | 可延后，但应排进同一版本 |

### 0.3 完成定义（DoD）

1. 所有 P1/P2 关闭；P3 要么修复，要么在本文 §7 追踪矩阵里显式写「不修 + 理由」。
2. 全量测试保持全绿，且**新增测试在旧代码上必须失败**（提交前用 `git stash` 或临时反转验证一次）。
3. 文档与配置中的数字、命令、门禁描述与实际一致；`sync-agents-md --check` 通过。
4. 真机验证清单（§5）中标注「必须」的项在 OpenCode 2.x 上跑过并留记录；跑不了的项必须在 PR 描述里写明原因。
5. 发布链路改动要有一次 `workflow_dispatch` 干跑或 `npm publish --dry-run` 证据。

### 0.4 不在本次范围

- 新功能（v4 之后的能力扩展）。
- 上游 `lingfengQAQ/webnovel-writer` 与 DSH v8 分支的工作。
- 外部 `awesome-ai-plugins` 收录（issue #25）。
- 把 Dashboard 迁进 OpenCode 插件宿主（官方插件没有 webview 宿主）。

---

## 1. 问题总表

> 证据行号基于基线 `688687fa`。级别定义见 §0.1。

| ID | 领域 | 级别 | 一句话 | 关键证据 | 工作项 |
|---|---|---|---|---|---|
| PKG-1 | 发布 | **P1** | 非 tag 路径用 `--tag latest` 发布预发布版 | `.github/workflows/npm-publish.yml:110` | B1 |
| OC-1 | 权限 | P2 | `events/`、`commits/` 目录规则不覆盖目录内文件 | `.opencode/opencode.json:30-31`；`/v2/docs/permissions` 通配语义 | A1 |
| OC-2 | 权限 | P2 | `MASTER_SETTING.json` 大小写只在 Windows 安全 | `.opencode/opencode.json:32`；`data_modules/config.py:185` | A1 |
| OC-3 | 守卫 | P2 | write-guard 的 shell 分析存在实测可绕过面 | `.opencode/plugins/write-guard.js:761-785` | A2 |
| TS-1 | 测试 | P2 | 权限测试自建简化匹配器，恰好看不见 OC-1/OC-2 | `tests/test_agent_v2_permissions.py:48-67` | A1 |
| PKG-2 | 发布 | P2 | 同一 push 上 tag / 非 tag 两条发布路径竞争 | `.github/workflows/npm-publish.yml:55-89` | B1 |
| PKG-3 | 安装 | P2 | `init` 在网络分支先删旧目录再下载 | `.npm-package/src/commands/init.js:197-201,223-235` | B2 |
| PKG-4 | 打包 | P2 | 随包分发带未用依赖的 `package.json`，触发用户端安装 | `.opencode/package.json`；`/v2/docs/plugins` | B3 |
| CODE-1 | 数据 | P2 | `save_state()` 先写 state.json 再同步 SQLite | `data_modules/state_manager.py:395-396,468-473,492-493` | C1 |
| OC-4 | 守卫 | P3 | `ALLOWED_MARKERS` 是死代码 | `.opencode/plugins/write-guard.js:52,159,852` | A3 |
| OC-5 | 依赖 | P3 | `.opencode/package.json` 仍声明 V1 插件包 | `.opencode/package.json` | B3 |
| OC-6 | 命令 | P3 | `/wn-ssot-verify` 引用不存在的 `/wn-rebuild` | `.opencode/commands/wn-ssot-verify.md` | D3 |
| OC-7 | 守卫 | P3 | `isProtected()` 子串匹配导致误杀 | `.opencode/plugins/write-guard.js:94-98` | A3 |
| TS-2 | 测试 | P3 | 「198 个测试文件」实际是 198 个 `.py`（196 个 `test_*.py`） | `README.md:218`；`tests/` 实测 | D2 |
| DOC-1 | 文档 | P3 | dist 检查被描述为门禁，实际只警告 | `AGENTS.md:131`；`.github/workflows/test.yml:88-94` | D1 |
| DOC-2 | 文档 | P3 | 「V2 忽略 agent name」与官方 V2 文档矛盾 | `AGENTS.md:171`；`/v2/docs/agents` | D1 |
| DOC-3 | 文档 | P3 | CI 注释称「V2 只发现 AGENTS.md」 | `.github/workflows/test.yml:38` | D1 |
| DOC-4 | 文档 | P3 | README 的 skill / 命令表不完整 | `README.md` §3.3/§3.4 | D2 |
| DOC-5 | 文档 | P3 | 规范依据链接指向兼容层而非 V2 文档 | `AGENTS.md:135` | D3 |
| PKG-5 | 打包 | P3 | 仓库内包版本 `2.9.2` 与 manifest `v4.7.2` 脱节 | `.npm-package/package.json:3` | B4 |
| PKG-6 | 发布 | P3 | `manifest.yml` 的 `!manifest.json` 位置无意义 | `.github/workflows/manifest.yml:6-9` | B4 |
| DASH-1 | 面板 | P3 | 文件写入的备份失败被静默吞掉 | `.opencode/dashboard/app.py:1845-1850` | E1 |
| DASH-2 | 面板 | P3 | 无鉴权 + `--host 0.0.0.0` 的暴露风险缺少醒目提示 | `.opencode/dashboard/app.py:523-559`；`server.py:118` | E1 |
| DASH-3 | 面板 | P3 | 与 DOC-1 同一问题（dist 只警告） | 同 DOC-1 | D1 |
| CODE-2 | 代码 | P3 | 生产代码多处 `except Exception` 无日志 | `data_modules/` 全量扫描 29 处（含测试） | C2 |

---

## 2. 工作项

每个工作项的结构固定：**证据 → 根因 → 改动 → 测试 → 验收 → 风险/回滚 → 预估**。
预估记号：S ≤ 1 小时，M 半天，L 一天以上。

---

### WP-A 权限与守卫

#### A1. 权限模式与测试语义修正（OC-1、OC-2、TS-1）

**级别**：P2　**预估**：M（3–4 小时）

**证据**

- `.opencode/opencode.json:30-31` 与 6 个 agent 的 `permissions` 使用 `*.story-system/events/`、`*.story-system/commits/`。
- OpenCode V2 文档（[/v2/docs/permissions](https://opencode.ai/v2/docs/permissions)）明确：`*` 匹配「零个或多个字符，**包括 `/`**」，且规则匹配**整条规范化路径**。`…/events/` 只等于目录自身，不等于 `…/events/0001.event.json`。
- `.opencode/opencode.json:32` 与 agent 使用小写 `master_setting.json`；真实文件名是大写 `MASTER_SETTING.json`（`data_modules/config.py:185`、`chapter_commit_service.py:220`）。V2 文档明确「matching is case-insensitive **on Windows**」，即 Linux/macOS 区分大小写。
- `tests/test_agent_v2_permissions.py:48-67` 的 `_effect_of()` 用字面量相等模拟匹配，不处理大小写与整路径语义，因此对以上两点完全失明。

**根因**

权限模式是按「人类直觉的目录前缀」写的，而 OpenCode 的模式是「整路径通配」；测试又复刻了同一套直觉，形成自我印证。

**改动**

1. `.opencode/opencode.json` 与 6 个 `.opencode/agents/*.md`：
   - `*.story-system/events/` → `*.story-system/events/*`
   - `*.story-system/commits/` → `*.story-system/commits/*`
   - `*.story-system/master_setting.json` → `*.story-system/MASTER_SETTING.json`
2. `data_modules/migrate_agents_v2_permissions.py` 的常量同步（它是生成器，改错会回潮）。
3. `write-guard.js` 的 `PROTECTED_SUFFIXES` 保持小写匹配（它先 `toLowerCase()`），但在注释里写明「权限层用真实大小写，插件层大小写不敏感」。
4. `tests/test_agent_v2_permissions.py`：
   - 把 `_effect_of()` 改成按文档语义匹配：整路径、`*` 可跨 `/`、Windows 不区分大小写 / 其他平台区分。
   - 新增参数化用例：`E:/book/.story-system/events/0001.event.json`、`…/commits/1.json`、`…/MASTER_SETTING.json` 必须 deny；普通章节路径必须 allow。
   - 保留现有的顺序断言（deny-all 在最前、SSOT deny 在 edit allow 之后）。
5. `tests/test_opencode_v2_config.py`：`SSOT_PATHS` 同步为新模式，并加一条「模式必须覆盖子文件」的语义断言（用同一个匹配器函数，避免两处各写一套）。

**测试（修复前必须失败）**

```bash
.\.venv\Scripts\python.exe -m pytest \
  .opencode/scripts/data_modules/tests/test_agent_v2_permissions.py \
  .opencode/scripts/data_modules/tests/test_opencode_v2_config.py \
  -q -p no:cov -o "addopts="
```

在未改模式时，新用例应报「events/0001.event.json 未被 deny」。

**验收**

- [ ] 新用例在旧模式上失败、新模式上通过。
- [ ] 6 个 agent 与全局配置的模式逐条一致（现有双向解析测试继续通过）。
- [ ] `opencode debug agents` 在真机上仍显示规则位于顶层生效字段（§5 第 1 项）。

**风险 / 回滚**

- 风险：若 OpenCode 对尾部 `/` 有未文档化的目录前缀语义，新模式只是覆盖更广，不会更窄。
- 回滚：仅字符串替换，`git revert` 即可。

---

#### A2. write-guard 的 shell 分析加固（OC-3）

**级别**：P2　**预估**：M（4–6 小时）

**证据**

用插件自己的 `guard()` 在 node 中实测（只读调用，未写文件），以下命令全部 **ALLOWED**：

| 命令 | 为什么危险 |
|---|---|
| `cd .webnovel && rm state.json` | `cd` 后目标变成相对名，不再含 `.webnovel/` |
| `cd .webnovel; Set-Content state.json x` | 同上 |
| `cd .story-system/events && echo "{}" > 0001.event.json` | 同上 |
| `python script.py` | 解释器内代码不在命令行里 |
| `find .webnovel -name state.json -delete` | 删除动作在 `-delete` 参数里 |
| `xargs rm < .webnovel/list.txt` | 目标来自 stdin |
| `git apply <<EOF`（补丁正文含目标路径） | heredoc 正文被当作数据移除 |

对照：`rm -rf .story-system/events/`、`echo x > .webnovel/state.json`、`tee .webnovel/state.json` 均被正确拦截。

**根因**

`findProtectedBashWrite()`（`write-guard.js:761-785`）只判断「解析出的写入目标字符串是否含受保护后缀」。它没有跨命令段的工作目录状态，也不理解「解释器执行脚本文件」「find 的删除谓词」「xargs 的 stdin 目标」这些间接写入。

**改动**

1. `analyzeCommand()` 维护 `ctx.cwd`：
   - 识别 `cd` / `Set-Location` / `pushd`（含 `cd ..` 的相对解析）。
   - `addTarget()` 对相对路径先与 `ctx.cwd` 拼接，再做受保护判定。
   - 同一命令行内按顺序生效（现有 `flush()` 已按 `;`、`&&`、`|` 分段）。
2. `find` 分支：出现 `-delete`、`-exec rm`、`-exec shred` 等谓词时，把搜索根与 `-name` 模式组合成目标；无法组合则标记 `uncertain`。
3. `xargs` 分支：若命令含受保护路径输入且下游是 `rm`/`mv`/`cp`/`tee` 等写命令，标记 `uncertain`。
4. `git apply`：若 stdin 是 heredoc，用现有 `extractPatchTargets()` 解析补丁头。
5. 解释器脚本文件（`python x.py` / `node x.js`）：
   - 若脚本路径可读且大小 ≤ 256 KB，读取并复用现有 `collectPythonWriteTargets()` / `collectNodeWriteTargets()`；
   - 读不到或超限时标记 `uncertain`（而不是放行）。
   - **必须保留** `python webnovel.py status` 这类正常只读命令的放行：脚本内容分析若发现目标只是受保护路径的**读取**（`read_text()` 且无写模式），不得拦截。
6. 在 `guard()` 的注释与 `CLAUDE.md` 的 OpenCode 段落里写明：这是启发式兜底，不是沙箱；两层权限才是主防线。

**测试**

在 `tests/test_write_guard_plugin.py` 新增 `TestResidualBypasses`：

- 上表 7 条全部期望 `blocked`。
- 反向用例（不得误杀）：`cd .webnovel && cat state.json`、`find .webnovel -name state.json`、`python .opencode/scripts/webnovel.py status`、`git status`、`xargs echo < .webnovel/list.txt`。
- 解释器脚本用例：临时目录写一个「只读 state.json」脚本（allowed）与一个「写 state.json」脚本（blocked）。

**验收**

- [ ] 新用例在旧实现上失败（至少 `cd` 三条、`find -delete`、`xargs`、`git apply`）。
- [ ] 现有 `TestBashWriteIntent`、`TestIssue31ActualWriteTargets` 全绿。
- [ ] 没有把 `python webnovel.py status` 之类正常命令变成误杀。

**风险 / 回滚**

- 风险：过度拦截会让用户关闭整层守卫（项目已多次强调这比漏拦更糟）。缓解：每条收紧都配一条反向放行测试。
- 回滚：`guard()` 是唯一入口，可按分支回退；不改任何数据。

---

#### A3. 守卫清理与精确匹配（OC-4、OC-7）

**级别**：P3　**预估**：S（1–2 小时）

**证据**

- `write-guard.js:852` 的 `if (hasAllowedMarker(command)) return` 位于「命中即 throw」之后；未命中时函数本来就会结束。`ALLOWED_MARKERS`（52-61）因此从未改变过任何判定。
- `write-guard.js:94-98` 用 `normalized.includes(suffix)`：`state.json.bak`、`foo.webnovel/state.json` 都会被判为受保护。

**改动**

1. 删除 `ALLOWED_MARKERS`、`hasAllowedMarker()` 及其调用（或把它移到写入意图判定**之前**并写测试证明它真的能放行；删除更简单，先删）。
2. `isProtected()` 改为按路径段匹配：
   - 统一 `/`、小写；
   - 受保护后缀拆成段数组，要求目标路径的**末尾连续段**完全相等；
   - `.story-system/events/` 这种目录后缀允许「等于目录」或「目录下的任意文件」。
3. 新增测试：
   - 仍拦截：`.webnovel/state.json`、`E:/book/.webnovel/state.json`、`.story-system/events/x.json`、`.story-system/MASTER_SETTING.json`。
   - 不再误杀：`.webnovel/state.json.bak`、`notes/state.json.md`、`my.webnovel/state.json.txt`。

**验收**

- [ ] `PROTECTED_SUFFIXES` 双向解析测试仍通过。
- [ ] 新增误杀用例在旧实现上失败。

**风险 / 回滚**

低。纯函数改动，测试覆盖即可。

---

### WP-B 发布与打包

#### B1. 发布 dist-tag 与并发（PKG-1、PKG-2）

**级别**：**P1**（PKG-1）/ P2（PKG-2）　**预估**：M（3–4 小时，含验证）

**证据**

- `npm-publish.yml:110`：两条路径都 `npm publish --access public --tag latest --provenance`。
- `npm-publish.yml:55-89`：非 tag 路径算出的版本是 `${BASE_TAG}-N`（预发布）。
- `npm-publish.yml:5-10`：同一 push 同时触发 branch 路径与（由 `semver.yml` 推送的）tag 路径。
- `npm-publish.yml:79-87`：`npm view` 的最新版与 `git describe` 的 base 不同时直接 `exit 1`。

**根因**

两条发布路径共享一个 `latest` dist-tag，且没有并发/让位策略。tag 先落地时，非 tag 路径可能读到新 base 而 npm 仍是旧 base，直接失败；即使不失败，后跑的预发布也会把 `latest` 指向快照。

**改动**

1. 拆分 dist-tag：
   - tag 路径：`--tag latest`。
   - 非 tag 路径：`--tag next`（或经产品决定后统一为 `latest`，但必须在 README 写明）。
2. 让位：非 tag 路径在计算版本前执行 `git describe --exact-match --tags HEAD`；若 HEAD 已有 tag，打印说明并 `exit 0`（tag 路径会负责发布）。
3. 并发：

   ```yaml
   concurrency:
     group: npm-publish-${{ github.ref }}
     cancel-in-progress: false
   ```

   注：branch 与 tag 的 `ref` 不同，若要让两条路径互斥，应使用固定 group `npm-publish`。
4. 更新 `CLAUDE.md` 的发布章节与 `README` 的安装说明：`latest` = 稳定版，`next` = 快照。

**测试**

- 在 `tests/test_workflow_hygiene.py`（已有 workflow 静态检查）新增：
  - 非 tag 步骤不得出现 `--tag latest`；
  - 必须有 `concurrency:`；
  - 必须有 `git describe --exact-match` 让位逻辑。
- 手动：`npm publish --dry-run --tag next` 观察 dist-tag 参数（不上传）。

**验收**

- [ ] 静态测试在旧 YAML 上失败。
- [ ] `workflow_dispatch` 干跑（或 `npm publish --dry-run`）日志显示非 tag 路径使用 `next`。
- [ ] `npm dist-tag ls @cszx/webnovel-writer-opencode` 在下次发布后显示 `latest` 仍指向稳定版。

**风险 / 回滚**

- 风险：改变用户默认安装到的版本，属于发布策略变更，需要维护者拍板。
- 回滚：改回单一 `latest` 即可，无数据影响。

---

#### B2. `init` 的原子安装（PKG-3）

**级别**：P2　**预估**：M（3–4 小时）

**证据**

`init.js:197-201` 在用户确认覆盖后立即 `rmSync(dest)`，`223-235` 才下载/解压。`update.js` 已经用 `replaceOpencodeAtomically()` 修好了同类问题（issue #36），`init` 没有同步。

**根因**

`init` 被当作「首次安装」写，但它的 `--mirror`/网络分支实际上支持覆盖安装，却没有覆盖安装的保护。

**改动**

1. 抽取共享模块 `src/core/install.js`：
   - `stageAndReplace(cwd, staging)`（从 `update.js` 搬运，含备份与回滚）；
   - `validateStaged(staging, count)`。
2. `init.js`：
   - 离线/网络载荷先解压到 `mkdtempSync(join(cwd, '.opencode-init-'))`；
   - 校验通过后再 `replaceOpencodeAtomically`；
   - 任何失败都保留旧 `.opencode/` 并给出可诊断错误。
3. `update.js` 改为调用共享模块（避免两份实现漂移）。
4. 删除 `init` 里「先删」的分支；用户确认仍然保留，但只确认「是否替换」，不提前删除。

**测试**

- `tests/test_installer_integrity.py` 增加 node 端到端：
  - 造一个假的旧 `.opencode/`（含哨兵文件）；
  - 让下载/解压失败（不存在的 mirror 或坏 tar）；
  - 断言哨兵文件仍在、退出码非 0、错误信息含「现有安装未改动」。
- 成功路径：断言新文件就位且旧文件被替换、无 `.opencode-init-*` 残留。

**验收**

- [ ] 失败路径测试在旧 `init` 上失败（旧实现会删掉哨兵）。
- [ ] `update` 的现有测试全绿（共享模块没有行为变化）。

**风险 / 回滚**

- 风险：staging 目录在用户工作区，需要 `finally` 清理。
- 回滚：保留旧 `init` 代码路径一日，随时可切回。

---

#### B3. 随包 `package.json` 与依赖（OC-5、PKG-4）

**级别**：P2　**预估**：S（1–2 小时）

**证据**

- `.opencode/package.json` 声明 `@opencode-ai/plugin@1.18.34`、`@kilocode/plugin@7.2.40`；插件代码没有 import 它们（全仓库 grep 仅注释命中）。
- 该文件被 `build-bundle.js` 收进离线包；`verify-bundle.js:20` 还把它列为必需。
- OpenCode V2 文档（[/v2/docs/plugins](https://opencode.ai/v2/docs/plugins)）：配置目录的 `package.json` 依赖会在启动时被安装。
- V2 的插件包是 `@opencode/plugin`，不是 `@opencode-ai/plugin`。

**改动**

1. 决策点（需维护者确认）：`.opencode/package.json` 是否要在发布包里？
   - **推荐**：保留文件但清空依赖（`{ "dependencies": {} }`），给用户留一个可扩展的位置，同时不装任何东西。
   - 备选：从 bundle 排除，并同步删除 `verify-bundle.js` 的必需检查。
2. 删除 `.opencode/package-lock.json` 或重新生成到空依赖。
3. 若保留文件，在 `CLAUDE.md` 写明「这里是用户扩展点，默认无依赖」。
4. 清理本地 `.opencode/node_modules`（未跟踪，不在提交里；仅影响本机）。

**测试**

- `tests/test_npm_bundle_instructions.py` / `test_npm_bundle_frontend_dist.py` 增加断言：包内 `package.json` 的 dependencies 为空（或文件不存在）。
- 运行 `node .npm-package/scripts/build-bundle.js && node .npm-package/scripts/verify-bundle.js`。

**验收**

- [ ] verify 通过，包内无未用依赖。
- [ ] 现有 bundle 运行时资产测试全绿。

**风险 / 回滚**

低。若 OpenCode 依赖该文件存在，保留空依赖即可。

---

#### B4. 包元数据与 workflow 清理（PKG-5、PKG-6）

**级别**：P3　**预估**：S（1 小时）

**证据**

- `.npm-package/package.json:3`：`"version": "2.9.2"`；`manifest.json` 是 `v4.7.2`。CI 发布前会 `npm version`，所以发布物正确，但本地构建的 `version.json` 会写 2.9.2。
- `manifest.yml:6-9`：`.opencode/**` 后面跟 `!manifest.json`，但 manifest.json 不在 `.opencode` 下，该否定无意义。

**改动**

1. `.npm-package/package.json` 的 `version` 改为 `0.0.0-development`（或删掉并由发布步骤注入）——避免任何人把陈旧数字当真。
2. `bin/webnovel-writer.js` 若展示版本，统一读运行时注入值。
3. `manifest.yml` 删除 `!manifest.json`（保留 `.opencode/**` 与 `!.github/**`）。
4. 在 `tests/test_manifest_consistency.py` 增加一条：包版本不得声称是当前版本（若为 `0.0.0-development` 则放行）。

**验收**

- [ ] 本地 `node .npm-package/scripts/build-bundle.js` 后 `version.json` 不再出现 2.9.2。
- [ ] workflow 静态检查通过。

---

### WP-C 数据一致性

#### C1. `save_state()` 的写盘与 SQLite 同步顺序（CODE-1）

**级别**：P2　**预估**：M（2–4 小时）

**证据**

`state_manager.py`：

- `395-396`：无条件 `pop` 掉 `entities_v3`、`alias_index`、`state_changes`、`structured_relationships`；
- `468`：写入 state.json；
- `472`：才调用 `_sync_to_sqlite()`；
- `486-493`：同步失败时只恢复**内存** pending，磁盘上被 pop 的字段不会回来。

**根因**

先落盘再同步，且把「SQLite 是这些字段的主存储」当成不变量；一旦同步失败，state.json 里已经没有副本，进程退出后只能靠 `.bak` 或事件日志。

**改动（二选一，优先方案 1）**

1. **先同步、后写盘**：把 `_sync_to_sqlite()` 移到 `atomic_write_json()` 之前；若同步失败，仍写 state.json 但**保留**被 pop 的字段（只在不失败时 pop）。
2. 若顺序不能改（例如 SQLite 同步依赖刚写入的 state.json），则在同步失败时把原字段重新塞回 `disk_state` 并再写一次（锁内、`use_lock=False`）。

同时把返回值 `sqlite_sync_ok` 的消费方（`chapter_commit_service` / CLI）检查一遍：失败时至少打 warning，不能静默。

**测试**

新增 `tests/test_state_manager_sqlite_failure.py`：

- 构造带 `entities_v3` 等字段的 state.json；
- monkeypatch `_sync_to_sqlite` 返回 `False`；
- 断言：`save_state()` 后 state.json 仍含这些字段（或 SQLite 已成功写入）；
- 断言：`sqlite_sync_ok is False` 被返回。
- 反向：同步成功时字段被 pop（保持现有行为）。

**验收**

- [ ] 新测试在旧实现上失败（字段丢失）。
- [ ] `test_state_corruption_fail_closed.py`、`test_projection_retry.py` 全绿。

**风险 / 回滚**

- 风险：调整顺序可能改变 SQLite 与 state 的可见时序；用现有投影测试兜底。
- 回滚：改动局限在 `save_state()` 一个函数。

---

#### C2. 异常处理可观测性（CODE-2）

**级别**：P3　**预估**：S（1–2 小时）

**证据**

`data_modules` 全量扫描到 29 处 `except Exception`（含测试）。抽查的生产代码多为有意降级（如 `event_log_store.py:57` 回滚后 `raise`、`state_projection_writer.py:45` 释放锁后 `raise`），但也有静默分支。

**改动**

1. 逐个检查非测试的 `except Exception`：
   - 必须 `raise`、或记录 `logger.debug/warning`、或返回带错误信息的结构；
   - 只允许「备份失败不掩盖原始错误」这类有注释说明的静默。
2. 增加静态测试 `tests/test_exception_observability.py`：解析 AST，要求每个 `except Exception` 块至少包含 `raise` / 日志调用 / 明确的 `# noqa: silent` 注释之一。

**验收**

- [ ] 新静态测试在未处理的分支上失败，处理后通过。
- [ ] 全量测试无行为变化。

---

### WP-D 文档与命令

#### D1. 文档事实修正（DOC-1、DOC-2、DOC-3、DASH-3）

**级别**：P3　**预估**：S（1 小时）　**依赖**：A1/B1 定稿后（避免二次修改）

**改动**

| 位置 | 现状 | 改为 |
|---|---|---|
| `AGENTS.md:131`（及镜像 `CLAUDE.md`） | 「最后校验 `git diff --quiet -- dist`」 | 「最后检查 dist 是否陈旧；**只警告不失败**（构建产物含 hash，强门禁会频繁误红）」 |
| `AGENTS.md:171` | 「name 的值本身还被忽略」 | 「V2 官方支持 `name` 覆盖 ID；本项目不用它，是因为 2.0.26 实测含 `name` 时 `permissions` 会被解析进 `request.body`，见 `TestNoFrontmatterName`」 |
| `.github/workflows/test.yml:38` | 「OpenCode V2 只发现 AGENTS.md」 | 「OpenCode V2 优先 AGENTS.md，缺失时回退 CLAUDE.md」 |
| `README.md` §3.5 / `INSTALL.md` §AGENTS.md | 若仍暗示「只认 AGENTS.md」 | 同上 |

改完运行：

```bash
.\.venv\Scripts\python.exe -X utf8 .opencode\scripts\webnovel.py sync-agents-md
.\.venv\Scripts\python.exe -X utf8 .opencode\scripts\webnovel.py sync-agents-md --check
```

**验收**

- [ ] 两文件哈希一致。
- [ ] 文档中的门禁描述与 `test.yml` 实际行为一致。

---

#### D2. README 命令表与测试计数（DOC-4、TS-2）

**级别**：P3　**预估**：S（1 小时）

**证据**

- `README.md` §3.3 列 12 个 skill，实际 16 个（缺 `webnovel-doctor`、`webnovel-learn`、`webnovel-fanqie-write`、`webnovel-qimao-write`）。
- `README.md` §3.4 列 5 个 `/wn-*`，实际 7 个（缺 `wn-changes`、`wn-run-log`）。
- `README.md:218`「198 个测试文件」：`tests/` 下 198 个 `.py`，其中 `test_*.py` 为 196，另两个是 `__init__.py` 与 `mock_demo.py`。

**改动**

1. 补齐 §3.3 / §3.4 表格（一行一个，含触发场景）。
2. `README.md:218` 改为「196 个测试文件 + 2 个辅助模块（2999 用例）」或「198 个 `.py`（其中 196 个测试文件）」。
3. 同步 `docs/ARCHITECTURE.md:397` 的同类计数。
4. 若 `test_readme_accuracy.py` 解析这些字符串，同步更新它的期望。

**验收**

- [ ] `test_readme_accuracy.py` 通过。
- [ ] 表格行数与 `ls .opencode/skills`、`ls .opencode/commands` 一致。

---

#### D3. 文档链接与命令引用（DOC-5、OC-6）

**级别**：P3　**预估**：S（30 分钟）

**改动**

1. `.opencode/commands/wn-ssot-verify.md`：删除 `/wn-rebuild`，改为
   「建议用户确认后运行 `python .opencode/scripts/webnovel.py ssot rebuild`」。
2. `AGENTS.md:135` 的规范依据链接：把 `/docs/permissions/` 等换成对应的 `/v2/docs/...`（`migrate-v1` 仍指主站路径，因为 V2 迁移指南在 `/docs/migrate-v1/`）。
3. 全仓库扫一遍 `https://opencode.ai/docs/`，保留仍有效的 V1 兼容说明，其余加 `(V1 兼容页)` 标注或替换。

**验收**

- [ ] `grep -rn "wn-rebuild" .opencode README.md AGENTS.md` 零命中。
- [ ] 所有外链可访问（人工抽查）。

---

### WP-E Dashboard

#### E1. 写路径与暴露提示（DASH-1、DASH-2）

**级别**：P3　**预估**：S（1–2 小时）

**证据**

- `app.py:1845-1850`：备份失败 `except Exception: pass`，随后照常覆盖。
- `server.py:118`：`--host` 默认 127.0.0.1，但允许 `0.0.0.0`；`app.py:523-559` 的 Host/Origin 守卫允许任意 IP 字面量 + 已知端口，且无 Origin 的客户端一律放行。

**改动**

1. `/api/files/write`：
   - 备份失败时不阻断写入，但返回 `{"ok": true, "backup": false, "warning": "..."}`；
   - 或更严格：备份失败返回 500，不覆盖。二选一，推荐前者（本地工具，可用性优先），但必须让调用方看见。
2. `server.py`：当 `--host` 是通配地址时打印醒目警告：
   「LAN 内任何主机都可访问无鉴权的写接口；仅在可信网络使用。」
   可选：要求显式 `--allow-lan` 才允许 `0.0.0.0`。
3. `README`/`AGENTS` 的 Dashboard 段落补一句该风险。

**测试**

- `tests/test_dashboard_write_endpoints.py`：备份失败时响应含 `backup: false` 与 warning。
- Host 警告可作为一个纯函数单测（`warn_if_wildcard_host(host)`）。

**验收**

- [ ] 现有 Dashboard 安全测试全绿。
- [ ] 新测试在旧实现上失败。

---

## 3. 批次与 PR 计划

> 原则：一个 PR 一个主题；文档类最后做，避免描述未定的行为。

| PR | 批次 | 工作项 | 标题（Conventional Commits） | 依赖 |
|---|---|---|---|---|
| PR-1 | S0 | B1 | `fix: 预发布改用 next dist-tag 并串行化发布` | 维护者确认 dist-tag 策略 |
| PR-2 | S0 | A1 | `fix: 权限模式覆盖 SSOT 目录内文件与 MASTER_SETTING 大小写` | 无 |
| PR-3 | S1 | A2 | `fix: write-guard 解析 cd / find -delete / xargs / 脚本文件写目标` | PR-2 |
| PR-4 | S1 | B2、B3 | `fix: init 改用原子替换并清理随包依赖` | 无 |
| PR-5 | S1 | C1、C2 | `fix: state 写盘与 SQLite 同步顺序；异常可观测性` | 无 |
| PR-6 | S2 | A3、B4 | `refactor: 精确化 write-guard 路径匹配并清理发布元数据` | PR-3 |
| PR-7 | S2 | D1、D2、D3、E1 | `docs: 同步审查结论、命令表与 Dashboard 提示` | PR-1～6 全部合并 |

每个 PR 的正文模板：

```markdown
## 问题
（审查 ID + 一句话）

## 证据
（文件:行号；修复前失败的测试输出）

## 改动
（逐文件）

## 验证
- [ ] 新测试在旧代码上失败：<粘贴输出>
- [ ] 新测试通过：<粘贴输出>
- [ ] 全量：2999+ passed, 4 skipped
- [ ] 真机项（如有）：<记录>

## 风险与回滚
```

---

## 4. 验证矩阵

### 4.1 每次改动必跑

```bash
# 全量（约 2.5 分钟）
.\.venv\Scripts\python.exe -m pytest .opencode/scripts/data_modules/tests -q -p no:cov -o "addopts="
```

### 4.2 按工作项

| 工作项 | 命令 | 期望 |
|---|---|---|
| A1 | `pytest tests/test_agent_v2_permissions.py tests/test_opencode_v2_config.py -q -p no:cov -o "addopts="` | 新语义用例通过 |
| A2 | `pytest tests/test_write_guard_plugin.py -q -p no:cov -o "addopts="` | 绕过用例 blocked、反向用例 allowed |
| A3 | 同上 | 误杀用例 allowed |
| B1 | `pytest tests/test_workflow_hygiene.py -q ...` | YAML 静态断言通过 |
| B2 | `pytest tests/test_installer_integrity.py -q ...` | 失败路径保留旧目录 |
| B3 | `node .npm-package/scripts/build-bundle.js && node .npm-package/scripts/verify-bundle.js` | 通过，包内无未用依赖 |
| B4 | `pytest tests/test_manifest_consistency.py -q ...` | 版本断言通过 |
| C1 | `pytest tests/test_state_manager_sqlite_failure.py -q ...` | 失败时字段不丢 |
| C2 | `pytest tests/test_exception_observability.py -q ...` | 所有静默分支被标注 |
| D1 | `python .opencode/scripts/webnovel.py sync-agents-md --check` | 通过 |
| D2 | `pytest tests/test_readme_accuracy.py -q ...` | 通过 |
| E1 | `pytest tests/test_dashboard_write_endpoints.py -q ...` | 新响应字段 |

### 4.3 前端（若改动 Dashboard 前端）

```bash
cd .opencode/dashboard/frontend
npm ci
npm run lint
npm run test
npm run build
cd ../../../..
git diff --quiet -- .opencode/dashboard/frontend/dist || echo "dist 陈旧：需要一并提交"
```

> 注意：`dist` 提交进 git；`test.yml` 对陈旧只警告，但本计划要求发布前人工确认。

---

## 5. 真机验证清单（OpenCode 2.x）

> 本环境没有可运行的 OpenCode 二进制；以下项标注「必须」的，需要在有 OpenCode 2.x 的机器上执行并留记录。
> 参考：[/v2/docs/agents](https://opencode.ai/v2/docs/agents)、[/v2/docs/permissions](https://opencode.ai/v2/docs/permissions)。

| # | 操作 | 期望 | 必须？ |
|---|---|---|---|
| 1 | `opencode debug agents` | 6 个 agent 被发现；`permissions` 在顶层生效字段，不在 `request.body` | 必须 |
| 2 | 主 agent 尝试 Edit `.webnovel/state.json` | 权限层拒绝（工具不可见）；若绕过权限直接调 hook，write-guard 也拒绝 | 必须 |
| 3 | Edit `.story-system/events/x.event.json` | 拒绝（验证 OC-1 修复） | 必须 |
| 4 | Edit `.story-system/MASTER_SETTING.json` | 拒绝（Windows 与 POSIX 各一次，验证 OC-2） | 必须 |
| 5 | Edit `.story-system/commits/x.json` | 拒绝 | 必须 |
| 6 | Edit 普通章节 `.md` | 允许 | 必须 |
| 7 | `/wn-status`、`/wn-changes`、`/wn-run-log` | 正常输出 | 建议 |
| 8 | 插件加载日志 | `webnovel.write-guard` 出现在插件列表 | 必须 |
| 9 | `cd .webnovel && rm state.json`（在沙箱书里） | 被 write-guard 拒绝（验证 A2） | 建议 |

记录模板：

```text
OpenCode 版本：
操作系统：
用例 #：
结果（通过/失败）：
证据（命令输出/截图路径）：
```

---

## 6. 风险登记

| 风险 | 影响 | 概率 | 缓解 |
|---|---|---|---|
| 权限模式语义与文档不符（尾部 `/` 可能被当作前缀） | A1 改动无效或过度 | 低 | 真机验证 #3/#4；新模式覆盖更广，最坏是误拦而非放行 |
| write-guard 收紧导致误杀 | 用户关闭整层保护 | 中 | 每条收紧配反向放行测试；保留 `WEBNOVEL_DISABLE_WRITE_GUARD` |
| dist-tag 策略改变用户安装行为 | 用户拿到不同版本 | 中 | 维护者先拍板；README 明示 `latest`/`next` |
| `init` 原子化引入 staging 残留 | 用户目录出现 `.opencode-init-*` | 低 | `finally` 清理 + 测试断言无残留 |
| 清空 `.opencode/package.json` 依赖破坏某些用户扩展 | 插件依赖缺失 | 低 | 保留空文件作扩展点；在文档说明如何自行添加 |
| `save_state` 顺序调整影响投影时序 | 数据不一致 | 中 | 现有 SSOT/投影测试 + 新失败注入测试 |
| 无真实 OpenCode 可验证 | 权限层结论只是文档推断 | 高（本环境） | 在 PR 中显式标注未验证项，真机清单交维护者执行 |

---

## 7. 追踪矩阵

> 状态：`待办` / `进行中` / `已修` / `不修`。本文件是计划，初始全部为待办。

| ID | 工作项 | PR | 验证 | 状态 |
|---|---|---|---|---|
| PKG-1 | B1 | PR-1 | workflow 静态断言 + dry-run | 已修 |
| PKG-2 | B1 | PR-1 | workflow 静态断言 | 已修 |
| OC-1 | A1 | PR-2 | 新语义用例 + 真机 #3 | 已修 |
| OC-2 | A1 | PR-2 | 新语义用例 + 真机 #4 | 已修 |
| TS-1 | A1 | PR-2 | 匹配器单测 | 已修 |
| OC-3 | A2 | PR-3 | 绕过/反向用例 + 真机 #9 | 已修 |
| OC-4 | A3 | PR-6 | 删除后无引用 | 已修 |
| OC-7 | A3 | PR-6 | 误杀用例 | 已修 |
| PKG-3 | B2 | PR-4 | 失败注入测试 | 已修 |
| PKG-4 | B3 | PR-4 | bundle verify | 已修 |
| OC-5 | B3 | PR-4 | bundle verify | 已修 |
| CODE-1 | C1 | PR-5 | 同步失败注入测试 | 已修 |
| CODE-2 | C2 | PR-5 | AST 静态测试 | 已修 |
| PKG-5 | B4 | PR-6 | manifest 一致性测试 | 已修 |
| PKG-6 | B4 | PR-6 | workflow 静态检查 | 已修 |
| DOC-1 / DASH-3 | D1 | PR-7 | 文档对照 | 已修 |
| DOC-2 | D1 | PR-7 | 文档对照 | 已修 |
| DOC-3 | D1 | PR-7 | 文档对照 | 已修 |
| DOC-4 | D2 | PR-7 | `test_readme_accuracy` | 已修 |
| TS-2 | D2 | PR-7 | `test_readme_accuracy` | 已修 |
| DOC-5 | D3 | PR-7 | 链接抽查 | 已修 |
| OC-6 | D3 | PR-7 | `grep wn-rebuild` 零命中 | 已修 |
| DASH-1 | E1 | PR-7 | Dashboard 端点测试 | 已修 |
| DASH-2 | E1 | PR-7 | 纯函数单测 | 已修 |

---

## 8. 附录

### 8.1 官方文档索引（本次审查实际使用）

| 主题 | 链接 |
|---|---|
| V2 权限（规则数组、通配语义、大小写、agent 追加） | https://opencode.ai/v2/docs/permissions |
| V2 Agent（frontmatter 字段、name 覆盖 ID） | https://opencode.ai/v2/docs/agents |
| V2 Skills（frontmatter、发现路径、`name` 是展示名） | https://opencode.ai/v2/docs/skills |
| V2 Commands（frontmatter 字段、`$ARGUMENTS`、shell 块） | https://opencode.ai/v2/docs/commands |
| V2 Plugins（本地插件发现、package.json 依赖安装） | https://opencode.ai/v2/docs/plugins |
| V1 → V2 迁移（配置/agent/命令/skill/AGENTS.md） | https://opencode.ai/docs/migrate-v1/ |
| 插件 V1 → V2 迁移（`setup(ctx)`、hook 形状） | https://opencode.ai/docs/build/plugins/migrate-v1 |
| 官方配置 Schema | https://opencode.ai/config.json |

### 8.2 本计划引用的仓库文件

- `.opencode/opencode.json`
- `.opencode/agents/*.md`（6 个）
- `.opencode/plugins/write-guard.js`
- `.opencode/commands/wn-ssot-verify.md`
- `.opencode/package.json` / `.opencode/package-lock.json`
- `.github/workflows/{test,npm-publish,semver,manifest}.yml`
- `.npm-package/{package.json,scripts/build-bundle.js,scripts/verify-bundle.js,src/commands/init.js,src/commands/update.js}`
- `.opencode/scripts/data_modules/{state_manager.py,migrate_agents_v2_permissions.py}`
- `.opencode/dashboard/{app.py,server.py}`
- `tests/`：`test_agent_v2_permissions.py`、`test_opencode_v2_config.py`、`test_write_guard_plugin.py`、`test_workflow_hygiene.py`、`test_installer_integrity.py`、`test_manifest_consistency.py`、`test_readme_accuracy.py`、`test_dashboard_write_endpoints.py`
- `AGENTS.md` / `CLAUDE.md` / `README.md` / `INSTALL.md` / `docs/ARCHITECTURE.md`

### 8.3 审查基线数据

| 项 | 值 |
|---|---|
| 基线 commit | `688687fa` |
| 全量测试 | 2999 passed, 4 skipped（156.08s） |
| Python（本地 venv） | 3.12.14 |
| Python（CI） | 3.11 |
| 测试文件 | 196 个 `test_*.py`（`tests/` 下共 198 个 `.py`） |
| OpenCode 集成资产 | 16 skills / 6 agents / 7 commands / 1 plugin |
| CLI 顶层命令 | 44 |
| Dashboard 页面 | 12 |
| 前端测试文件 | 9 |

---

*本文件只是计划，未包含任何代码改动；完成后请在追踪矩阵更新状态，并按 §3 的 PR 批次推进。*

---
name: webnovel-install
description: 自动安装 Webnovel Writer。触发条件："安装"、"重新安装"、"更新"、"安装依赖"、"setup"、"初始化环境"。
compatibility: opencode
---

# Webnovel Writer 安装

> **前置要求：OpenCode 2.x**（本项目已放弃 V1 兼容）。`opencode.json` 使用 V2 原生键
> （`$schema` + 顶层 `permissions`），V1 遇到 `permissions` 会以 rc=1 拒绝加载整份配置。
> 需要 V1 请用 v3.1.x 及更早版本。

## 目标

一键安装或更新 Webnovel Writer 插件到当前 OpenCode 工作区。

## 安装

```bash
npx @cszx/webnovel-writer-opencode init
```

离线包内置，无需联网下载。自动检测 Python 并安装依赖。

## 命令

| 命令 | 说明 |
|------|------|
| `npx @cszx/webnovel-writer-opencode init` | 安装工作目录 |
| `npx @cszx/webnovel-writer-opencode update` | 更新到最新版 |
| `npx @cszx/webnovel-writer-opencode uninstall` | 卸载 |

## 安装选项

| 选项 | 说明 |
|------|------|
| `--offline` | 仅使用离线包，不联网 |
| `--mirror URL` | 指定下载镜像（国内推荐 ghproxy.com） |
| `--no-pip` | 跳过 Python 依赖安装 |
| `--quiet`, `-q` | 跳过欢迎界面 |

## 安装过程

1. **检测环境** — Node.js ≥ 22、Python ≥ 3.10
2. **部署工具链** — 从离线包（或网络下载）解压 `.opencode/`（只含运行时：scripts / agents / skills / commands / plugins / 面板 `dist` / 参考数据）
3. **安装 Python 依赖** — `pip install -r requirements.txt`
4. **完成** — 在 OpenCode 中打开工作目录，开始写作

## 常见问题

| 问题 | 解决 |
|------|------|
| Node.js 版本过低 | 升级至 Node.js ≥ 22：https://nodejs.org/ |
| 下载失败 | 国内网络使用 `--mirror https://ghproxy.com/` |
| pip 安装失败 | 检查 Python ≥ 3.10，或用 `--no-pip` 跳过后手动安装 |
| 安装后异常 | 删除 `.opencode/` 重新运行 init |
| 完全移除 | `npx @cszx/webnovel-writer-opencode uninstall` |
| **模型看不到任何"项目说明"** | 这是预期：npm 安装不再分发 `AGENTS.md`（见下）。需要就给自己的书写一份简短的 `AGENTS.md` |

## OpenCode 版本要求

| 版本 | 要求 |
|------|------|
| **2.x** | 直接可用（唯一支持的版本） |
| 1.x | 不支持；请用 v3.1.x 及更早版本 |

### 关于 `AGENTS.md`（npm 不再分发）

- **npm 安装不分发 `AGENTS.md` / `CLAUDE.md`**（v4.7 起）。这两份是**工具仓库自己的开发规范**
  （pytest 命令、commit 规范、架构、发版流程，约 50 KB）：装进写书工作区会被 OpenCode
  当项目规则加载——既占上下文，里面的开发者规则对作者也是误导。安装器不再写入它们，
  也不再因缺它而警告；旧版（2.9.2-16 ～ 4.6.x）装过的工作区可手动删除根的这两个镜像文件
  （不影响 `.opencode/` 里的 skills / agents）。
- **写书项目要项目说明，请自己写**：在工作区根放一份简短的 `AGENTS.md`，例如：

  ```markdown
  # 本书项目说明
  - 这是写作项目，不是代码仓库；正文在 `正文/`，设定在 `设定集/`，大纲在 `大纲/`。
  - 写章用 `/webnovel-write`（多章用 `/webnovel-write-batch`）；审查用 `/webnovel-review`。
  - 不要手改 `.webnovel/` 与 `.story-system/` 的运行时文件，写入只经 CLI（如 `chapter-commit`）。
  ```

  OpenCode 2.x 优先读同目录 `AGENTS.md`，没有会回退 `CLAUDE.md`（V2 保留该 fallback）——写一份即可。
- **工具仓库自身**（git clone 的开发者）：`CLAUDE.md` 是正本、`AGENTS.md` 是其逐字节镜像；
  改完 `CLAUDE.md` 运行 `python .opencode/scripts/webnovel.py sync-agents-md`（CI 会 `--check`）。
  不要把 `AGENTS.md` 加进 `.gitignore`——它在仓库里是正式产物。

### 不要开启 `formatter`

OpenCode 内置的格式化器（prettier / biome）覆盖 `.md`，而**章节正文全是 `.md`**。
开启会把已发布正文重排折行、规范空白——那是改你的作品；且格式化在写盘**之后**
才跑，拦不住。本项目的配置已显式关闭，升级或合并配置时留意别被打开。

## 已知的 OpenCode 自动改写（实测行为，无需处理）

1. 每次运行 OpenCode 都会往 `.opencode/opencode.json` 插入 `"$schema"` 键，
   并往 `.opencode/package.json` 追加 `@opencode-ai/plugin` 依赖。回退后下次运行
   又会出现，属宿主的迁移/依赖管理行为，无副作用。
2. 官方 "Migrate my OpenCode configuration" 提示词会重写整份配置——跑完核对
   `$schema`、顶层 `permissions` 与 `external_directory: ask` 仍在即可。本项目是
   V2-only，不需要为 V1 保留"安全形态"；旧版 OpenCode 1.x 读这份配置会被 rc=1 拒绝。

# Webnovel Writer OpenCode Edition

网文 AI 写作工具链 — 一键安装器（lujih 分支）。

## 安装

```bash
npx @cszx/webnovel-writer-opencode init
```

**环境要求**：Node.js ≥ 22、Python ≥ 3.10、**OpenCode 2.x**（本项目只适配 OpenCode 2；1.x 已不支持）。

## 命令

| 命令 | 说明 |
|------|------|
| `npx @cszx/webnovel-writer-opencode init` | 初始化写作工作目录 |
| `npx @cszx/webnovel-writer-opencode update` | 更新写作工具链 |
| `npx @cszx/webnovel-writer-opencode uninstall` | 卸载 |

## init 选项

| 选项 | 说明 |
|------|------|
| `--offline` | 仅使用离线包，不联网 |
| `--mirror URL` | 指定下载镜像 |
| `--no-pip` | 跳过 Python 依赖安装 |
| `--quiet`, `-q` | 跳过欢迎界面 |

## 下一步

安装完成后，编辑 `.env` 文件配置 API Key，然后在工作目录用 **OpenCode** 打开并开始写作（本项目只适配 OpenCode；不再支持 Claude Code / Codex 等其它宿主）。

> 安装只解压 `.opencode/` 工具链。仓库根的项目说明（`AGENTS.md` / `CLAUDE.md`）与测试、面板源码、开发脚本**不随包分发**——它们是开发本工具的规范/资产，不属于写书项目；写书项目要项目说明请自己写一份简短的 `AGENTS.md`。


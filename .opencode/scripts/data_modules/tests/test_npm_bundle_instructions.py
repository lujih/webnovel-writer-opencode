"""npm 离线包**不得**携带仓库根的 AGENTS.md / CLAUDE.md。

## 为什么反转了这条契约

早期版本把这两份文件当「项目说明」随包发到工作区根，理由是 OpenCode 2 会
发现并加载 AGENTS.md。但它们的实际内容是**开发 webnovel-writer 这个工具的
工程规范**（pytest 命令、commit 规范、架构说明、发版流程）——装进写书项目后
会被 OpenCode 当成项目规则加载：写一章的上下文里塞进 50 KB 开发者指令，而且
里面的「改代码前跑测试」「不要自动 commit」之类的规则对作者是误导。

所以现在的契约是反向的：**包内不得出现、安装器不得写入、verify 出现即失败**。
写书项目要项目说明，由作者自己写。

回归测试覆盖：离线包 tar 不含二文件（任何位置）；verify-bundle 有反向断言；
build-bundle 不再把它们加进 entries；init/update 不再 import 或调用
extractRootDocs；extract.js 不再导出它；uninstall 仍保留「逐字节镜像才删」的
旧残留清理。
"""
import json
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[4]
NPM_DIR = REPO_ROOT / ".npm-package"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node 不在 PATH")

BUNDLE = NPM_DIR / "offline" / "opencode-bundle.tar.gz"


def _run(args, cwd=None, check=True):
    r = subprocess.run(args, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180)
    if check and r.returncode != 0:
        raise AssertionError(
            f"命令失败 rc={r.returncode}\nstdout:\n{r.stdout}\nstderr:\n{r.stderr}")
    return r


@needs_node
class TestBundleExcludesRootDocs:
    def test_tarball_has_no_root_docs(self):
        """真实跑构建再解包：任何位置都不得出现 AGENTS.md / CLAUDE.md。"""
        _run([NODE, "scripts/build-bundle.js"], cwd=NPM_DIR)
        assert BUNDLE.is_file(), "构建未产出离线包"

        with tarfile.open(BUNDLE, "r:gz") as tf:
            names = tf.getnames()
            assert ".opencode/opencode.json" in names, "离线包缺 .opencode/（构建异常）"
            leaked = [n for n in names if n.split("/")[-1] in ("AGENTS.md", "CLAUDE.md")]
            assert not leaked, f"离线包仍携带工具仓库的工程规范：{leaked}"
            # 连根级条目都不该有（包 ≡ .opencode/ 一棵树）
            roots = [n for n in names if "/" not in n]
            assert not roots, f"tar 根出现了 .opencode/ 之外的文件：{roots}"

    def test_verify_bundle_bans_root_docs(self):
        """verify-bundle（prepublishOnly 会跑）必须把二文件列为『不得出现』。"""
        text = (NPM_DIR / "scripts" / "verify-bundle.js").read_text(encoding="utf-8")
        assert "不应出现在离线包中" in text, "verify-bundle 缺少对 AGENTS/CLAUDE 的反向断言"
        assert "for (const banned of ['AGENTS.md', 'CLAUDE.md'])" in text
        # 旧的「必须存在」清单里不应再有它们
        assert "    'AGENTS.md',\n" not in text
        assert "    'CLAUDE.md',\n" not in text

    def test_verify_bundle_checks_consistency_modules(self):
        """一致性/审计链的关键模块缺一个，安装后对应能力就整个失效——但构建仍成功。"""
        text = (NPM_DIR / "scripts" / "verify-bundle.js").read_text(encoding="utf-8")
        for module in ("canon_locks.py", "state_change_log.py", "projection_log.py"):
            assert module in text, f"verify-bundle 未校验 {module}"

    def test_verify_bundle_globs_lazy_chunk(self):
        """懒加载页面是 content-hash chunk，路径不可硬编码，必须按前缀 glob。"""
        text = (NPM_DIR / "scripts" / "verify-bundle.js").read_text(encoding="utf-8")
        assert "ChangesPage-" in text
        assert "readdirSync" in text

    def test_build_warns_about_untracked_files(self):
        """未 `git add` 的新文件不会进包，而构建会静默成功——必须有警告。"""
        text = (NPM_DIR / "scripts" / "build-bundle.js").read_text(encoding="utf-8")
        assert "未被 git 跟踪" in text
        assert "不会进包" in text


class TestNoRootDocsInSources:
    def test_build_script_no_longer_adds_docs(self):
        text = (NPM_DIR / "scripts" / "build-bundle.js").read_text(encoding="utf-8")
        assert "docEntries" not in text, "build-bundle 仍在把根文档加入 tar entries"
        assert "说明文件已入包" not in text

    @pytest.mark.parametrize("cmd", ["init.js", "update.js"])
    def test_installers_no_longer_extract_root_docs(self, cmd):
        text = (NPM_DIR / "src" / "commands" / cmd).read_text(encoding="utf-8")
        assert "extractRootDocs" not in text, f"{cmd} 仍在调用/导入 extractRootDocs"
        assert "未发现 AGENTS.md" not in text, f"{cmd} 仍在警告缺少 AGENTS.md"

    def test_extract_js_no_longer_exports_root_docs(self):
        text = (NPM_DIR / "src" / "core" / "extract.js").read_text(encoding="utf-8")
        assert "export async function extractRootDocs" not in text
        assert "extractRootDocs" not in text


class TestUninstallOnlyRemovesUntouchedMirror:
    def test_preserves_user_edited_instructions(self):
        """旧版本装过的镜像仍要清理；但只删逐字节镜像，用户改过的不碰。"""
        text = (NPM_DIR / "src" / "commands" / "uninstall.js") \
            .read_text(encoding="utf-8")
        assert "readFileSync(agents).equals(readFileSync(claude))" in text, (
            "卸载应以 AGENTS==CLAUDE 逐字节相等作为可删除条件")
        assert "旧版本安装器曾把" in text, "应说明为何已不分发却仍保留清理逻辑"


# ── 开发 / CI 资产不进包 ───────────────────────────────────────────────
DEV_ONLY_PREFIXES = (
    ".opencode/scripts/data_modules/tests/",
    ".opencode/scripts/tests/",
    ".opencode/scripts/benchmarks/",
    ".opencode/evals/",
    ".opencode/skills/webnovel-review/evals/",
    ".opencode/skills/webnovel-write/evals/",
    ".opencode/dashboard/frontend/src/",
)
DEV_ONLY_FILES = (
    ".opencode/dashboard/frontend/design.md",
    ".opencode/dashboard/frontend/eslint.config.js",
    ".opencode/dashboard/frontend/index.html",
    ".opencode/dashboard/frontend/package.json",
    ".opencode/dashboard/frontend/package-lock.json",
    ".opencode/dashboard/frontend/vite.config.js",
    ".opencode/dashboard/frontend/vitest.config.js",
    ".opencode/scripts/check_py311_compat.py",
    ".opencode/scripts/gen_manifest.py",
    ".opencode/scripts/gen_architecture_svg.py",
    ".opencode/scripts/idempotency_probe.py",
    ".opencode/scripts/conftest.py",
    ".opencode/scripts/.coveragerc",
    ".opencode/scripts/requirements-dev.txt",
    ".opencode/scripts/run_tests.ps1",
    ".opencode/scripts/skills-lock.json",
    ".opencode/scripts/data_modules/projection_snapshot.py",
)


@needs_node
class TestBundleExcludesDevOnlyAssets:
    """测试套件、evals、面板源码、开发脚本、别家工具残留——统统不该进发布包。"""

    def test_tarball_has_no_dev_only_assets(self):
        _run([NODE, "scripts/build-bundle.js"], cwd=NPM_DIR)
        with tarfile.open(BUNDLE, "r:gz") as tf:
            names = tf.getnames()

        leaked_prefix = [n for n in names if n.startswith(DEV_ONLY_PREFIXES)]
        assert not leaked_prefix, f"开发资产仍在包里：{leaked_prefix[:8]}"
        leaked_files = [n for n in names if n in DEV_ONLY_FILES]
        assert not leaked_files, f"开发文件仍在包里：{leaked_files}"
        # 连带：任何 test_*.py 都不该留下（防止新测试目录漏网）
        test_like = [n for n in names
                     if "/tests/" in n or n.rsplit("/", 1)[-1].startswith("test_")]
        assert not test_like, f"包里仍有测试文件：{test_like[:8]}"

    def test_runtime_assets_survive(self):
        """排除不能误伤运行时：核心脚本、skills、agents、面板构建产物都还在。"""
        with tarfile.open(BUNDLE, "r:gz") as tf:
            names = set(tf.getnames())
        for required in (
            ".opencode/scripts/webnovel.py",
            ".opencode/scripts/data_modules/context_manager.py",
            ".opencode/scripts/data_modules/chapter_commit_service.py",
            ".opencode/scripts/data_modules/ssot_enforcer.py",
            ".opencode/skills/webnovel-write/SKILL.md",
            ".opencode/agents/context-agent.md",
            ".opencode/dashboard/frontend/dist/index.html",
            ".opencode/dashboard/app.py",
            ".opencode/dashboard/requirements.txt",
            ".opencode/opencode.json",
            ".opencode/plugins/write-guard.js",
        ):
            assert required in names, f"排除开发资产时误伤了运行时文件：{required}"
        dist_assets = [n for n in names if n.startswith(".opencode/dashboard/frontend/dist/assets/")]
        assert len(dist_assets) >= 10, f"面板构建产物不完整：{len(dist_assets)} 个"

    def test_verify_script_bans_dev_assets(self):
        text = (NPM_DIR / "scripts" / "verify-bundle.js").read_text(encoding="utf-8")
        assert "bannedDevAssets" in text, "verify-bundle 缺少对开发资产的反向断言"
        for banned in (
            ".opencode/scripts/data_modules/tests",
            ".opencode/scripts/tests",
            ".opencode/scripts/benchmarks",
            ".opencode/dashboard/frontend/src",
            ".opencode/scripts/skills-lock.json",
        ):
            assert f"'{banned}'" in text, f"verify-bundle 的反向清单缺 {banned}"

    def test_build_script_declares_dev_only_rules(self):
        text = (NPM_DIR / "scripts" / "build-bundle.js").read_text(encoding="utf-8")
        assert "DEV_ONLY_PREFIXES" in text and "DEV_ONLY_FILES" in text
        assert "isDevOnly(rel)" in text, "collectFiles 没有应用开发资产排除"



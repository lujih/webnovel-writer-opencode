"""README 里的公开数字必须与仓库实际一致。

README 是 211 star 公开仓库的第一印象，而它此前严重滞后：写着"13 个
Skills / 28 个子命令 / 审查 13 维度 / 60+ 数据模块 / 59 个测试文件"，
实际是 16 / 38 / 6 / 72 / 98。目录树还漏掉了 commands/、plugins/、
opencode.json，并引用了根本不存在的 README_CN.md。

这类漂移不会让任何测试失败，所以在此钉住。
"""
import os
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[4]
README = REPO_ROOT / "README.md"
OPENCODE = REPO_ROOT / ".opencode"

SKILLS_DIR = OPENCODE / "skills"
AGENTS_DIR = OPENCODE / "agents"
COMMANDS_DIR = OPENCODE / "commands"
SCRIPTS = OPENCODE / "scripts"
DATA_MODULES = SCRIPTS / "data_modules"
TESTS = DATA_MODULES / "tests"


@pytest.fixture(scope="module")
def readme():
    return README.read_text(encoding="utf-8")


class TestNoPhantomFiles:
    def test_no_reference_to_nonexistent_file(self, readme):
        """README 曾把本文件称作 README_CN.md——该文件不存在。"""
        assert "README_CN.md" not in readme, (
            "README 引用了不存在的 README_CN.md"
        )

    def test_all_referenced_paths_exist(self, readme):
        """README 中形如 `path/` 的仓库内引用必须真实存在。

        基目录要试两处：仓库根，以及 `.opencode/`——表格里的裸路径
        （`genres/`、`references/csv/`）是相对 `.opencode/` 的，直接按仓库根
        解析会把它们误判为缺失。
        """
        missing = []
        for m in re.finditer(r"`([A-Za-z0-9_./-]+/)`", readme):
            rel = m.group(1)
            if rel.startswith(("http", "~")):
                continue
            if not any((base / rel.rstrip("/")).exists()
                       for base in (REPO_ROOT, OPENCODE)):
                missing.append(rel)
        assert not missing, f"README 引用了不存在的路径: {sorted(set(missing))}"


class TestDocumentedCountsAreReal:
    def _count(self, pattern, readme, label):
        m = re.search(pattern, readme)
        assert m, f"README 未找到 {label} 的数字"
        return int(m.group(1))

    def test_skill_count(self, readme):
        actual = len([d for d in SKILLS_DIR.iterdir() if d.is_dir()])
        claimed = self._count(r"`\.opencode/skills/`.*?（(\d+) 个 Skills", readme,
                              "skills") if re.search(
            r"`\.opencode/skills/`.*?（(\d+) 个 Skills", readme) else None
        if claimed is None:
            claimed = int(re.search(r"skills/\s+# (\d+) 个 Skills", readme).group(1))
        assert claimed == actual, f"README 说 {claimed} 个 skill，实际 {actual}"

    def test_agent_count(self, readme):
        actual = len(list(AGENTS_DIR.glob("*.md")))
        claimed = int(re.search(r"agents/\s+# (\d+) 个 Agent", readme).group(1))
        assert claimed == actual, f"README 说 {claimed} 个 agent，实际 {actual}"

    def test_command_count(self, readme):
        actual = len(list(COMMANDS_DIR.glob("*.md")))
        claimed = int(re.search(r"commands/\s+# (\d+) 个只读", readme).group(1))
        assert claimed == actual, f"README 说 {claimed} 个 command，实际 {actual}"

    def test_cli_subcommand_count(self, readme):
        """从 argparse 权威的 choices 列表取数。

        不要扫 `--help` 的对齐输出：argparse 会按终端宽度折行，
        `master-outline-sync` 被折成独立一行后就没有"命令名 + 空格"了，
        按 `^\\s{4}[a-z-]+\\s` 匹配会**漏掉它**——我第一版就是这么把
        38 数成 37 的。usage 行里的 `{a,b,c}` 集合不折行，才可靠。
        """
        import subprocess
        import sys

        proc = subprocess.run(
            [sys.executable, "-X", "utf8",
             str(REPO_ROOT / ".opencode" / "scripts" / "webnovel.py"), "--help"],
            capture_output=True, text=True, encoding="utf-8", cwd=REPO_ROOT,
            env={**os.environ, "COLUMNS": "4000"},
        )
        text = proc.stdout + proc.stderr
        # usage 里先出现的是 `--mode` 的 choices（{default,fast,minimal}），
        # 必须挑**最长**的那个花括号集合——子命令集合才有 37+ 项。
        candidates = re.findall(r"\{([a-z0-9,-]+)\}", text)
        names = set()
        if candidates:
            longest = max(candidates, key=len)
            names = {n for n in longest.split(",") if n}
        assert "master-outline-sync" in names, (
            "解析结果缺少 master-outline-sync——折行处理可能又变了"
        )
        claimed = int(re.search(r"webnovel\.py\s+# CLI 统一入口（(\d+) 个子命令）",
                                readme).group(1))
        assert claimed == len(names), \
            f"README 说 {claimed} 个子命令，argparse 实际注册 {len(names)} 个"

    def test_module_and_test_counts(self, readme):
        claimed_mod = int(re.search(r"data_modules/\s+# 核心数据模块（(\d+) 个）",
                                    readme).group(1))
        claimed_test = int(re.search(r"tests/\s+# 测试（(\d+) 个测试文件",
                                     readme).group(1))
        actual_mod = len(list(DATA_MODULES.glob("*.py")))
        # 只数 test_*.py：tests/ 下还有 __init__.py / mock_demo.py 与共享辅助模块，
        # 把它们算成“测试文件”会让 README 的数字虚高两个以上。
        actual_test = len(list(TESTS.glob("test_*.py")))
        assert claimed_mod == actual_mod, \
            f"README 说 {claimed_mod} 个模块，实际 {actual_mod}"
        assert claimed_test == actual_test, \
            f"README 说 {claimed_test} 个测试文件，实际 {actual_test}"


class TestReviewDimensions:
    def test_review_is_6_dimensions_not_13(self, readme):
        """README 曾写"13 维度"，代码里只检查 6 个。"""
        reviewer = (AGENTS_DIR / "reviewer.md").read_text(encoding="utf-8")
        assert "只检查以下 6 个维度" in reviewer, \
            "reviewer.md 不再声明 6 维度——若确有变更，请同步更新 README"
        assert "13 维度" not in readme, (
            "README 仍写 13 维度；实际只有 6 个（设定/时间线/连贯/角色/逻辑/规则）"
        )


DOCS_DIR = REPO_ROOT / "docs"
# 带日期的审查报告 / 已实施的 spec：保留旧数值是刻意的，不算陈旧
HISTORICAL_DOCS = ("workflow-review-report.md", "review-polish-refactor-spec.md")


class TestOperationalDocsHaveNoStaleMarkers:
    """面向使用者的文档里不得残留已废除的标记。

    范围只含**运维文档**（根 md + docs/，排除 docs/superpowers/）。
    `docs/superpowers/` 与带日期的审查报告是**历史记录**——它们记录"当时是什么
    样"本来就该保留旧数值，改写等于篡改记录。
    """

    @pytest.fixture(scope="class")
    def live_docs(self):
        files = [README, REPO_ROOT / "INSTALL.md", REPO_ROOT / "CLAUDE.md",
                 DOCS_DIR / "README.md", REPO_ROOT / ".npm-package" / "README.md"]
        files += [p for p in DOCS_DIR.rglob("*.md") if "superpowers" not in p.parts]
        return [p for p in files if p.is_file() and p.name not in HISTORICAL_DOCS]

    # DSH 适配层已删除。豁免两类行：一是刻意的决策说明（"不追求 DSH 原生化"），
    # 二是陈述其已被移除的句子（"`.dsh/` 镜像层……已删除"）——它们都不是把 DSH
    # 当成现有能力在描述。
    DSH_ALLOWED = ("不追求 DSH", "v8", "dsh-baseline",
                   "DeepSeek Harness 侧", "已删除", "已移除")

    def test_no_dsh_residue(self, live_docs):
        offenders = []
        for path in live_docs:
            for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                low = line.lower()
                if ("dsh-sync" in low or ".dsh/" in low
                        or "dsh-adaptation" in low):
                    if not any(a in line for a in self.DSH_ALLOWED):
                        offenders.append(f"{path.name}:{i}")
        assert not offenders, f"仍把 DSH 适配当现有能力: {offenders}"

    def test_no_stale_counts(self, live_docs):
        stale = {
            "28 个子命令": "现为 38 个顶层子命令",
            "13 个 Skills": "现为 16 个",
            "README_CN.md": "该文件不存在",
            "59 个测试文件": "现为 100 个",
        }
        offenders = []
        for path in live_docs:
            text = path.read_text(encoding="utf-8")
            for marker, why in stale.items():
                # 用前后边界防止子串误判：「159 个测试文件」包含子串
                # 「59 个测试文件」，纯 `in` 会把正确的新计数当成过期标记。
                pattern = re.compile(r"(?<!\d)" + re.escape(marker) + r"(?!\d)")
                m = pattern.search(text)
                if m:
                    offenders.append(f"{path.name}: {marker}（{why}）")
        assert not offenders, offenders

    def test_review_dimensions_not_stated_as_13(self, live_docs):
        offenders = [p.name for p in live_docs
                     if "13 维度" in p.read_text(encoding="utf-8")]
        assert not offenders, (
            f"这些现行文档把审查维度写成 13（实为 6）: {offenders}"
        )


class TestV2AssetsAreAdvertised:
    """OpenCode v2 适配是对外可见的特性，README 应当说明。"""

    def test_mentions_opencode_json(self, readme):
        assert "opencode.json" in readme

    def test_mentions_agents_md_requirement(self, readme):
        assert "AGENTS.md" in readme
        assert "sync-agents-md" in readme, (
            "README 未告诉 v2 用户克隆后要生成 AGENTS.md"
        )

    def test_warns_about_formatter(self, readme):
        """内置 formatter 覆盖 .md，会重排章节正文——必须警告。"""
        assert "formatter" in readme.lower()

    def test_lists_diagnostic_commands(self, readme):
        for name in ("/wn-status", "/wn-doctor", "/wn-ssot-verify", "/wn-where"):
            assert name in readme, f"README 未列出诊断命令 {name}"

class TestDebtTrackerIsNotPhantom:
    """`DebtTracker` 类在代码里根本不存在。

    README 曾在特性表与子系统表各写一次，`webnovel-delete/SKILL.md`
    也把它当成会"自动调整"的东西来警告。真实实现是
    `index_debt_mixin.py` 的 `create_debt`/`create_simple_debt`/`pay_debt`/
    `accrue_interest`，没有名为 DebtTracker 的类。

    文档漂移不会让任何测试失败，所以在此钉住。
    """

    def test_class_does_not_exist_in_code(self):
        hits = [
            str(p.relative_to(REPO_ROOT))
            for p in SCRIPTS.rglob("*.py")
            if "tests" not in p.parts
            and re.search(r"^\s*class\s+DebtTracker\b",
                          p.read_text(encoding="utf-8"), re.M)
        ]
        assert not hits, (
            "DebtTracker 类现在真的存在了——若如此，请更新 README 的说明"
            f"（本测试假定它不存在）: {hits}"
        )

    def test_no_doc_advertises_it(self):
        docs = [README, REPO_ROOT / "AGENTS.md", REPO_ROOT / "CLAUDE.md",
                REPO_ROOT / ".npm-package" / "README.md"]
        docs += list((OPENCODE / "skills").rglob("SKILL.md"))
        offenders = []
        for path in docs:
            if not path.is_file():
                continue
            for i, line in enumerate(
                    path.read_text(encoding="utf-8").splitlines(), 1):
                if "DebtTracker" not in line:
                    continue
                # 允许"此前描述过、但已删除"的纠正性说明
                if any(m in line for m in ("并不存在", "此前", "零命中", "不存在")):
                    continue
                offenders.append(f"{path.relative_to(REPO_ROOT)}:{i}")
        assert not offenders, (
            f"这些文档仍把 DebtTracker 当现有机制描述（代码里没有该类）: {offenders}"
        )


class TestVersioningClaimsMatchCi:
    """AGENTS.md 的发版段落曾自相矛盾：正文说"不 bump"，注意段说"CI 取最高优先级 bump"。"""

    @pytest.fixture(scope="class")
    @classmethod
    def workflow(cls):
        wf = REPO_ROOT / ".github" / "workflows" / "manifest.yml"
        assert wf.is_file(), "manifest.yml 不存在——发版说明需要重写"
        return wf.read_text(encoding="utf-8")

    def test_ci_does_no_semver_math(self, workflow):
        """断言的前提：CI 真的不做 semver 运算、也不打 tag。"""
        assert "git tag" not in workflow, (
            "manifest.yml 现在会打 tag 了——请更新 AGENTS.md 的发版说明"
        )
        for marker in ("major", "minor", "patch"):
            assert marker not in workflow.lower(), (
                f"manifest.yml 出现 semver 关键词 {marker}，发版说明需重写"
            )

    # 同一行内出现这些词，说明这句话是在"否定"它，而不是在推荐它。
    NEGATIONS = ("并不存在", "不存在", "别依赖", "未实现", "没有实现")
    CLAIM = "CI 取最高优先级的 bump"

    def test_agents_md_does_not_claim_auto_bump(self):
        """判定必须**行级**：早先写成 `CLAIM not in text or "并不存在" in text`，
        结果任何一段带"并不存在"的纠正性说明（如 DebtTracker 段落）都会让整篇
        豁免，把没改的 HEAD 文本也判绿。只有承载这句话的那一行自己带否定词才算。
        """
        for name in ("AGENTS.md", "CLAUDE.md"):
            text = (REPO_ROOT / name).read_text(encoding="utf-8")
            for i, line in enumerate(text.splitlines(), 1):
                if self.CLAIM not in line:
                    continue
                assert any(n in line for n in self.NEGATIONS), (
                    f"{name}:{i} 仍把「{self.CLAIM}」当真（该行没有否定词）: {line.strip()}"
                )


class TestReviewerLineAnchorsPointAtExclusion:
    """AGENTS.md 用 reviewer.md 的行号当作"这些维度被排除"的证据。

    行号会随正文增删漂移，而漂移后句子仍然读起来通顺——所以必须校验
    被引用的那几行真的在讲排除。
    """

    ANCHOR_RE = re.compile(r"reviewer\.md:([\d,]+)")

    def test_anchors_are_accurate(self):
        agents = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
        m = self.ANCHOR_RE.search(agents)
        assert m, "AGENTS.md 不再用 reviewer.md 行号作证据——若改为不用行号，删掉本测试"
        lineno_list = [int(x) for x in m.group(1).split(",") if x.strip()]

        lines = (AGENTS_DIR / "reviewer.md").read_text(
            encoding="utf-8").splitlines()
        bad = []
        for n in lineno_list:
            if n > len(lines):
                bad.append(f":{n} 超出文件长度 {len(lines)}")
                continue
            text = lines[n - 1]
            if not any(k in text for k in ("不检查", "不在", "由 polish", "排除")):
                bad.append(f":{n} = {text.strip()[:40]!r}")
        assert not bad, (
            f"AGENTS.md 引用的 reviewer.md 行号未指向排除说明: {bad}"
        )


class TestBatchSkillRoundLimitConsistent:
    """write 与 write-batch 的写-修轮次上限必须一致。

    曾出现 SKILL.md 正文写"最多 2 轮"、同文件表格写"3 轮"、
    AGENTS.md 又写 3 轮的三方矛盾。代码里没有计数器，唯一事实源是 prompt。
    """

    def _limits(self, path):
        return set(re.findall(r"最多\s*(\d+)\s*轮", path.read_text(encoding="utf-8")))

    def test_single_and_batch_agree(self):
        single = self._limits(OPENCODE / "skills" / "webnovel-write" / "SKILL.md")
        batch = self._limits(OPENCODE / "skills" / "webnovel-write-batch" / "SKILL.md")
        assert single and batch, f"轮次表述消失了: single={single} batch={batch}"
        assert single == batch, (
            f"单章写成 {single} 轮、批量写成 {batch} 轮——必须一致"
        )
        assert len(single) == 1, f"同一文件内轮次自相矛盾: {single}"

    def test_batch_table_has_no_contradicting_row(self):
        text = (OPENCODE / "skills" / "webnovel-write-batch" / "SKILL.md"
                ).read_text(encoding="utf-8")
        assert "blocking(3轮)" not in text, (
            "批量表格仍写 3 轮，与正文的最多 2 轮矛盾"
        )

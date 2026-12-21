"""write-guard 插件的跨代行为契约。

插件是 .js，pytest 跑不了；这里用 node 直接加载并断言 **两代 hook 形状下
行为完全一致**。这是最容易回归的地方：V1 与 V2 的入参形状不同
（`input.tool`/`output.args` vs `event.tool`/`event.input`），一旦某代忘了
接线或接错字段，守卫会**静默失效**——不报错，AI 就能改写 state.json。

同时钉住：V2 根本不会加载 V1 插件实现（官方 migrate 文档明说），
所以必须双入口；缺任一个都会在升级后无声失效。
"""
import json
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[4]
PLUGIN = REPO_ROOT / ".opencode" / "plugins" / "write-guard.js"

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None, reason="需要 node 才能加载 .js 插件"
)


def _load():
    """在 node 里 import 插件并把 guard 结果转成 JSON 返回。"""
    script = textwrap.dedent(f"""
    import {{ pathToFileURL }} from 'node:url'
    const mod = await import(pathToFileURL({json.dumps(str(PLUGIN))}).href)
    const out = {{}}
    out.hasId = typeof mod.default?.id === 'string' && mod.default.id.length > 0
    out.hasSetup = typeof mod.default?.setup === 'function'
    out.hasServer = typeof mod.default?.server === 'function'
    out.exportsGuard = typeof mod.guard === 'function'

    // 走 V2 形状
    const cases = {json.dumps([])}
    out.results = cases.map(([tool, args]) => {{
      try {{ mod.guard(tool, args); return 'allowed' }}
      catch (e) {{ return 'blocked' }}
    }})
    console.log(JSON.stringify(out))
    """)
    r = subprocess.run(["node", "--input-type=module", "-e", script],
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, f"node 执行失败: {r.stderr}"
    return json.loads(r.stdout.strip().splitlines()[-1])


@pytest.fixture(scope="module")
def plugin():
    return _load()


CASES = [
    # (tool, args, 期望)
    ("write", {"path": ".webnovel/state.json"}, "blocked"),
    ("edit", {"path": ".story-system/events/0001.event.json"}, "blocked"),
    ("write", {"path": "E:/book/.webnovel/index.db"}, "blocked"),
    ("write", {"file_path": ".story-system/master_setting.json"}, "blocked"),
    ("bash", {"command": "python webnovel.py status > .webnovel/state.json"}, "blocked"),
    ("bash", {"command": "rm -rf .story-system/events/"}, "blocked"),
    ("write", {"path": "正文/第001章.md"}, "allowed"),
    ("read", {"path": ".webnovel/state.json"}, "allowed"),
    ("bash", {"command": "python .opencode/scripts/webnovel.py ssot verify"}, "allowed"),
    # issue #31：只读的 python -c 仅因文本里出现受保护路径就被拦。判据是
    # 「含受保护路径 **且** 有写意图」，这里两者缺一（没有重定向、没有
    # open(...,'w')/write_text），必须放行。
    ("bash", {"command": (
        'python3 -c "\n'
        "import json,pathlib\n"
        "s=json.loads(pathlib.Path('.webnovel/state.json')"
        ".read_text(encoding='utf-8'))\n"
        "print(s.get('progress'))\n"
        '"'
    )}, "allowed"),
    # 反向：同样的路径 + 真写意图（重定向）仍要拦
    ("bash", {"command": (
        'python3 -c "print(1)" > .webnovel/state.json'
    )}, "blocked"),
]


class TestBothHostGenerationsWired:
    def test_v2_entrypoint_present(self, plugin):
        assert plugin["hasId"], "V2 要求默认导出带稳定 id"
        assert plugin["hasSetup"], "缺 setup()：升级到 OpenCode 2 后插件静默不加载"

    def test_v1_entrypoint_present(self, plugin):
        assert plugin["hasServer"], (
            "缺 server()：本机 OpenCode 1.18.34 会加载不了，守卫直接失效"
        )

    def test_guard_is_exported_for_testing(self, plugin):
        assert plugin["exportsGuard"]


def test_v1_and_v2_shapes_agree():
    """把同一批用例分别按 V1 / V2 形状喂进 hook，比对结果必须一致。"""
    script = textwrap.dedent(f"""
    import {{ pathToFileURL }} from 'node:url'
    const mod = await import(pathToFileURL({json.dumps(str(PLUGIN))}).href)

    const hooksV1 = await mod.default.server()
    let v2Event = null
    const fakeCtx = {{
      tool: {{ hook: async (_name, cb) => {{ v2Event = cb }} }},
    }}
    await mod.default.setup(fakeCtx)

    const cases = {json.dumps([[c[0], c[1], c[2]] for c in CASES])}

    const runV1 = async ([tool, args]) => {{
      try {{ await hooksV1['tool.execute.before']({{ tool }}, {{ args }}) ; return 'allowed' }}
      catch {{ return 'blocked' }}
    }}
    const runV2 = async ([tool, args]) => {{
      try {{ v2Event({{ tool, input: args }}); return 'allowed' }}
      catch {{ return 'blocked' }}
    }}

    const v1 = [], v2 = []
    for (const c of cases) {{ v1.push(await runV1(c)); v2.push(await runV2(c)) }}
    console.log(JSON.stringify({{
      v1, v2, expected: cases.map(c => c[2]), v2Hooked: typeof v2Event === 'function' }}))
    """)
    r = subprocess.run(["node", "--input-type=module", "-e", script],
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, f"node 执行失败: {r.stderr}"
    out = json.loads(r.stdout.strip().splitlines()[-1])

    assert out["v2Hooked"], "setup() 没有在 ctx.tool.hook 上注册 execute.before"
    assert out["v1"] == out["expected"], f"V1 形状判定不符: {out['v1']} vs {out['expected']}"
    assert out["v2"] == out["expected"], f"V2 形状判定不符: {out['v2']} vs {out['expected']}"
    assert out["v1"] == out["v2"], "两代入参形状给出了不同判定——某一代静默失效了"


class TestProtectedPathsStillProtected:
    """这些路径是 SSOT 的入口，漏一个就是静默数据损坏。"""

    @pytest.mark.parametrize("path", [
        ".webnovel/state.json",
        ".webnovel/index.db",
        ".webnovel/vectors.db",
        ".webnovel/memory_scratchpad.json",
        ".story-system/events/0001.event.json",
        ".story-system/master_setting.json",
        ".story-system/commits/1.json",
    ])
    def test_blocked(self, path):
        script = textwrap.dedent(f"""
        import {{ pathToFileURL }} from 'node:url'
        const mod = await import(pathToFileURL({json.dumps(str(PLUGIN))}).href)
        try {{ mod.guard('write', {{ path: {json.dumps(path)} }}); console.log('allowed') }}
        catch {{ console.log('blocked') }}
        """)
        r = subprocess.run(["node", "--input-type=module", "-e", script],
                           capture_output=True, text=True, encoding="utf-8", timeout=60)
        assert r.returncode == 0, r.stderr
        assert r.stdout.strip().endswith("blocked"), f"{path} 未被保护"


class TestArgKeyCoverage:
    """守卫必须认识**真实宿主**可能传的路径键名。

    回归背景（2026-10-18 深度审查，P0）：旧实现只读 `path`/`file_path`，
    而 OpenCode 官方 plugins 文档里 `.env` 保护示例用的是 `filePath`（大驼峰）。
    旧测试恰好只用 `path`/`file_path` 构造用例——即"用实现读的键去测实现"，
    循环自证，永远发现不了键名不匹配。这里显式钉住每种键名都必须拦得住。
    """

    @pytest.mark.parametrize("key", [
        "filePath", "file_path", "path", "filepath", "fileName", "filename",
    ])
    def test_every_path_key_is_guarded(self, key):
        script = textwrap.dedent(f"""
        import {{ pathToFileURL }} from 'node:url'
        const mod = await import(pathToFileURL({json.dumps(str(PLUGIN))}).href)
        try {{
          mod.guard('write', {{ {json.dumps(key)}: '/book/.webnovel/state.json' }});
          console.log('allowed')
        }} catch {{ console.log('blocked') }}
        """)
        r = subprocess.run(["node", "--input-type=module", "-e", script],
                           capture_output=True, text=True, encoding="utf-8", timeout=60)
        assert r.returncode == 0, r.stderr
        assert r.stdout.strip().endswith("blocked"), (
            f"键名 `{key}` 没有被识别——真实宿主若用它传路径，守卫完全失明")

    def test_nested_payload_is_guarded(self):
        """multiedit 之类把目标放在嵌套数组里。"""
        script = textwrap.dedent(f"""
        import {{ pathToFileURL }} from 'node:url'
        const mod = await import(pathToFileURL({json.dumps(str(PLUGIN))}).href)
        try {{
          mod.guard('multiedit', {{ edits: [{{ filePath: '.webnovel/state.json' }}] }});
          console.log('allowed')
        }} catch {{ console.log('blocked') }}
        """)
        r = subprocess.run(["node", "--input-type=module", "-e", script],
                           capture_output=True, text=True, encoding="utf-8", timeout=60)
        assert r.returncode == 0, r.stderr
        assert r.stdout.strip().endswith("blocked"), "嵌套载荷里的路径未被识别"


class TestPatchToolIsGuarded:
    """`patch` 是内置工具，必须与 write/edit 同等对待。

    官方工具列表：bash/edit/write/read/grep/glob/lsp/**patch**/skill/...
    文档明写「`patch` 工具由 `edit` 权限控制，该权限涵盖所有文件修改操作」。
    旧实现只匹配 write/edit，用 patch 改 state.json 不触发任何判定。
    """

    @pytest.mark.parametrize("tool", ["patch", "multiedit", "apply_patch"])
    def test_write_tools_are_guarded(self, tool):
        script = textwrap.dedent(f"""
        import {{ pathToFileURL }} from 'node:url'
        const mod = await import(pathToFileURL({json.dumps(str(PLUGIN))}).href)
        try {{
          mod.guard({json.dumps(tool)}, {{ filePath: '/book/.webnovel/state.json' }});
          console.log('allowed')
        }} catch {{ console.log('blocked') }}
        """)
        r = subprocess.run(["node", "--input-type=module", "-e", script],
                           capture_output=True, text=True, encoding="utf-8", timeout=60)
        assert r.returncode == 0, r.stderr
        assert r.stdout.strip().endswith("blocked"), f"工具 `{tool}` 未受守卫"

    def test_patch_body_target_is_guarded(self):
        """patch 的目标写在补丁头的 `*** Update File:` 行，而非 path 字段。"""
        patch_text = (
            "*** Begin Patch\n"
            "*** Update File: /book/.webnovel/state.json\n"
            "@@ -1,3 +1,3 @@\n"
            '-{"progress": {}}\n'
            '+{"progress": {"current_chapter": 99}}\n'
            "*** End Patch\n"
        )
        script = textwrap.dedent(f"""
        import {{ pathToFileURL }} from 'node:url'
        const mod = await import(pathToFileURL({json.dumps(str(PLUGIN))}).href)
        try {{
          mod.guard('patch', {{ patchText: {json.dumps(patch_text)} }});
          console.log('allowed')
        }} catch {{ console.log('blocked') }}
        """)
        r = subprocess.run(["node", "--input-type=module", "-e", script],
                           capture_output=True, text=True, encoding="utf-8", timeout=60)
        assert r.returncode == 0, r.stderr
        assert r.stdout.strip().endswith("blocked"), (
            "补丁头里的目标路径未被解析——patch 可绕过整个守卫")


class TestNoFalsePositivesOnContent:
    """正文里**提到**受保护路径不得被误拦。

    早先的实现把所有字符串参数都当路径候选，结果「写一个正文里提到
    `.webnovel/state.json` 的文档」会被拦下。这类误杀会让用户干脆设
    WEBNOVEL_DISABLE_WRITE_GUARD=1 把整层保护关掉——比漏拦更糟。
    """

    @pytest.mark.parametrize("tool,args", [
        ("write", {"filePath": "/book/正文/第1卷/第0001章.md",
                   "content": "他看向 .webnovel/state.json 这个文件。"}),
        ("edit", {"filePath": "/book/AGENTS.md",
                  "oldString": "写入 .webnovel/state.json 会被拦",
                  "newString": "写入 .webnovel/state.json 仍会被拦"}),
        ("write", {"filePath": "/book/tests/test_x.py",
                   "content": "assert p == '.webnovel/state.json'"}),
        ("write", {"path": "/book/.opencode/scripts/foo.py",
                   "content": "# 不要直接改 .story-system/events/ 里的文件"}),
    ])
    def test_content_mention_is_allowed(self, tool, args):
        script = textwrap.dedent(f"""
        import {{ pathToFileURL }} from 'node:url'
        const mod = await import(pathToFileURL({json.dumps(str(PLUGIN))}).href)
        try {{
          mod.guard({json.dumps(tool)}, {json.dumps(args)});
          console.log('allowed')
        }} catch {{
          console.log('blocked')
        }}
        """)
        r = subprocess.run(["node", "--input-type=module", "-e", script],
                           capture_output=True, text=True, encoding="utf-8", timeout=60)
        assert r.returncode == 0, r.stderr
        assert r.stdout.strip().endswith("allowed"), (
            f"正文提到受保护路径被误拦（tool={tool}）——"
            f"误杀会逼用户关掉整层保护")


class TestDebugSwitch:
    def test_debug_env_prints_arg_keys(self):
        """给真机取证用的开关：打印参数键名，便于确证宿主传的是哪个键。"""
        script = textwrap.dedent(f"""
        process.env.WEBNOVEL_WRITE_GUARD_DEBUG = '1'
        import {{ pathToFileURL }} from 'node:url'
        const mod = await import(pathToFileURL({json.dumps(str(PLUGIN))}).href)
        try {{ mod.guard('edit', {{ filePath: '/book/x.md' }}) }} catch {{}}
        """)
        r = subprocess.run(["node", "--input-type=module", "-e", script],
                           capture_output=True, text=True, encoding="utf-8", timeout=60)
        assert r.returncode == 0, r.stderr
        assert "argKeys" in r.stderr and "filePath" in r.stderr, (
            f"诊断开关没输出键名，真机取证时无法判断宿主传的是哪个键：{r.stderr}")


class TestBashWriteIntent:
    """Bash 分支的写入意图判定必须覆盖各平台的写盘手段。

    回归背景（2026-10-18 深度审查，P0）：旧判定只有
    `>` 与 `\b(write|tee|mv|cp|rm|del|erase|rename)\b`，实测以下命令
    **全部放行**，等于 bash 通道对受保护文件零防护：
      - PowerShell `Set-Content .webnovel/state.json x`
      - `node -e "require('fs').writeFileSync('.webnovel/state.json','x')"`
    """

    # (命令, 期望是否拦截)
    CASES = [
        # 重定向（旧已覆盖，防回归）
        ("python webnovel.py status > .webnovel/state.json", True),
        ("cat x >> .story-system/events/0001.event.json", True),
        # 旧已覆盖的写命令
        ("rm -rf .story-system/events/", True),
        ("mv /tmp/a.json .webnovel/state.json", True),
        ("cp /tmp/a.json .webnovel/state.json", True),
        ("tee .webnovel/state.json", True),
        # PowerShell cmdlet（旧实现全部漏过）
        ("Set-Content .webnovel/state.json x", True),
        ("Add-Content -Path .webnovel/state.json -Value x", True),
        ("Out-File -FilePath .webnovel/state.json", True),
        ("Clear-Content .webnovel/state.json", True),
        ("Remove-Item .webnovel/state.json", True),
        ("Copy-Item /tmp/a.json .webnovel/state.json", True),
        # 解释器内写盘（旧实现全部漏过）
        ("node -e \"require('fs').writeFileSync('.webnovel/state.json','x')\"", True),
        ("python -c \"open('.webnovel/state.json','w').write('{}')\"", True),
        ("node -e \"fs.createWriteStream('.webnovel/state.json')\"", True),
        # 就地编辑 / 截断 / dd（旧实现全部漏过）
        ("sed -i s/a/b/ .webnovel/state.json", True),
        ("perl -pi -e s/a/b/ .webnovel/state.json", True),
        ("truncate -s 0 .webnovel/state.json", True),
        ("dd if=/dev/zero of=.webnovel/state.json", True),
        # 只读命令必须放行（误杀会逼用户关掉整层保护）
        ("python webnovel.py status", False),
        ("python .opencode/scripts/webnovel.py ssot verify", False),
        ("python webnovel.py status | grep state", False),
        ("Get-Content .webnovel/state.json", False),
        ("cat .webnovel/state.json", False),
        ("grep state .webnovel/state.json", False),
        ("ls -l .webnovel/", False),
        # 提到受保护路径但目标是别处
        ("echo .webnovel/state.json", False),
    ]

    @pytest.mark.parametrize("command,should_block", CASES)
    def test_bash_write_intent(self, command, should_block):
        script = textwrap.dedent(f"""
        import {{ pathToFileURL }} from 'node:url'
        const mod = await import(pathToFileURL({json.dumps(str(PLUGIN))}).href)
        try {{
          mod.guard('bash', {{ command: {json.dumps(command)} }});
          console.log('allowed')
        }} catch {{ console.log('blocked') }}
        """)
        r = subprocess.run(["node", "--input-type=module", "-e", script],
                           capture_output=True, text=True, encoding="utf-8", timeout=60)
        assert r.returncode == 0, r.stderr
        got = "blocked" if r.stdout.strip().endswith("blocked") else "allowed"
        want = "blocked" if should_block else "allowed"
        assert got == want, (
            f"命令 `{command}` 判定为 {got}，应为 {want}——"
            f"{'受保护文件可被改写' if should_block else '只读命令被误杀，用户会关掉整层保护'}")


def _guard_bash(command):
    """返回 (allowed, error_message)。"""
    script = textwrap.dedent(f"""
    import {{ pathToFileURL }} from 'node:url'
    const mod = await import(pathToFileURL({json.dumps(str(PLUGIN))}).href)
    try {{
      mod.guard('bash', {{ command: {json.dumps(command)} }});
      console.log(JSON.stringify({{ allowed: true, message: '' }}))
    }} catch (e) {{
      console.log(JSON.stringify({{ allowed: false, message: String(e.message || e) }}))
    }}
    """)
    r = subprocess.run(["node", "--input-type=module", "-e", script],
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout.strip().splitlines()[-1])


def _guard_tool(tool, args):
    """直接调 guard(tool, args)，返回是否放行。"""
    script = textwrap.dedent(f"""
    import {{ pathToFileURL }} from 'node:url'
    const mod = await import(pathToFileURL({json.dumps(str(PLUGIN))}).href)
    try {{ mod.guard({json.dumps(tool)}, {json.dumps(args)}); console.log('allowed') }}
    catch {{ console.log('blocked') }}
    """)
    r = subprocess.run(["node", "--input-type=module", "-e", script],
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip().endswith("allowed")


class TestIssue31ActualWriteTargets:
    """#31 复测：受保护路径只作为 heredoc 文本出现、写 API 指向别处时必须放行。

    旧判定是整条命令文本共现：只要命令里同时出现 `.webnovel/state.json` 与
    `write_text` 就拦。真实只读脚本在 heredoc 里读 state.json、把统计写到
    `.tmp_issue8.json`，因此被误杀。
    """

    def test_heredoc_read_protected_write_tmp_is_allowed(self):
        command = (
            "python3 - <<'PY'\n"
            "import json\n"
            "from pathlib import Path\n"
            "state = json.loads(Path('.webnovel/state.json').read_text(encoding='utf-8'))\n"
            "Path('/vol1/1000/workspace/webnovel/.tmp_issue8.json').write_text(\n"
            "    json.dumps(state), encoding='utf-8')\n"
            "print(state.get('progress'))\n"
            "PY"
        )
        result = _guard_bash(command)
        assert result["allowed"], f"heredoc 只读命令被误拦: {result['message']}"

    def test_heredoc_writing_protected_is_blocked(self):
        command = (
            "python3 - <<'PY'\n"
            "from pathlib import Path\n"
            "Path('.webnovel/state.json').write_text('{}', encoding='utf-8')\n"
            "PY"
        )
        result = _guard_bash(command)
        assert not result["allowed"], "heredoc 内写受保护文件竟然放行"

    def test_cat_heredoc_data_mentioning_protected_is_allowed(self):
        command = (
            "cat > .tmp/report.txt <<'EOF'\n"
            ".webnovel/state.json write_text\n"
            "EOF"
        )
        assert _guard_bash(command)["allowed"], "heredoc 数据正文提到受保护路径被误当写入"

    def test_inline_python_read_protected_write_tmp_is_allowed(self):
        command = (
            'python3 -c "from pathlib import Path; '
            "Path('.tmp/x.json').write_text(Path('.webnovel/state.json').read_text())\""
        )
        assert _guard_bash(command)["allowed"], "python -c 实际写 .tmp 却被共现判定误杀"

    def test_inline_python_write_protected_is_blocked(self):
        command = (
            'python -c "from pathlib import Path; '
            "Path('.webnovel/state.json').write_text('{}')\""
        )
        assert not _guard_bash(command)["allowed"]

    def test_node_read_protected_write_tmp_is_allowed(self):
        command = (
            "node -e \"const fs=require('fs'); "
            "fs.writeFileSync('.tmp/x','hi'); "
            "console.log(fs.readFileSync('.webnovel/state.json'))\""
        )
        assert _guard_bash(command)["allowed"], "node 内写 .tmp、只读 state.json 被误杀"

    def test_node_write_protected_is_blocked(self):
        command = "node -e \"require('fs').writeFileSync('.webnovel/state.json','x')\""
        assert not _guard_bash(command)["allowed"]

    def test_cp_protected_source_to_tmp_is_allowed(self):
        """实际写入目标是 /tmp（源文件只读），不该按共现误拦。"""
        assert _guard_bash("cp .webnovel/state.json /tmp/backup.json")["allowed"]

    def test_cp_into_protected_directory_is_blocked(self):
        assert not _guard_bash("cp /tmp/state.json .webnovel/")["allowed"]

    def test_env_prefix_does_not_disable_guard_and_message_explains(self):
        result = _guard_bash(
            "WEBNOVEL_DISABLE_WRITE_GUARD=1 bash -c 'echo x > .webnovel/state.json'"
        )
        assert not result["allowed"], "命令内环境变量前缀不应关闭守卫"
        assert "进程" in result["message"] and "前缀" in result["message"], (
            f"错误提示未说明禁用开关必须在宿主进程级设置: {result['message']}"
        )


class TestProtectedPathSegments:
    """按路径段匹配，而不是子串。

    旧实现 `normalized.includes(suffix)` 会把备份和相似路径也拦下；误杀会让
    用户直接关掉整层守卫，比漏拦更糟。同时确认真正的 SSOT 路径仍被拦。
    """

    @pytest.mark.parametrize("path", [
        ".webnovel/state.json.bak",
        "notes/state.json.md",
        "my.webnovel/state.json.txt",
        "正文/第1章.md",
    ])
    def test_lookalike_paths_are_allowed(self, path):
        assert _guard_tool("write", {"path": path}), f"{path} 被误判为 SSOT 文件"

    @pytest.mark.parametrize("path", [
        ".webnovel/state.json",
        "E:/book/.webnovel/state.json",
        ".story-system/events/0001.event.json",
        ".story-system/commits/1.json",
        ".story-system/MASTER_SETTING.json",
    ])
    def test_real_ssot_paths_are_blocked(self, path):
        assert not _guard_tool("write", {"path": path}), f"{path} 未被保护"


class TestResidualBypasses:
    """2026-12-21 审查实测：以下命令曾被放行。

    根因是守卫按「写入目标字符串是否含受保护后缀」判定：
    `cd` 之后目标变成相对文件名；`find -delete` / `xargs` / `git apply` 的
    写入目标不在命令词里；解释器脚本文件的受保护路径只写在脚本内容里。
    """

    #: 修复前全部 ALLOWED
    BLOCKED = [
        "cd .webnovel && rm state.json",
        "cd .webnovel; Set-Content state.json x",
        'cd .story-system/events && echo "{}" > 0001.event.json',
        "find .webnovel -name state.json -delete",
        "xargs rm < .webnovel/list.txt",
        (
            "git apply <<EOF\n"
            "--- a/.webnovel/state.json\n"
            "+++ b/.webnovel/state.json\n"
            "@@ -1 +1 @@\n"
            "-x\n"
            "+y\n"
            "EOF"
        ),
    ]

    #: 同类命令里的正常只读用法，不得误杀
    ALLOWED = [
        "cd .webnovel && cat state.json",
        "find .webnovel -name state.json",
        "xargs echo < .webnovel/list.txt",
        "git status",
    ]

    @pytest.mark.parametrize("command", BLOCKED)
    def test_bypass_is_blocked(self, command):
        result = _guard_bash(command)
        assert not result["allowed"], f"绕过了守卫: {command}"

    @pytest.mark.parametrize("command", ALLOWED)
    def test_normal_command_is_allowed(self, command):
        result = _guard_bash(command)
        assert result["allowed"], f"正常命令被误杀: {command}（{result['message']}）"

    def test_script_file_writing_protected_is_blocked(self, tmp_path):
        script = tmp_path / "writer.py"
        script.write_text(
            "from pathlib import Path\n"
            "Path('.webnovel/state.json').write_text('{}')\n",
            encoding="utf-8",
        )
        assert not _guard_bash(f'python "{script}"')["allowed"]

    def test_readonly_script_file_is_allowed(self, tmp_path):
        script = tmp_path / "reader.py"
        script.write_text(
            "from pathlib import Path\n"
            "print(Path('.webnovel/state.json').read_text())\n",
            encoding="utf-8",
        )
        assert _guard_bash(f'python "{script}"')["allowed"]

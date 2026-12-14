#!/usr/bin/env node
/**
 * 验证离线包完整性
 * 用法: node scripts/verify-bundle.js
 */

import { mkdtempSync, existsSync, readdirSync, rmSync } from 'node:fs';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { extractTarGz } from '../src/core/extract.js';

const BUNDLE = join(import.meta.dirname, '..', 'offline', 'opencode-bundle.tar.gz');
const testDir = mkdtempSync(join(tmpdir(), 'ci-verify-'));

try {
  const count = await extractTarGz(BUNDLE, testDir);
  console.log(`提取: ${count} 文件`);

  const checks = [
    '.opencode/package.json',
    '.opencode/scripts/webnovel.py',
    '.opencode/scripts/requirements.txt',
    '.opencode/skills/webnovel-write/SKILL.md',
    '.opencode/agents/context-agent.md',
    // dashboard 前端产物：`webnovel-dashboard` skill 以它为硬门禁，缺失时
    // 安装后 skill 第一步就 exit 1。verify 必须与 build 的断言对齐——
    // 早先两边都没有这条，于是"没有前端的包"一路绿灯发布了出去。
    '.opencode/dashboard/frontend/dist/index.html',
    // ── 一致性 / 审计链的关键模块 ──────────────────────────────
    // 这些是"能力存在但进不了包"的高危项：模块本身没有运行时依赖清单撑着，
    // 少一个文件，安装后的 canon/audit/重跑全部失效，而构建仍然成功。
    '.opencode/scripts/data_modules/canon_locks.py',
    '.opencode/scripts/data_modules/state_change_log.py',
    '.opencode/scripts/data_modules/projection_log.py',
    // 变更审计页是动态 import 的 chunk（文件名带 hash），单独做 glob 检查
  ];

  let failed = 0;
  for (const f of checks) {
    const ok = existsSync(join(testDir, f));
    console.log(ok ? `  ✓ ${f}` : `  ✗ ${f}`);
    if (!ok) failed++;
  }

  // 懒加载页面是 content-hash 命名的 chunk（`ChangesPage-<hash>.js`），
  // 路径无法硬编码——只能按前缀 glob。缺了它，路由 `/changes` 会 404，
  // 而 index.html 仍在，前面那些逐路径检查一条都不会响。
  let changesChunk = false;
  try {
    const assets = join(testDir, '.opencode/dashboard/frontend/dist/assets');
    changesChunk = readdirSync(assets).some(
      name => name.startsWith('ChangesPage-') && name.endsWith('.js')
    );
  } catch {
    changesChunk = false;
  }
  console.log(changesChunk
    ? '  ✓ dist/assets/ChangesPage-*.js（懒加载 chunk）'
    : '  ✗ dist/assets/ChangesPage-*.js（懒加载 chunk）');
  if (!changesChunk) failed++;

  // 反向断言：开发 / CI 资产不得随包分发（与 build-bundle 的 DEV_ONLY_* 对齐）。
  // 它们是 git 跟踪的工程资产，但装到用户 .opencode/ 后没有调用方：
  // 测试套件、基准、evals、面板源码、开发脚本、别家工具的残留。
  const bannedDevAssets = [
    '.opencode/scripts/data_modules/tests',
    '.opencode/scripts/tests',
    '.opencode/scripts/benchmarks',
    '.opencode/evals',
    '.opencode/skills/webnovel-review/evals',
    '.opencode/skills/webnovel-write/evals',
    '.opencode/dashboard/frontend/src',
    '.opencode/dashboard/frontend/vitest.config.js',
    '.opencode/dashboard/frontend/vite.config.js',
    '.opencode/dashboard/frontend/eslint.config.js',
    '.opencode/dashboard/frontend/design.md',
    '.opencode/scripts/check_py311_compat.py',
    '.opencode/scripts/gen_manifest.py',
    '.opencode/scripts/gen_architecture_svg.py',
    '.opencode/scripts/idempotency_probe.py',
    '.opencode/scripts/conftest.py',
    '.opencode/scripts/requirements-dev.txt',
    '.opencode/scripts/run_tests.ps1',
    '.opencode/scripts/skills-lock.json',
  ];
  for (const banned of bannedDevAssets) {
    const present = existsSync(join(testDir, banned));
    console.log(present ? `  ✗ ${banned} 不应出现在离线包中` : `  ✓ 不含 ${banned}`);
    if (present) failed++;
  }

  // 反向断言：仓库根的工程规范 AGENTS.md / CLAUDE.md **不得**随包分发。
  // 它们写的是「怎么开发这个工具」；装进写作项目后会被 OpenCode 当项目规则
  // 加载，既占上下文又误导。缺了它们不是问题，出现了才是。
  for (const banned of ['AGENTS.md', 'CLAUDE.md']) {
    const present = existsSync(join(testDir, banned));
    console.log(present ? `  ✗ ${banned} 不应出现在离线包中` : `  ✓ 不含 ${banned}`);
    if (present) failed++;
  }

  if (failed > 0) {
    console.error(`\n${failed} 个文件缺失`);
    process.exit(1);
  }

  console.log('\n✓ 离线包验证通过');
} catch (e) {
  console.error('验证失败:', e.message);
  process.exit(1);
} finally {
  rmSync(testDir, { recursive: true, force: true });
}

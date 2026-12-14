#!/usr/bin/env node

/**
 * 离线包构建脚本 — 纯 Node.js，零系统依赖
 *
 * 从本地 .opencode/ 目录打包为 offline/opencode-bundle.tar.gz
 * 排除 __pycache__、*.pyc、node_modules
 *
 * 用法: node scripts/build-bundle.js
 */

import { readFileSync, statSync, readdirSync, createWriteStream } from 'node:fs';
import { join, dirname, relative } from 'node:path';
import { fileURLToPath } from 'node:url';
import { execFileSync } from 'node:child_process';
import { createGzip } from 'node:zlib';
import { writeSha256Sidecar } from '../src/core/integrity.js';
import { pipeline } from 'node:stream/promises';
import { Readable } from 'node:stream';

const __filename = fileURLToPath(import.meta.url);
const __pkgRoot = dirname(dirname(__filename));            // .npm-package/
const OPC_DIR = join(__pkgRoot, '..', '.opencode');        // 仓库根 .opencode/
const OUT_DIR = join(__pkgRoot, 'offline');
const OUT_PATH = join(OUT_DIR, 'opencode-bundle.tar.gz');

const BLOCK_SIZE = 512;

const SKIP_DIRS = new Set(['__pycache__', 'node_modules', '.git']);
const SKIP_EXTS = new Set(['.pyc', '.pyo']);
const SKIP_FILES = new Set(['.DS_Store']);

// 本地私有产物：装了 git 时由索引过滤，这层是没装 git 时的兜底。
// 单独列出来而不是信任 SKIP_DIRS，因为它们的危害不是"多占几 KB"——
// `.webnovel-current-project` 会泄露构建机的绝对路径，
// `.coverage` 是二进制、会让包内容随谁跑的测试而变，
// `scripts/.agents/` 是开发者本机装的、与本项目无关的 skill 包。
// 注意：只能列**完全没有被跟踪文件**的目录。`evals/` 看着像本地产物，
// 但 `.opencode/evals/evals.json` 和 `.opencode/skills/*/evals/evals.json`
// 都是跟踪的，按目录名跳过会把真内容一起丢掉。
const LOCAL_ONLY_DIRS = new Set(['.agents', '.webnovel']);
const LOCAL_ONLY_FILES = new Set(['.coverage', '.webnovel-current-project']);

// 开发 / CI 资产：**跟踪在 git 里**，但随 npm 安装到用户 .opencode/ 后没有任何
// 调用方（webnovel.py 各子命令 / dashboard / skills 都不 import 或读取它们）。
// 与 LOCAL_ONLY_* 不同——那些是本地产物，这些是有意提交的工程资产，只是
// **不属于分发给用户的内容**。
//
// 实测（排除前）：635 文件 / 7.5 MB 里，tests 占 200 文件 ~1.6 MB、面板源码
// 45 文件 ~537 KB、evals 8 文件、开发脚本若干。
const DEV_ONLY_PREFIXES = [
  '.opencode/scripts/data_modules/tests/',   // 测试套件（200 文件）
  '.opencode/scripts/tests/',                // 另一处测试目录（3 文件：test_reference_search / test_validate_csv）
  '.opencode/scripts/benchmarks/',           // 开发基准
  '.opencode/evals/',                        // OpenCode skill evals + test-project 样例
  '.opencode/skills/webnovel-review/evals/',
  '.opencode/skills/webnovel-write/evals/',
  '.opencode/dashboard/frontend/src/',       // 面板源码（dist 已是构建产物，运行时只用 dist）
];
const DEV_ONLY_FILES = new Set([
  // 前端开发配置 / 文档（dist 之外都不需要）
  '.opencode/dashboard/frontend/design.md',
  '.opencode/dashboard/frontend/eslint.config.js',
  '.opencode/dashboard/frontend/index.html',
  '.opencode/dashboard/frontend/package.json',
  '.opencode/dashboard/frontend/package-lock.json',
  '.opencode/dashboard/frontend/vite.config.js',
  '.opencode/dashboard/frontend/vitest.config.js',
  // 工具仓库的开发脚本 / 测试配置
  '.opencode/scripts/check_py311_compat.py',
  '.opencode/scripts/gen_manifest.py',
  '.opencode/scripts/gen_architecture_svg.py',
  '.opencode/scripts/idempotency_probe.py',
  '.opencode/scripts/conftest.py',
  '.opencode/scripts/.coveragerc',
  '.opencode/scripts/requirements-dev.txt',
  '.opencode/scripts/run_tests.ps1',
  '.opencode/scripts/data_modules/projection_snapshot.py',  // 只被 tests / 幂等探针共用
  // 别家工具的残留：内容是 jackwener/opencli 的 skill 锁（opencli-browser 等），与本项目无关
  '.opencode/scripts/skills-lock.json',
]);

function isDevOnly(rel) {
  if (DEV_ONLY_FILES.has(rel)) return true;
  const withSlash = rel + '/';
  return DEV_ONLY_PREFIXES.some(p => withSlash.startsWith(p));
}

// ── UStar header ──────────────────────────────────────────

function padOctal(n, len) {
  const s = n.toString(8);
  if (s.length >= len) return s.slice(0, len);
  return s.padStart(len - 1, '0') + ' ';
}

function makeHeader(name, size, type = '0', mtime = 0) {
  const h = Buffer.alloc(BLOCK_SIZE);

  // name (100) + prefix (155)
  const nameBytes = Buffer.from(name, 'utf-8');
  if (nameBytes.length <= 100) {
    nameBytes.copy(h, 0);
  } else {
    // 寻找最长的 '/' 分割点使 name ≤ 100 且 prefix ≤ 155
    const parts = name.split('/');
    let best = 0;
    for (let i = parts.length - 1; i >= 0; i--) {
      const pre = parts.slice(0, i).join('/');
      const suf = parts.slice(i).join('/');
      if (Buffer.byteLength(pre, 'utf-8') <= 155 && Buffer.byteLength(suf, 'utf-8') <= 100) {
        Buffer.from(suf, 'utf-8').copy(h, 0);
        Buffer.from(pre, 'utf-8').copy(h, 345);
        best = 1;
        break;
      }
    }
    if (!best) {
      // 无法拆分，截断 name
      nameBytes.copy(h, 0, 0, Math.min(nameBytes.length, 100));
    }
  }

  h.write(padOctal(0o644, 8), 100, 'ascii');   // mode
  h.write(padOctal(0, 8), 108, 'ascii');        // uid
  h.write(padOctal(0, 8), 116, 'ascii');        // gid
  h.write(padOctal(size, 12), 124, 'ascii');    // size
  h.write(padOctal(mtime, 12), 136, 'ascii');   // mtime
  h.write('        ', 148, 'ascii');            // chksum placeholder
  h[156] = type.charCodeAt(0);                  // type flag
  h.write('ustar\x0000', 257, 'ascii');          // magic
  h.write('00', 263, 'ascii');                   // version

  // checksum
  let sum = 0;
  for (let i = 0; i < BLOCK_SIZE; i++) sum += h[i];
  h.write(padOctal(sum, 7).slice(0, 7), 148, 'ascii');

  return h;
}

function padBlock(buf) {
  const rem = buf.length % BLOCK_SIZE;
  if (rem === 0) return buf;
  const pad = Buffer.alloc(BLOCK_SIZE - rem);
  return Buffer.concat([buf, pad]);
}

// ── 遍历 ──────────────────────────────────────────────────

/**
 * 返回 .opencode/ 下被 git 跟踪的文件名集合（相对 OPC_DIR 的父目录，
 * 即 `.opencode/xxx`）。不在 git 仓库里时返回 null，调用方回退到纯遍历。
 *
 * 为什么要按 git 索引过滤：这个脚本遍历的是**工作树文件系统**，
 * 而发布包的内容必须等于"仓库里有的东西"。不加这层过滤，
 * 开发者本机任何被 gitignore 的产物都会静默进包——实测曾混进
 * `.coverage`（二进制）、`.webnovel-current-project`（泄露绝对路径）、
 * 27 个与本项目无关的本地 skill，共 33 个不该发布的文件。
 */
function gitTrackedFiles(dir) {
  try {
    const out = execFileSync('git', ['-C', dir, 'ls-files', '-z', '--', '.'], {
      encoding: 'utf-8',
      maxBuffer: 64 * 1024 * 1024,
      stdio: ['ignore', 'pipe', 'ignore'],
    });
    const base = dirname(dir);
    const rels = new Set();
    for (const rel of out.split('\0')) {
      if (rel) rels.add(relative(base, join(dir, rel)).replace(/\\/g, '/'));
    }
    return rels;
  } catch {
    return null;   // 没装 git / 不是仓库：退回遍历，不阻断构建
  }
}

function collectFiles(dir, base, tracked = null) {
  const results = [];
  const entries = readdirSync(dir, { withFileTypes: true });

  for (const e of entries) {
    if (SKIP_DIRS.has(e.name)) continue;
    if (LOCAL_ONLY_DIRS.has(e.name)) continue;
    if (LOCAL_ONLY_FILES.has(e.name)) continue;
    if ([...SKIP_EXTS].some(ext => e.name.endsWith(ext))) continue;
    if (SKIP_FILES.has(e.name)) continue;

    const full = join(dir, e.name);
    const rel = relative(base, full).replace(/\\/g, '/');
    if (isDevOnly(rel)) continue;   // 开发/CI 资产不进发布包（见 DEV_ONLY_*）

    if (e.isDirectory()) {
      // 目录条目只在真的有内容入包时才保留，避免空目录噪声
      const children = collectFiles(full, base, tracked);
      if (children.length > 0) {
        results.push({ name: rel + '/', size: 0, type: '5', mtime: 0 });
        results.push(...children);
      }
    } else if (e.isFile()) {
      if (tracked && !tracked.has(rel)) continue;   // 未跟踪 = 本地产物，不进发布包
      const st = statSync(full);
      results.push({ name: rel, size: st.size, type: '0', mtime: Math.floor(st.mtimeMs / 1000), path: full });
    }
  }

  return results;
}

// ── 构建 tar.gz 流 ──────────────────────────────────────

async function buildBundle() {
  const { mkdirSync, copyFileSync } = await import('node:fs');
  mkdirSync(OUT_DIR, { recursive: true });

  if (!statSync(OPC_DIR).isDirectory()) {
    throw new Error(`.opencode/ 不存在: ${OPC_DIR}`);
  }

  // GPL §4(a)：分发时必须附上许可证副本。package.json 的 "files" 以
  // .npm-package/ 为基准，而正本 LICENSE 在仓库根，故构建时复制一份过去。
  // 在这里复制而不是把两份文件都提交进 git——后者必然漂移。
  const REPO_LICENSE = join(__pkgRoot, '..', 'LICENSE');
  const PKG_LICENSE = join(__pkgRoot, 'LICENSE');
  if (statSync(REPO_LICENSE).isFile()) {
    copyFileSync(REPO_LICENSE, PKG_LICENSE);
    process.stdout.write(`  ✅ 许可证已附: ${PKG_LICENSE}\n`);
  } else {
    throw new Error(`LICENSE 不存在: ${REPO_LICENSE}（GPL 分发必须附许可证）`);
  }

  process.stdout.write('\n=== 构建离线包 ===\n');
  process.stdout.write(`  源: ${OPC_DIR}\n`);
  process.stdout.write(`  输出: ${OUT_PATH}\n\n`);

  // 仓库根的 AGENTS.md / CLAUDE.md **不随包分发**。
  //
  // 这两份是「开发 webnovel-writer 这个工具」的工程规范（pytest 命令、commit
  // 规范、架构说明）。此前曾被追加为 tar 根条目发到工作区根，安装后会被
  // OpenCode 当成项目规则加载——写一章的上下文里塞进 50 KB 的开发者指令，
  // 属于误导。写书项目的项目说明应由作者自己写，工具不替他决定。
  //
  // （旧门禁「缺 AGENTS.md 就拒绝出包」随之移除：包内不再需要它们。）

  // dashboard 前端构建产物：`webnovel-dashboard` skill 的**硬门禁**是
  //   test -f frontend/dist/index.html || exit 1
  // 所以 dist 缺失时打出的包，安装后那个 skill 第一步就退出——而且全程静默：
  // 构建成功、verify 通过、npm 发布成功，用户直到打开面板才发现。
  // 与 AGENTS.md 同样处理：缺失即拒绝出包，绝不允许产出功能残缺的包。
  const FRONTEND_DIST = join(OPC_DIR, 'dashboard', 'frontend', 'dist');
  const FRONTEND_INDEX = join(FRONTEND_DIST, 'index.html');
  let distStat;
  try {
    distStat = statSync(FRONTEND_INDEX);
  } catch {
    throw new Error(
      `前端构建产物不存在: ${FRONTEND_INDEX}\n` +
        `  该文件是 webnovel-dashboard skill 的硬性前提，缺失时包不可用。\n` +
        `  请先构建：cd .opencode/dashboard/frontend && npm install && npm run build\n` +
        `  并确认它已提交进 git（见 .gitignore 里 !.opencode/dashboard/frontend/dist/ 的说明）。`
    );
  }
  if (!distStat.isFile()) throw new Error(`前端产物不是普通文件: ${FRONTEND_INDEX}`);

  // 陈旧检测：源码比产物新 = 改了前端忘了重建。这里**只警告不阻断**——
  // dist 是否真的陈旧无法从时间戳严格判定（git checkout 会把两者都刷成
  // 检出时间），阻断会造成大量误判。但至少要让人在发布日志里看见。
  try {
    const FRONTEND_SRC = join(OPC_DIR, 'dashboard', 'frontend', 'src');
    const newest = (dir) => {
      let max = 0;
      for (const entry of readdirSync(dir, { withFileTypes: true })) {
        const full = join(dir, entry.name);
        if (entry.isDirectory()) max = Math.max(max, newest(full));
        else max = Math.max(max, statSync(full).mtimeMs);
      }
      return max;
    };
    const srcMtime = newest(FRONTEND_SRC);
    if (srcMtime > distStat.mtimeMs) {
      const hours = ((srcMtime - distStat.mtimeMs) / 3600000).toFixed(1);
      process.stdout.write(
        `  ⚠️  dist/ 可能已过期：src/ 最新改动比产物新 ${hours} 小时。` +
          `\n     若刚改过前端，请重新构建：cd .opencode/dashboard/frontend && npm run build\n`
      );
    }
  } catch (e) {
    // 时间戳探测失败不该影响出包
    process.stdout.write(`  (dist 陈旧检测跳过: ${e.message})\n`);
  }

  process.stdout.write('收集文件... ');
  // 优先只收 git 索引里的文件：发布包内容必须等于"仓库里有的东西"。
  // git 不可用时 tracked=null，退回纯遍历（并靠 LOCAL_ONLY_* 兜底）。
  const tracked = gitTrackedFiles(OPC_DIR);
  if (tracked) process.stdout.write(`(git 索引 ${tracked.size} 个) `);
  else process.stdout.write('(git 不可用，退回遍历) ');
  const entries = collectFiles(OPC_DIR, dirname(OPC_DIR), tracked);
  process.stdout.write(`${entries.length} 个条目\n`);

  // 未跟踪产物泄漏的哨兵：这些名字一旦出现在包内容里，说明过滤链断了。
  // 按 basename 精确匹配——用 substring 会让必需的 `.coveragerc` 误报。
  const LEAK_FILES = new Set(['.coverage', '.webnovel-current-project']);
  const LEAK_DIRS = ['/.agents/'];
  const leaked = entries.filter(e => {
    const base = e.name.split('/').pop();
    return LEAK_FILES.has(base) || LEAK_DIRS.some(d => e.name.includes(d));
  });
  if (leaked.length > 0) {
    throw new Error(
      `发布包里混进了本地产物（${leaked.length} 个）:\n` +
        leaked.slice(0, 10).map(e => `  - ${e.name}`).join('\n') +
        `\n  这些文件不该发布：.coverage 是二进制、.webnovel-current-project 泄露构建机绝对路径、` +
        `.agents/ 是开发者本机的 skill 包。检查 LOCAL_ONLY_DIRS/LOCAL_ONLY_FILES 与 git 过滤。`
    );
  }

  // 兜底：即使 index.html 在，也要确认 dist 整体真的被收进了 entries。
  // collectFiles 会跳过 SKIP_DIRS，未来若有人把 dist 加进跳过表，这条会响。
  const distEntries = entries.filter(e => e.name.includes('dashboard/frontend/dist/'));
  if (distEntries.length === 0) {
    throw new Error(
      `dist/index.html 存在，但没有任何 dist 文件被收进打包列表——` +
        `检查 SKIP_DIRS/SKIP_FILES 是否误排除了它。`
    );
  }
  process.stdout.write(`  ✅ 前端产物已入包: ${distEntries.length} 个文件\n`);

  // 未跟踪文件的哨兵：`collectFiles` 按 git 索引过滤，**未 `git add` 的新文件
  // 会静默不进包**——构建成功、verify 也查不出来（它只查固定的几个路径）。
  // 实测代价：新写的模块/测试/前端页面可能"本地全绿"却完全没进发布包。
  // 这里只警告不阻断：有人的工作流是先构建后提交，硬拦会打断它。
  if (tracked) {
    const onDisk = collectFiles(OPC_DIR, dirname(OPC_DIR), null);
    const skipped = onDisk.filter(e => e.type === '0' && !tracked.has(e.name));
    if (skipped.length > 0) {
      process.stdout.write(
        `  ⚠️  ${skipped.length} 个文件未被 git 跟踪，**不会进包**（先 \`git add\` 再构建）：\n` +
          skipped.slice(0, 10).map(e => `        - ${e.name}`).join('\n') + '\n'
      );
    }
  }

  // 构建 tar buffer
  process.stdout.write('打包 tar... ');
  const chunks = [];
  for (const e of entries) {
    chunks.push(makeHeader(e.name, e.size, e.type, e.mtime));
    if (e.size > 0 && e.path) {
      const data = readFileSync(e.path);
      chunks.push(padBlock(data));
    }
  }
  // tar 结束标记（两个全零块）
  chunks.push(Buffer.alloc(BLOCK_SIZE));
  chunks.push(Buffer.alloc(BLOCK_SIZE));

  const tarBuf = Buffer.concat(chunks);
  process.stdout.write(`${(tarBuf.length / 1024 / 1024).toFixed(1)} MB\n`);

  // gzip + 写入
  process.stdout.write('gzip 压缩... ');
  const gzip = createGzip({ level: 9 });
  const out = createWriteStream(OUT_PATH);

  await pipeline(Readable.from(tarBuf), gzip, out);

  const finalSize = (statSync(OUT_PATH).size / 1024 / 1024).toFixed(1);
  process.stdout.write(`${finalSize} MB\n`);

  // 写 sha256 sidecar：安装器解压离线包前会强制比对它。
  // 缺 sidecar 时安装器降级为"警告继续"（兼容旧版本包），
  // 所以这里一旦能写就必须写——否则新包反而享受不到强制校验。
  process.stdout.write('生成 sha256 sidecar... ');
  const hex = await writeSha256Sidecar(OUT_PATH);
  process.stdout.write(`${hex.slice(0, 16)}…\n`);

  process.stdout.write(`\n  ✅ 离线包已构建: ${OUT_PATH} (${finalSize} MB)\n`);
  process.stdout.write(`  🔐 sha256: ${hex}\n`);
  process.stdout.write(`  校验文件: ${OUT_PATH}.sha256\n\n`);
}

buildBundle().catch((e) => {
  process.stderr.write(`\n构建失败: ${e.message}\n`);
  if (process.env.DEBUG) console.error(e);
  process.exit(1);
});

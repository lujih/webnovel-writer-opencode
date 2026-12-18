/**
 * update 命令 — 更新 .opencode/ 到最新版本
 *
 * 安全模型:
 * 1. 主路径使用 npm 内置离线包 (npm registry 已校验完整性)
 * 2. 网络回退仅连可信域名白名单，重定向上限 5 次
 * 3. requirements.txt 提取后校验格式再执行 pip
 * 4. tar 解压含路径穿越防护 (extract.js)
 * 5. 原子更新：先解压到同目录临时目录并校验，成功后替换旧 .opencode/；
 *    任何失败都不会删除现有安装（issue #36）。旧目录先 rename 成备份，
 *    只有新目录就位后才清理备份。
 */

import { existsSync, unlinkSync, createWriteStream, mkdirSync, readFileSync, writeFileSync, rmSync, mkdtempSync, renameSync } from 'node:fs';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import { get as httpsGet } from 'node:https';
import { get as httpGet } from 'node:http';
import { spawn } from 'node:child_process';

import { step, stepOk, info, warn, error, createSpinner, confirm, success } from '../core/ui.js';
import { extractTarGz } from '../core/extract.js';
import { detectPython } from '../core/python.js';
import {
  verifyFileSha256,
  readSha256Sidecar,
  sha256File,
  looksLikeSha256,
} from '../core/integrity.js';

const __pkgRoot = dirname(dirname(dirname(fileURLToPath(import.meta.url))));

function getInstallerVersion() {
  try {
    const mf = join(__pkgRoot, 'package.json');
    if (existsSync(mf)) {
      const { version } = JSON.parse(readFileSync(mf, 'utf-8'));
      if (version) return version;
    }
  } catch {}
  return '0.0.0';
}

const REPO = 'lujih/webnovel-writer-opencode';
const BRANCH = 'master';
const GITHUB_TARBALL = `https://github.com/${REPO}/archive/refs/heads/${BRANCH}.tar.gz`;
const MIRRORS = ['https://ghproxy.com/', 'https://mirror.ghproxy.com/'];
const REPO_BASE = `${REPO.split('/')[1]}-${BRANCH}`;
const PREFIX = `${REPO_BASE}/.opencode`;

// 可信域名白名单
const TRUSTED_HOSTS = [
  'github.com', 'objects.githubusercontent.com', 'codeload.github.com',
  'ghproxy.com', 'mirror.ghproxy.com',
];

function isTrustedHost(url) {
  try {
    const host = new URL(url).hostname;
    return TRUSTED_HOSTS.some(h => host === h || host.endsWith('.' + h));
  } catch { return false; }
}

async function downloadFile(url, destPath, redirectCount = 0) {
  if (redirectCount > 5) throw new Error('重定向次数过多');
  if (!isTrustedHost(url)) throw new Error(`不受信任的下载地址: ${new URL(url).hostname}`);
  mkdirSync(dirname(destPath), { recursive: true });

  return new Promise((resolve, reject) => {
    const file = createWriteStream(destPath);
    file.on('error', (err) => { file.close(); try { unlinkSync(destPath); } catch {} reject(err); });

    const getFn = url.startsWith('https') ? httpsGet : httpGet;
    getFn(url, (response) => {
      if (response.statusCode >= 300 && response.statusCode < 400 && response.headers.location) {
        file.close();
        try { unlinkSync(destPath); } catch {}
        return downloadFile(response.headers.location, destPath, redirectCount + 1).then(resolve).catch(reject);
      }
      if (response.statusCode !== 200) {
        file.close();
        try { unlinkSync(destPath); } catch {}
        return reject(new Error(`HTTP ${response.statusCode}`));
      }
      const totalSize = parseInt(response.headers['content-length'], 10) || 0;
      let downloaded = 0;
      response.on('data', (chunk) => { downloaded += chunk.length; file.write(chunk); });
      response.on('end', () => {
        file.end();
        if (totalSize > 0 && downloaded < totalSize) {
          try { unlinkSync(destPath); } catch {}
          reject(new Error(`下载不完整 (${downloaded}/${totalSize})，请重试或使用 init 离线安装`));
        } else {
          resolve();
        }
      });
      response.on('error', (err) => { file.close(); reject(err); });
    }).on('error', reject);
  });
}

async function downloadWithFallback(urls, destPath) {
  for (const url of urls) {
    try { await downloadFile(url, destPath); return true; } catch {}
  }
  return false;
}

async function installPythonDeps(cwd) {
  const reqFile = join(cwd, '.opencode', 'scripts', 'requirements.txt');
  if (!existsSync(reqFile)) return 'skipped';

  // 验证 requirements.txt 内容安全
  try {
    const content = readFileSync(reqFile, 'utf-8');
    const lines = content.split('\n').filter(l => l.trim() && !l.trim().startsWith('#'));
    // 禁止 pip 选项行（-i, --index-url, --extra-index-url 等）
    const hasOptions = lines.some(l => /^\s*-/.test(l.trim()));
    if (hasOptions) { warn('依赖文件含 pip 选项，为安全跳过安装'); return 'skipped'; }
    // 每行必须是 package==version 格式
    const valid = lines.every(l => /^[a-zA-Z0-9._-]+[><=!~]+\S+/.test(l.trim()));
    if (!valid || lines.length === 0) {
      warn('依赖文件格式异常，跳过 pip 安装');
      return 'skipped';
    }
  } catch { return 'skipped'; }

  const python = await detectPython();
  if (!python) { info('未检测到 Python，跳过依赖更新'); return 'skipped'; }

  const s = createSpinner('更新 Python 依赖');
  s.start();
  return new Promise((resolve) => {
    const child = spawn(python, ['-m', 'pip', 'install', '-r', reqFile, '--upgrade'], { stdio: 'pipe' });
    child.on('close', (code) => {
      if (code === 0) { s.stop('Python 依赖已更新'); resolve('updated'); }
      else { s.fail('pip 更新失败'); resolve('failed'); }
    });
    child.on('error', () => { s.fail('pip 启动失败'); resolve('failed'); });
  });
}

// ── 原子替换 ─────────────────────────────────────────────
/**
 * 在工作区同目录建一个临时 staging 目录（同一文件系统，rename 才是原子的）。
 */
function createStagingDir(cwd) {
  return mkdtempSync(join(cwd, '.opencode-update-'));
}

/**
 * 校验 staging 里解出来的是一棵可用的 .opencode 树。
 */
function validateStaged(staging, count) {
  if (!count) throw new Error('压缩包为空');
  if (!existsSync(join(staging, 'scripts', 'webnovel.py'))) {
    throw new Error('解压结果缺少 scripts/webnovel.py');
  }
  if (!existsSync(join(staging, 'version.json')) && !existsSync(join(staging, 'opencode.json'))) {
    throw new Error('解压结果缺少 opencode.json');
  }
}

/**
 * 把版本信息写进 staging（替换前写好，替换后立即是完整安装）。
 */
function writeStagedVersion(staging, source) {
  const meta = {
    installer: getInstallerVersion(),
    source,
    timestamp: new Date().toISOString(),
  };
  writeFileSync(join(staging, 'version.json'), JSON.stringify(meta, null, 2), 'utf-8');
}

/**
 * 用 staging 替换 .opencode/：
 *   1. 旧 .opencode/ rename 成备份（不删除）
 *   2. staging rename 成 .opencode/
 *   3. 只有第 2 步成功才删除备份；第 2 步失败则把备份 rename 回来
 *
 * 任一步失败都保留（或恢复）旧安装。相比此前先删除旧目录再解压，
 * 中途崩溃不会留下空的 .opencode/（issue #36）。
 */
function replaceOpencodeAtomically(cwd, staging) {
  const dest = join(cwd, '.opencode');
  const backup = `${dest}.old-${process.pid}-${Date.now()}`;
  let movedOld = false;
  try {
    if (existsSync(dest)) {
      renameSync(dest, backup);
      movedOld = true;
    }
    renameSync(staging, dest);
  } catch (err) {
    if (movedOld && !existsSync(dest) && existsSync(backup)) {
      try { renameSync(backup, dest); } catch {}
    }
    throw err;
  }
  if (movedOld) {
    try { rmSync(backup, { recursive: true, force: true }); } catch {}
  }
}

export async function update(options = {}) {
  const cwd = process.cwd();
  const dest = join(cwd, '.opencode');

  if (!existsSync(dest)) {
    process.stderr.write('未找到 .opencode/，请先运行 init 安装。\n');
    process.exit(1);
  }

  try {
    const doit = await confirm('将更新 .opencode/（先解压到临时目录，校验成功后替换旧文件），继续？', true);
    if (!doit) { info('已取消'); return; }

    const offline = join(__pkgRoot, 'offline', 'opencode-bundle.tar.gz');
    if (existsSync(offline)) {
      step(1, 2, '从内置离线包更新');
      // 与 init 同一策略：离线包内容固定，是唯一能强制校验的载荷；
      // 校验必须发生在解压之前（解压即替换用户文件，无回滚）。
      const expected = readSha256Sidecar(`${offline}.sha256`);
      if (expected) {
        const { ok, actual } = await verifyFileSha256(offline, expected);
        if (!ok) {
          error(
            `离线包完整性校验失败，已拒绝更新。\n` +
            `  期望 sha256: ${expected}\n` +
            `  实际 sha256: ${actual}\n` +
            `请清除 npm 缓存后重装：npm cache clean --force && npx @cszx/webnovel-writer-opencode init`
          );
        }
        info(`离线包完整性校验通过 (sha256 ${expected.slice(0, 16)}…)`);
      } else {
        warn('离线包缺少 .sha256 校验文件（旧版本包），跳过完整性校验');
      }
      const s = createSpinner('解压到临时目录');
      s.start();
      const staging = createStagingDir(cwd);
      let count = 0;
      try {
        // tar 内根是 .opencode/：剥掉该前缀直接解到 staging 根
        count = await extractTarGz(offline, staging, '.opencode');
        validateStaged(staging, count);
      } catch (e) {
        s.fail(`解压失败: ${e.message}`);
        rmSync(staging, { recursive: true, force: true });
        process.stderr.write(`\n  更新失败: ${e.message}\n  现有 .opencode/ 未改动。\n`);
        process.exit(1);
      }
      try {
        writeStagedVersion(staging, 'offline');
        replaceOpencodeAtomically(cwd, staging);
      } catch (e) {
        s.fail(`替换失败: ${e.message}`);
        rmSync(staging, { recursive: true, force: true });
        process.stderr.write(`\n  更新失败: ${e.message}\n  现有 .opencode/ 未改动。\n`);
        process.exit(1);
      }
      s.stop(`已更新 ${count} 个文件`);
      stepOk(1, 2, `已更新（离线包，${count} 个文件）`);
    } else {
      // 离线包不存在，回退网络下载（下载/审计完成前不碰旧 .opencode/）
      step(1, 3, '下载最新版本');
      const urls = options.mirror
        ? [`${options.mirror}${GITHUB_TARBALL}`]
        : [GITHUB_TARBALL];
      for (const m of MIRRORS) urls.push(`${m}${GITHUB_TARBALL}`);

      const tmp = join(cwd, '_opencode_update.tar.gz');
      const s = createSpinner('下载中');
      s.start();
      if (!(await downloadWithFallback(urls, tmp))) {
        s.fail('下载失败');
        process.stderr.write('\n  所有下载地址均不可用。');
        process.stderr.write('\n  请使用 init 离线安装:\n');
        process.stderr.write('    npx @cszx/webnovel-writer-opencode init\n');
        process.exit(1);
      }
      s.stop('下载完成');
      stepOk(1, 3, '下载完成');

      // 分支 tarball 内容可变，没有可预置的哈希：只审计，不阻断。
      const netSha = await sha256File(tmp);
      info(`下载包 sha256: ${netSha}`);
      if (options.sha256) {
        if (!looksLikeSha256(options.sha256)) {
          try { unlinkSync(tmp); } catch {}
          error(`--sha256 不是合法的 sha256 hex: ${options.sha256}`);
        }
        if (netSha !== String(options.sha256).trim().toLowerCase()) {
          try { unlinkSync(tmp); } catch {}
          error(
            `下载包与 --sha256 不匹配，已中止。\n` +
            `  期望: ${String(options.sha256).trim().toLowerCase()}\n` +
            `  实际: ${netSha}`
          );
        }
        info('下载包与 --sha256 一致');
      }

      step(2, 3, '解压更新');
      const es = createSpinner('解压到临时目录');
      es.start();
      const staging = createStagingDir(cwd);
      let count = 0;
      try {
        count = await extractTarGz(tmp, staging, PREFIX);
        validateStaged(staging, count);
      } catch (e) {
        es.fail('解压失败');
        try { unlinkSync(tmp); } catch {}
        rmSync(staging, { recursive: true, force: true });
        process.stderr.write(`\n  更新失败: ${e.message}\n  现有 .opencode/ 未改动。\n`);
        process.stderr.write('  请使用 init 离线安装:\n');
        process.stderr.write('    npx @cszx/webnovel-writer-opencode init\n');
        process.exit(1);
      }
      try {
        writeStagedVersion(staging, 'network');
        replaceOpencodeAtomically(cwd, staging);
      } catch (e) {
        es.fail('替换失败');
        try { unlinkSync(tmp); } catch {}
        rmSync(staging, { recursive: true, force: true });
        process.stderr.write(`\n  更新失败: ${e.message}\n  现有 .opencode/ 未改动。\n`);
        process.exit(1);
      }
      es.stop(`已更新 ${count} 个文件`);
      stepOk(2, 3, `已更新 ${count} 个文件`);
      try { unlinkSync(tmp); } catch {}
    }

    const stepNum = existsSync(join(__pkgRoot, 'offline', 'opencode-bundle.tar.gz')) ? 2 : 3;
    const total = stepNum;
    step(stepNum, total, '更新 Python 依赖');
    const pr = await installPythonDeps(cwd);
    stepOk(stepNum, total, pr === 'updated' ? 'Python 依赖已更新' : '已跳过');

    success('更新完成！', ['已更新到最新版本']);
  } catch (e) {
    process.stderr.write(`\n更新失败: ${e.message}\n`);
    process.exit(1);
  }
}

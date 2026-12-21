/**
 * 安装/更新 .opencode/ 的共享原子替换逻辑。
 *
 * 为什么抽出来：init 与 update 都可能在已有安装上覆盖。旧 init 的顺序是
 * 「确认 → 删除旧目录 → 下载/解压」，任何失败都会让用户既没有旧工具链、
 * 也没有新工具链。update 已在 issue #36 改成「staging → 校验 → rename 替换
 * → 失败回滚」，这里把同一份实现给两者共用，避免两份再次漂移。
 */

import { existsSync, mkdtempSync, readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';

/** 在工作区同目录建 staging（同一文件系统，rename 才是原子的）。 */
export function createStagingDir(cwd, prefix = '.opencode-update-') {
  return mkdtempSync(join(cwd, prefix));
}

/** 校验 staging 里解出来的是一棵可用的 .opencode 树。 */
export function validateStaged(staging, count) {
  if (!count) throw new Error('压缩包为空');
  if (!existsSync(join(staging, 'scripts', 'webnovel.py'))) {
    throw new Error('解压结果缺少 scripts/webnovel.py');
  }
  if (!existsSync(join(staging, 'version.json')) && !existsSync(join(staging, 'opencode.json'))) {
    throw new Error('解压结果缺少 opencode.json');
  }
}

/**
 * 用 staging 替换 .opencode/：
 *   1. 旧 .opencode/ rename 成备份（不删除）
 *   2. staging rename 成 .opencode/
 *   3. 只有第 2 步成功才删除备份；第 2 步失败则把备份 rename 回来
 *
 * 任一步失败都保留（或恢复）旧安装。
 */
export function replaceOpencodeAtomically(cwd, staging) {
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

/** 从包自己的 package.json 读安装器版本；读不到返回 0.0.0。 */
export function getInstallerVersion(pkgRoot) {
  try {
    const mf = join(pkgRoot, 'package.json');
    if (existsSync(mf)) {
      const { version } = JSON.parse(readFileSync(mf, 'utf-8'));
      if (version) return version;
    }
  } catch {}
  return '0.0.0';
}

/** 把版本信息写进 staging（替换前写好，替换后立即是完整安装）。 */
export function writeStagedVersion(staging, source, pkgRoot) {
  const meta = {
    installer: getInstallerVersion(pkgRoot),
    source,
    timestamp: new Date().toISOString(),
  };
  writeFileSync(join(staging, 'version.json'), JSON.stringify(meta, null, 2), 'utf-8');
}

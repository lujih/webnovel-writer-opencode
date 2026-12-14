/**
 * uninstall 命令 — 卸载 .opencode/
 */

import { existsSync, rmSync, readFileSync } from 'node:fs';
import { join } from 'node:path';

import { step, stepOk, info, success, confirm, error } from '../core/ui.js';

/** 本包在 npm 上的名字——用于识别「这是源码仓库而不是书项目」。 */
const SOURCE_PACKAGE_NAME = '@cszx/webnovel-writer-opencode';

/**
 * 判断当前目录是不是**本包的源码仓库**。
 *
 * 为什么需要：`uninstall()` 无条件删除 `cwd/.opencode/`，并在 AGENTS.md 与
 * CLAUDE.md 逐字节相等时把两者一起删。在源码仓库里跑它等于把工具链本身删掉
 * （书项目不受影响，但开发者的工作副本会被清空）。现有测试都在 tmp 目录里，
 * 所以从未触发——而「在仓库根误跑一次」的代价是整个 .opencode/ 消失。
 *
 * 判据用 `package.json` 的 name 精确匹配，不看目录名/是否有 .git：
 * 前者无歧义，后者在很多无关目录里也成立。
 */
export function isSourceCheckout(cwd) {
  // 源码布局：本包自己的 package.json 在 `.npm-package/` 下（仓库根没有）。
  // 初版只看 `cwd/package.json`，在真实仓库里恒为 false——被测试当场抓到。
  const candidates = [
    join(cwd, '.npm-package', 'package.json'),
    join(cwd, 'package.json'),
  ];
  for (const pkgPath of candidates) {
    if (!existsSync(pkgPath)) continue;
    try {
      const pkg = JSON.parse(readFileSync(pkgPath, 'utf8'));
      if (pkg && pkg.name === SOURCE_PACKAGE_NAME) return true;
    } catch {
      // 坏 JSON 当作"不是"：宁可放行，也不要因解析失败卡住卸载
    }
  }
  return false;
}

export async function uninstall() {
  const cwd = process.cwd();
  const dest = join(cwd, '.opencode');

  if (isSourceCheckout(cwd)) {
    error('检测到当前目录是 webnovel-writer 的源码仓库（package.json name 为本包）。');
    info('uninstall 会删除 .opencode/ 与项目说明文件，源码仓库里它们应由 git 管理。');
    info('已中止。若确实要清理，请手动删除对应目录。');
    return;
  }

  if (!existsSync(dest)) {
    info('未找到 .opencode/，无需卸载。');
    return;
  }

  try {
    const doit = await confirm('确认卸载 .opencode/？这将删除所有写作工具链文件', false);
    if (!doit) { info('已取消'); return; }

    step(1, 1, '删除 .opencode/');
    rmSync(dest, { recursive: true, force: true });
    stepOk(1, 1, '.opencode/ 已删除');

    // 旧版本安装器曾把 AGENTS.md / CLAUDE.md 镜像部署到工作区根；现已不再分发，
    // 但旧安装留下的残留仍需清理——只删"未被用户改过"的镜像：AGENTS.md 逐字节
    // 等于 CLAUDE.md 即说明没被手工改过；两者不等则保留 AGENTS.md 并告知，
    // 用户的自定义指令不因卸载而丢失。
    const agents = join(cwd, 'AGENTS.md');
    const claude = join(cwd, 'CLAUDE.md');
    if (existsSync(agents) && existsSync(claude)) {
      const mirror = readFileSync(agents).equals(readFileSync(claude));
      if (mirror) {
        rmSync(agents); rmSync(claude);
        info('已删除未修改的项目说明（AGENTS.md / CLAUDE.md）');
      } else {
        info('AGENTS.md 与 CLAUDE.md 不一致（你改过说明文件），已保留两者');
      }
    } else {
      // 只有一个文件存在时**无法**判定它是不是「未修改的安装器镜像」。
      // 修复前这里无条件 rmSync：用户删掉 CLAUDE.md、只留自己写/改过的
      // AGENTS.md 时，卸载会把用户文件一起删掉——卸载不该碰用户内容。
      for (const f of [agents, claude]) {
        if (existsSync(f)) {
          const name = f.split(/[\\/]/).pop();
          info(`${name} 无法确认为安装器部署的镜像（另一份说明文件不存在），已保留`);
        }
      }
    }

    // 清理可能残留的临时文件
    for (const f of ['_opencode_dl.tar.gz', '_opencode_update.tar.gz']) {
      const p = join(cwd, f);
      try { if (existsSync(p)) rmSync(p); } catch {}
    }

    success('卸载完成', ['书项目文件（大纲/正文/设定集等）未被删除']);
  } catch (e) {
    process.stderr.write(`\n卸载失败: ${e.message}\n`);
    process.exit(1);
  }
}

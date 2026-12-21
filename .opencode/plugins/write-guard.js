/**
 * OpenCode Write Guard Plugin（V1 + V2 双兼容）
 *
 * 阻止 AI 通过 Write/Edit 工具直接写入受保护的运行时文件。
 * 这些文件只能通过 CLI 命令（webnovel.py chapter-commit 等）写入。
 *
 * 受保护文件：
 * - .webnovel/state.json
 * - .webnovel/index.db
 * - .webnovel/vectors.db
 * - .webnovel/memory_scratchpad.json
 * - .story-system/commits/
 * - .story-system/events/   （SSOT append-only 事件日志——伪造即改写历史）
 * - .story-system/MASTER_SETTING.json （合同源文件，改写即绕过 story_system_engine）
 *
 * 禁用方式：设置环境变量 WEBNOVEL_DISABLE_WRITE_GUARD=1
 *
 * ── 为什么是双入口 ──
 * OpenCode 2.0 换了插件 API，**V1 插件实现在 V2 里根本不会被加载**
 * （https://opencode.ai/v2/docs/build/plugins/migrate-v1）。两代形态：
 *
 *   V1: export default async () => ({ 'tool.execute.before': (input, output) => {} })
 *   V2: export default { id, setup(ctx) { ctx.tool.hook('execute.before', event => {}) } }
 *
 * 官方给的并存写法是同一个 default export 上同时提供 `setup`（V2 调用）与
 * `server`（V1 调用），前提是 OpenCode >= 1.18.29。本机当前装的是 1.18.34，
 * 满足该前提：升级前守卫照常工作，升级后也不会静默失效（V1 插件在 V2 里
 * 不报错、只是不加载——那才是真正危险的失败模式）。
 *
 * 有意**不** `import { Plugin } from '@opencode/plugin'`。原因为静态 import
 * 解析失败会让整个插件在 V1 下也加载不了——等于把"升级后失效"换成"现在就崩"。
 * V2 文档对默认导出的要求是"带 id 与 setup(ctx) 的定义"，属形状要求；`Plugin.define`
 * 是 TS 侧的书写便利，本文件是 .js，不需要类型。
 *
 * ⚠️ 该包现已**会被自动装上**：2026-10-04 实测，只要在项目里跑过一次 opencode，
 *     `.opencode/package.json` 就会被加上 `"@opencode-ai/plugin"`（与 lock 同步），
 *     回退后下次运行又出现，无法持久去除。所以上面那句"该包未安装"已不成立——
 *     保留不用它的理由只剩"少一个 import 依赖"，而非"装不上"。
 *     即便已安装也不用：形状要求用原生 default export 就满足，引入它没有收益。
 */

import { readFileSync, statSync } from 'node:fs'

const PROTECTED_SUFFIXES = [
  '.webnovel/state.json',
  '.webnovel/index.db',
  '.webnovel/vectors.db',
  '.webnovel/memory_scratchpad.json',
  '.story-system/commits/',
  '.story-system/events/',
  '.story-system/master_setting.json',
]

export const PLUGIN_ID = 'webnovel.write-guard'

/**
 * 会写文件的工具名。
 *
 * ⚠️ `patch` 是**内置工具**，不是第三方扩展：官方工具列表里它与 write/edit 并列，
 * 文档明写「`patch` 工具由 `edit` 权限控制，该权限涵盖所有文件修改操作
 * （`edit`、`write`、`patch`）」。旧实现只匹配 `write`/`edit`，于是
 * 「用 patch 改 state.json」整条路径不经过任何判定。
 */
const FILE_WRITE_TOOLS = new Set([
  'write', 'edit', 'patch', 'multiedit', 'apply_patch', 'str_replace_editor',
])

/**
 * 路径参数可能落在这些键上，**不同宿主/版本不一致**。
 *
 * 官方 plugins 文档里 `.env` 保护示例用的是 `output.args.filePath`（大驼峰）；
 * 本仓库的测试一直只喂 `path` / `file_path`。旧实现只读后两个，等于对
 * `filePath` 完全失明——而它很可能是真实宿主传的那个。
 * 多个都读是**单调收紧**：多读一个键只会多拦，不会放过原本拦得住的。
 */
const PATH_KEYS = ['filePath', 'file_path', 'path', 'filepath', 'filename', 'fileName']

function isDisabled() {
  return (
    process.env.WEBNOVEL_DISABLE_WRITE_GUARD === '1' ||
    process.env.WEBNOVEL_DISABLE_WRITE_GUARD === 'true'
  )
}

/**
 * 按**路径段**判断，而不是子串。
 *
 * 子串匹配把 `state.json.bak`、`my.webnovel/state.json.txt` 也当成受保护文件
 * （误杀）；误杀会让用户干脆关掉整层守卫。目录型后缀（以 `/` 结尾）只要
 * 出现在路径中即可，文件型必须是路径末尾。
 */
function isProtected(filePath) {
  if (!filePath) return false
  const segments = String(filePath)
    .replace(/\\/g, '/')
    .toLowerCase()
    .split('/')
    .filter(Boolean)

  return PROTECTED_SUFFIXES.some(suffix => {
    const want = suffix.toLowerCase().replace(/\/$/, '').split('/').filter(Boolean)
    const mustBeAtEnd = !suffix.endsWith('/')
    return _hasSegments(segments, want, mustBeAtEnd)
  })
}

function _hasSegments(segments, want, mustBeAtEnd) {
  if (!want.length || segments.length < want.length) return false
  const start = mustBeAtEnd ? segments.length - want.length : 0
  const end = mustBeAtEnd ? start : segments.length - want.length
  for (let i = start; i <= end; i++) {
    let ok = true
    for (let j = 0; j < want.length; j++) {
      if (segments[i + j] !== want[j]) { ok = false; break }
    }
    if (ok) return true
  }
  return false
}

/**
 * 从工具参数里抽出**目标路径**候选（不含正文）。
 *
 * 判据是「这个字符串描述的是要写到哪，而不是要写什么」：
 *
 * - 已知路径键（PATH_KEYS）——直接采纳；
 * - `patch` 的补丁正文（`patchText` / `patch` / `diff`）——虽然整体是正文，
 *   但补丁头 `*** Update File: <path>` / `--- a/<path>` / `+++ b/<path>`
 *   明确指定目标，必须解析出来，否则 patch 完全绕过守卫；
 * - 其余键一律**不扫**。早先的实现把所有字符串都当候选，结果「写一个正文里
 *   提到 `.webnovel/state.json` 的文档」会被误拦——那是误杀，用户会干脆
 *   设 WEBNOVEL_DISABLE_WRITE_GUARD=1 把整层保护关掉，比漏拦更糟。
 *
 * 取舍：宁可漏掉形态完全未知的写工具，也不误伤正常写作与改文档。
 */
const CONTENT_KEYS = new Set([
  'content', 'newString', 'new_string', 'oldString', 'old_string',
  'text', 'body', 'message', 'description', 'reason', 'prompt',
])

const PATCH_KEYS = ['patchText', 'patch', 'diff', 'patch_text']

// 补丁头里提取目标路径：*** Update File: /a/b、--- a/b、+++ b/c
const PATCH_HEADER_RE = /(?:^\*\*\* (?:Update|Add|Delete) File:\s*|\+\+\+\s+(?:b\/)?|---\s+(?:a\/)?)(\S+)/gm

function extractPatchTargets(patchText) {
  const out = []
  if (typeof patchText !== 'string') return out
  let m
  PATCH_HEADER_RE.lastIndex = 0
  while ((m = PATCH_HEADER_RE.exec(patchText)) !== null) {
    if (m[1]) out.push(m[1])
  }
  return out
}

function collectPathCandidates(args, depth = 0) {
  const out = []
  if (!args || typeof args !== 'object' || depth > 4) return out

  for (const key of PATH_KEYS) {
    const v = args[key]
    if (typeof v === 'string' && v) out.push(v)
  }
  for (const key of PATCH_KEYS) {
    const v = args[key]
    if (typeof v === 'string' && v) out.push(...extractPatchTargets(v))
  }
  for (const [key, value] of Object.entries(args)) {
    if (PATH_KEYS.includes(key) || PATCH_KEYS.includes(key)) continue
    if (CONTENT_KEYS.has(key)) continue // 正文不是目标，别误伤
    if (value && typeof value === 'object') {
      // 嵌套载荷（multiedit 的 edits[] 等）继续找路径键
      out.push(...collectPathCandidates(value, depth + 1))
    }
  }
  return out
}

/**
 * 判断一条 shell 命令是否**有写入意图**（传进来的已是小写）。
 *
 * 旧实现只有 `>` 与 `\b(write|tee|mv|cp|rm|del|erase|rename)\b`，实测漏掉：
 *   - PowerShell `Set-Content` / `Out-File` / `Add-Content`
 *   - 解释器内写文件 `node -e "require('fs').writeFileSync(...)"`、`python -c "...open(...,'w')"`
 *   - `sed -i` / `perl -pi` / `truncate` / `dd of=`
 * 判据只在**命中受保护路径之后**才被执行，所以宽松一点不会误伤正常写作命令。
 */
function hasWriteIntent(lower) {
  if (!lower) return false
  if (lower.includes('>')) return true // 重定向 / >> / PowerShell 也用它
  if (/\b(write|tee|mv|cp|rm|del|erase|rename|move|copy)\b/.test(lower)) return true
  // PowerShell cmdlet
  if (/\b(set-content|add-content|out-file|clear-content|new-item|remove-item|rename-item|move-item|copy-item)\b/.test(lower)) return true
  // 解释器内写盘：writeFileSync / writeFile / appendFile / createWriteStream / fs.write
  // pathlib 的 write_text / write_bytes 同样能覆盖受保护文件（Python 侧最常用）
  if (/(writefilesync|writefile|appendfile|createwritestream|fs\.write|write_text|write_bytes|open\([^)]*['"][wa])/.test(lower)) return true
  // .NET 静态写入（PowerShell 里 `[IO.File]::WriteAllText(...)` 等价于一次覆盖）
  if (/\[(system\.)?io\.file\]::(writealltext|writealllines|writeallbytes|appendalltext)/.test(lower)) return true
  // 版本控制回滚：`git checkout -- .webnovel/state.json` / `git restore` / `git reset --hard`
  // 都能把受保护文件覆盖成历史版本，且不经过任何 write 动词。
  if (/\bgit\s+(checkout|restore|reset|apply|stash)\b/.test(lower)) return true
  // 就地编辑 / 截断 / dd
  if (/\b(sed\s+-i|perl\s+-pi|truncate)\b/.test(lower)) return true
  // `dd ... of=` 的末尾是 `=`，后面跟非单词字符时 `\b` 不成立，不能加尾锚点
  if (/\bdd\s+[^|]*\bof=/.test(lower)) return true
  return false
}

// ── Bash 写目标分析（issue #31）──────────────────────────────────────────
// 旧判定只看「整条命令文本里同时出现受保护路径和写意图」，heredoc 里一段
// 只读脚本只要顺带提到 .webnovel/state.json、旁边又写了 write_text 去写
// 无关的 .tmp 文件，就会被误拦。这里改为提取「实际写入目标」再比对。

const REDIRECT_OPS = new Set(['>', '>>', '>|', '&>'])
const HEREDOC_OPS = new Set(['<<', '<<-', '<<<'])

function hasProtectedSuffixIn(text) {
  if (!text) return false
  const lower = String(text).toLowerCase().replace(/\\/g, '/')
  return PROTECTED_SUFFIXES.some(suffix => lower.includes(suffix.toLowerCase()))
}

function baseName(token) {
  return String(token || '')
    .replace(/\\/g, '/')
    .split('/')
    .pop()
    .toLowerCase()
    .replace(/\.(exe|cmd|bat|ps1)$/, '')
}

function joinDestPath(dest, src) {
  if (!dest) return ''
  const d = String(dest).replace(/\\/g, '/')
  const base = String(src || '').replace(/\\/g, '/').split('/').pop()
  if (!base) return d
  return d.endsWith('/') ? `${d}${base}` : `${d}/${base}`
}

// ── 路径解析（`cd` 之后相对目标会失去受保护后缀）───────────────────────

function normalizePath(p) {
  const s = String(p || '').replace(/\\/g, '/')
  const absolute = s.startsWith('/') || /^[A-Za-z]:(\/|$)/.test(s)
  const out = []
  for (const part of s.split('/')) {
    if (!part || part === '.') continue
    if (part === '..') {
      if (out.length && out[out.length - 1] !== '..') out.pop()
      else if (!absolute) out.push('..')
    } else {
      out.push(part)
    }
  }
  let res = out.join('/')
  if (absolute && !/^[A-Za-z]:/.test(res)) res = '/' + res
  return res
}

function isAbsoluteLike(p) {
  const s = String(p || '')
  return /^[A-Za-z]:[\\/]/.test(s) || /^[\\/]/.test(s) ||
    /^~([\\/]|$)/.test(s) || s.startsWith('$HOME')
}

function joinPath(cwd, target) {
  if (!cwd) return normalizePath(target)
  if (isAbsoluteLike(target)) return normalizePath(target)
  return normalizePath(`${cwd}/${target}`)
}

/** 会写文件的命令名（用于 find -exec / xargs 的下游判定）。 */
const WRITE_COMMANDS = new Set([
  'rm', 'rmdir', 'mv', 'cp', 'copy', 'move', 'tee', 'dd', 'truncate', 'touch',
  'sed', 'perl', 'set-content', 'add-content', 'out-file', 'clear-content',
  'remove-item', 'rename-item', 'move-item', 'copy-item', 'unlink', 'shred',
])

/** 简化 shell 词法：保留引号内文本为一个词，把重定向符拆成独立 token。 */
function tokenizeShell(text) {
  const tokens = []
  let cur = ''
  let quote = ''
  const push = () => {
    if (cur) {
      tokens.push(cur)
      cur = ''
    }
  }
  for (let i = 0; i < text.length; i++) {
    const ch = text[i]
    if (quote) {
      if (ch === quote) {
        quote = ''
        continue
      }
      if (quote === '"' && ch === '\\' && i + 1 < text.length) {
        const nx = text[i + 1]
        if ('"$`\\'.includes(nx)) {
          cur += nx
          i++
          continue
        }
        if (nx === '\n') {
          i++
          continue
        }
        cur += ch
        continue
      }
      cur += ch
      continue
    }
    if (ch === "'" || ch === '"') {
      quote = ch
      continue
    }
    if (ch === '\\' && i + 1 < text.length) {
      cur += text[i + 1]
      i++
      continue
    }
    if (ch === '\n' || ch === ';') {
      push()
      tokens.push(';')
      continue
    }
    if (ch === '|') {
      push()
      if (text[i + 1] === '|') {
        tokens.push('||')
        i++
      } else {
        tokens.push('|')
      }
      continue
    }
    if (ch === '&') {
      push()
      if (text[i + 1] === '&') {
        tokens.push('&&')
        i++
        continue
      }
      if (text[i + 1] === '>') {
        tokens.push('&>')
        i++
        continue
      }
      cur += '&'
      continue
    }
    if (ch === '>') {
      if (/^\d+$/.test(cur)) cur = ''
      push()
      if (text[i + 1] === '>') {
        tokens.push('>>')
        i++
      } else if (text[i + 1] === '|') {
        tokens.push('>|')
        i++
      } else {
        tokens.push('>')
      }
      continue
    }
    if (ch === '<') {
      push()
      if (text[i + 1] === '<') {
        if (text[i + 2] === '<') {
          tokens.push('<<<')
          i += 2
        } else if (text[i + 2] === '-') {
          tokens.push('<<-')
          i += 2
        } else {
          tokens.push('<<')
          i++
        }
      } else {
        tokens.push('<')
      }
      continue
    }
    if (/\s/.test(ch)) {
      push()
      continue
    }
    cur += ch
  }
  push()
  return tokens
}

/**
 * 抽出 heredoc 正文并把正文从 shell 文本中移除。
 * 正文只在确认被解释器消费时（python/node/bash）才做写目标分析；
 * `cat > note.txt <<EOF` 的正文是数据，提到受保护路径不算写入。
 */
function extractHeredocs(command) {
  const lines = String(command || '').split(/\r?\n/)
  const shellLines = []
  const heredocs = []
  let i = 0
  while (i < lines.length) {
    const line = lines[i]
    shellLines.push(line)
    const markers = []
    const re = /<<(-?)\s*(?:'([^']+)'|"([^"]+)"|([A-Za-z_][\w-]*))/g
    let m
    while ((m = re.exec(line)) !== null) {
      if (line.startsWith('<<<', m.index)) continue
      const delimiter = m[2] || m[3] || m[4]
      if (delimiter) markers.push({ delimiter, stripTabs: m[1] === '-' })
    }
    if (!markers.length) {
      i++
      continue
    }
    let j = i + 1
    for (const marker of markers) {
      const body = []
      while (j < lines.length) {
        const raw = lines[j]
        const cmp = marker.stripTabs ? raw.replace(/^\t+/, '') : raw
        if (cmp.trim() === marker.delimiter) {
          j++
          break
        }
        body.push(raw)
        j++
      }
      heredocs.push({ delimiter: marker.delimiter, body: body.join('\n'), markerLine: line })
    }
    i = j
  }
  return { shellText: shellLines.join('\n'), heredocs }
}

function splitTopLevel(text, separators) {
  const parts = []
  let buf = ''
  let quote = ''
  let depth = 0
  for (let i = 0; i < text.length; i++) {
    const ch = text[i]
    if (quote) {
      buf += ch
      if (ch === '\\' && quote !== "'" && i + 1 < text.length) {
        buf += text[++i]
        continue
      }
      if (ch === quote) quote = ''
      continue
    }
    if (ch === "'" || ch === '"' || ch === '`') {
      quote = ch
      buf += ch
      continue
    }
    if (ch === '(' || ch === '[' || ch === '{') depth++
    if (ch === ')' || ch === ']' || ch === '}') depth = Math.max(0, depth - 1)
    if (depth === 0 && separators.includes(ch)) {
      parts.push(buf)
      buf = ''
      continue
    }
    buf += ch
  }
  parts.push(buf)
  return parts
}

function resolvePythonExpr(expr, vars, depth = 0) {
  if (depth > 6) return null
  let text = String(expr || '').trim()
  if (!text) return null
  // 去掉外层平衡括号
  while (text.startsWith('(') && text.endsWith(')')) {
    let level = 0
    let balanced = true
    for (let i = 0; i < text.length; i++) {
      if (text[i] === '(') level++
      else if (text[i] === ')') level--
      if (level === 0 && i < text.length - 1) {
        balanced = false
        break
      }
    }
    if (!balanced) break
    text = text.slice(1, -1).trim()
  }
  const strWrap = text.match(/^(?:str|os\.fspath)\((.*)\)$/)
  if (strWrap) return resolvePythonExpr(strWrap[1], vars, depth + 1)
  // 简单字符串字面量（允许 r/b/u/f 前缀；f-string 含占位符时无法静态求值）
  const lit = text.match(/^[rRbBuUfF]{0,2}(['"])([\s\S]*)\1$/)
  if (lit) {
    if (/^[fF]/.test(text) && /\{[^}]*\}/.test(lit[2])) return null
    return lit[2]
  }
  if (/^[A-Za-z_]\w*$/.test(text)) {
    if (Object.prototype.hasOwnProperty.call(vars, text)) {
      return resolvePythonExpr(vars[text], vars, depth + 1)
    }
    return null
  }
  const pathCtor = text.match(/^(?:pathlib\.)?Path\((.*)\)$/)
  if (pathCtor) {
    const inner = splitTopLevel(pathCtor[1], ',')
    if (inner.length === 1) return resolvePythonExpr(inner[0], vars, depth + 1)
    const resolved = inner.map(part => resolvePythonExpr(part, vars, depth + 1))
    return resolved.every(v => v !== null) ? resolved.join('/').replace(/\/+/g, '/') : null
  }
  const joinCall = text.match(/^(?:os\.path\.join|posixpath\.join)\((.*)\)$/)
  if (joinCall) {
    const parts = splitTopLevel(joinCall[1], ',')
    const resolved = parts.map(part => resolvePythonExpr(part, vars, depth + 1))
    return resolved.every(v => v !== null) ? resolved.join('/').replace(/\/+/g, '/') : null
  }
  // pathlib 的 `/` 拼接：Path('a') / 'b' 或 base / 'b'
  const slashParts = splitTopLevel(text, '/')
  if (slashParts.length > 1) {
    const resolved = slashParts.map(part => resolvePythonExpr(part, vars, depth + 1))
    if (resolved.every(v => v !== null)) {
      return resolved.join('/').replace(/\/+/g, '/')
    }
  }
  return null
}

function collectPythonWriteTargets(code, ctx) {
  const text = String(code || '')
  const vars = {}
  const assignRe = /(?:^|\n)[ \t]*([A-Za-z_]\w*)[ \t]*=[ \t]*([^\n#]+)/g
  let am
  while ((am = assignRe.exec(text)) !== null) {
    const rhs = am[2].trim()
    if (rhs && !rhs.startsWith('=')) vars[am[1]] = rhs
  }
  const addTarget = (expr) => {
    const resolved = resolvePythonExpr(expr, vars)
    ctx.state.writeCalls++
    if (resolved === null) {
      ctx.state.uncertain = true
    } else if (resolved) {
      ctx.writeTargets.push({ target: resolved, source: 'python' })
    }
  }
  const isWriteMode = (snippet) => {
    const mm = snippet.match(/^\s*(?:mode\s*=\s*)?(['"])([^'"]*)\1/) ||
      snippet.match(/^\s*[^,)]*,\s*(?:mode\s*=\s*)?(['"])([^'"]*)\1/)
    return Boolean(mm && /[wax+]/.test(mm[2]))
  }
  const readSnippet = (index) => text.slice(index, index + 160)

  let m
  const pathCallRe = /(?:pathlib\.)?Path\(\s*([^()\n]+?)\s*\)\s*\.\s*(write_text|write_bytes|touch|unlink|rmdir|rename|replace|mkdir|open)\s*\(/g
  while ((m = pathCallRe.exec(text)) !== null) {
    const method = m[2]
    if (method === 'open' && !isWriteMode(readSnippet(pathCallRe.lastIndex))) continue
    addTarget(m[1])
  }
  const varCallRe = /(?<![\w.])([A-Za-z_]\w*)\s*\.\s*(write_text|write_bytes|touch|unlink|rmdir|rename|replace|mkdir|open)\s*\(/g
  while ((m = varCallRe.exec(text)) !== null) {
    const receiver = m[1]
    if (!Object.prototype.hasOwnProperty.call(vars, receiver)) continue
    const method = m[2]
    if (method === 'open' && !isWriteMode(readSnippet(varCallRe.lastIndex))) continue
    addTarget(receiver)
  }
  const bareOpenRe = /(?<![\w.])(?:io\.|codecs\.)?open\s*\(\s*([^,\n)]+?)\s*(?:,\s*(?:mode\s*=\s*)?(['"])([^'"]*)\2)?\s*[),]/g
  while ((m = bareOpenRe.exec(text)) !== null) {
    const mode = m[3] || ''
    if (!/[wax+]/.test(mode)) continue
    addTarget(m[1])
  }
  const osSingleRe = /(?:os\.(?:remove|unlink|rmdir)|os\.makedirs|(?:os\.)?mkdir)\s*\(\s*([^,\n)]+?)\s*[),]/g
  while ((m = osSingleRe.exec(text)) !== null) addTarget(m[1])
  const osPairRe = /(os\.(?:rename|replace)|shutil\.(?:move|copy|copy2|copyfile|rmtree))\s*\(\s*([^,\n)]+?)\s*(?:,\s*([^,\n)]+?)\s*)?[),]/g
  while ((m = osPairRe.exec(text)) !== null) {
    const fn = m[1]
    if (fn === 'shutil.rmtree') {
      addTarget(m[2])
      continue
    }
    if (fn.startsWith('shutil.copy')) {
      if (m[3]) addTarget(m[3])
      continue
    }
    addTarget(m[2])
    if (m[3]) addTarget(m[3])
  }
}

function collectNodeWriteTargets(code, ctx) {
  const text = String(code || '')
  const vars = {}
  const assignRe = /(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(['"`])([\s\S]*?)\2/g
  let am
  while ((am = assignRe.exec(text)) !== null) vars[am[1]] = am[3]
  const resolve = (expr) => {
    const t = String(expr || '').trim()
    const lit = t.match(/^(['"`])([\s\S]*?)\1$/)
    if (lit) return lit[2].includes('${') ? null : lit[2]
    if (/^[A-Za-z_$][\w$]*$/.test(t) && Object.prototype.hasOwnProperty.call(vars, t)) return vars[t]
    return null
  }
  const apiRe = /(?:^|[^\w$])(?:fs\.|fse\.)?(?:promises\.)?(writeFileSync|writeFile|appendFileSync|appendFile|createWriteStream|truncateSync|truncate|unlinkSync|unlink|rmSync|rm|rmdirSync|rmdir|renameSync|rename|copyFileSync|copyFile|openSync)\s*\(\s*([^,\n)]+)/g
  let m
  let matched = 0
  while ((m = apiRe.exec(text)) !== null) {
    matched++
    ctx.state.writeCalls++
    const resolved = resolve(m[2])
    if (resolved === null) ctx.state.uncertain = true
    else ctx.writeTargets.push({ target: resolved, source: 'node' })
  }
  void matched
}

function addTarget(ctx, target, source) {
  let clean = String(target || '').trim()
  if (!clean) return
  // 相对目标先按当前 shell 工作目录解析：`cd .webnovel && rm state.json`
  if (ctx.cwd && !isAbsoluteLike(clean)) clean = joinPath(ctx.cwd, clean)
  ctx.writeTargets.push({ target: clean, source })
}

function powerShellTargets(args) {
  const out = []
  for (let i = 0; i < args.length; i++) {
    const a = args[i]
    const low = a.toLowerCase()
    if (['-path', '-filepath', '-literalpath', '-destination'].includes(low) && args[i + 1]) {
      out.push(args[i + 1])
      i++
      continue
    }
    if (low.startsWith('-')) {
      // 带值开关：跳过其值，避免把 -Value 的内容误当路径
      if (['-value', '-encoding', '-inputobject', '-itemtype', '-name', '-newname', '-filter', '-include', '-exclude'].includes(low)) i++
      continue
    }
    out.push(a)
  }
  return out
}

/**
 * `python x.py` / `node x.js`：读脚本内容再复用内联代码的分析器。
 *
 * 为什么必须做：受保护路径可以只出现在脚本文件里，命令行完全看不到它。
 * 项目自己的 CLI（`.opencode/scripts/`）是受信任的写入通道，直接跳过——
 * 静态分析它只会把正常的 chapter-commit 判成越权。
 */
function analyzeInterpreterScript(args, ctx, kind) {
  for (let i = 0; i < args.length; i++) {
    const a = args[i]
    if (a.startsWith('-')) {
      if (['-r', '--require', '--loader', '--import', '-W', '-X'].includes(a)) i++
      continue
    }
    if (kind === 'python' && /\.py$/i.test(a)) {
      runScriptAnalysis(a, ctx, collectPythonWriteTargets)
    } else if (kind === 'node' && /\.(js|mjs|cjs)$/i.test(a)) {
      runScriptAnalysis(a, ctx, collectNodeWriteTargets)
    }
    return
  }
}

function runScriptAnalysis(scriptPath, ctx, collector) {
  const resolved = joinPath(ctx.cwd, scriptPath)
  const normalized = resolved.replace(/\\/g, '/').toLowerCase()
  if (normalized.includes('/.opencode/scripts/') ||
      normalized.startsWith('.opencode/scripts/')) {
    return
  }
  let stat = null
  try {
    stat = statSync(resolved)
  } catch (e) {
    // 文件不存在：宿主会自己报错，不算“无法判断”（否则 `python webnovel.py`
    // 这种相对路径写错一次就会把所有命令拦下）。
    if (!e || e.code !== 'ENOENT') ctx.state.uncertain = true
    return
  }
  if (!stat.isFile() || stat.size > 256 * 1024) {
    // 存在但读不了 / 太大：不能假装它是安全的
    ctx.state.uncertain = true
    return
  }
  try {
    collector(readFileSync(resolved, 'utf8'), ctx)
  } catch {
    ctx.state.uncertain = true
  }
}

function analyzeShellSegment(tokens, ctx) {
  const words = []
  for (let i = 0; i < tokens.length; i++) {
    const t = tokens[i]
    if (REDIRECT_OPS.has(t)) {
      const target = tokens[i + 1] || ''
      if (target && !target.startsWith('&') && target !== '-') {
        addTarget(ctx, target, 'redirect')
      }
      i++
      continue
    }
    if (HEREDOC_OPS.has(t) || t === '<') {
      i++
      continue
    }
    if (t === '&') continue
    words.push(t)
  }
  let idx = 0
  while (idx < words.length && /^[A-Za-z_][A-Za-z0-9_]*=/.test(words[idx])) idx++
  while (idx < words.length && ['sudo', 'nohup', 'time', 'env', 'command'].includes(baseName(words[idx]))) {
    idx++
    while (idx < words.length && words[idx].startsWith('-')) idx++
  }
  if (idx >= words.length) return
  const cmd = baseName(words[idx])
  const args = words.slice(idx + 1)
  const nonFlag = args.filter(a => a && !a.startsWith('-') && a !== '--')
  const firstNonFlag = nonFlag[0]
  const lastNonFlag = nonFlag[nonFlag.length - 1]

  // 工作目录是 shell 的隐式状态：`cd .webnovel && rm state.json` 里
  // 目标字符串只有 `state.json`，不含任何受保护后缀。按段顺序跟踪。
  if (['cd', 'chdir', 'pushd', 'set-location', 'sl'].includes(cmd)) {
    const dest = args.find(a => !a.startsWith('-') && a !== '--')
    ctx.cwd = dest ? joinPath(ctx.cwd, dest) : ''
    return
  }
  if (cmd === 'popd') {
    ctx.cwd = ''   // 目录栈无法静态还原，退回未知
    return
  }

  if (cmd === 'find' || cmd === 'fd') {
    const roots = []
    for (const a of args) {
      if (a.startsWith('-') || a === '(' || a === '!' || a === '\\(') break
      roots.push(a)
    }
    const deleting = args.includes('-delete')
    const execIdx = args.findIndex(a => a === '-exec' || a === '-execdir')
    const execWrites = execIdx >= 0 && WRITE_COMMANDS.has(baseName(args[execIdx + 1]))
    if (!deleting && !execWrites) return
    const nameIdx = args.findIndex(a => a === '-name' || a === '-iname')
    const namePattern = nameIdx >= 0 ? String(args[nameIdx + 1] || '') : ''
    for (const root of roots) {
      if (namePattern && !/[*?[\]]/.test(namePattern)) {
        addTarget(ctx, `${root}/${namePattern}`, 'find')
      } else {
        // 名字是通配或没给：无法确定最终目标，保守标记
        addTarget(ctx, root, 'find')
        ctx.state.uncertain = true
      }
    }
    return
  }

  if (cmd === 'xargs') {
    const downstream = baseName(args.find(a => !a.startsWith('-')) || '')
    if (WRITE_COMMANDS.has(downstream)) ctx.state.uncertain = true
    return
  }

  if (cmd === 'tee') {
    nonFlag.forEach(a => addTarget(ctx, a, 'tee'))
    return
  }
  if (['cp', 'copy', 'copy-item', 'xcopy', 'robocopy'].includes(cmd)) {
    if (cmd === 'copy-item') {
      const targets = powerShellTargets(args)
      if (targets.length) {
        const destMatch = args.findIndex(a => a.toLowerCase() === '-destination')
        if (destMatch >= 0 && args[destMatch + 1]) addTarget(ctx, args[destMatch + 1], cmd)
        else if (targets.length > 1) addTarget(ctx, targets[targets.length - 1], cmd)
        if (targets.length > 1) addTarget(ctx, joinDestPath(targets[targets.length - 1], targets[0]), cmd)
      }
    } else if (lastNonFlag) {
      addTarget(ctx, lastNonFlag, cmd)
      if (nonFlag.length > 1) addTarget(ctx, joinDestPath(lastNonFlag, firstNonFlag), cmd)
    }
    return
  }
  if (['mv', 'move', 'move-item', 'rename', 'rename-item'].includes(cmd)) {
    const targets = ['move-item', 'rename-item'].includes(cmd) ? powerShellTargets(args) : nonFlag
    targets.forEach(a => addTarget(ctx, a, cmd))
    if (targets.length > 1) addTarget(ctx, joinDestPath(targets[targets.length - 1], targets[0]), cmd)
    return
  }
  if (['rm', 'rmdir', 'del', 'erase', 'remove-item', 'unlink'].includes(cmd)) {
    const targets = cmd === 'remove-item' ? powerShellTargets(args) : nonFlag
    targets.forEach(a => addTarget(ctx, a, cmd))
    return
  }
  if (cmd === 'touch') {
    nonFlag.forEach(a => addTarget(ctx, a, 'touch'))
    return
  }
  if (['set-content', 'add-content', 'out-file', 'clear-content', 'new-item'].includes(cmd)) {
    const targets = powerShellTargets(args)
    if (targets.length) addTarget(ctx, targets[0], cmd)
    return
  }
  if (cmd === 'sed' || cmd === 'perl') {
    const inPlace = args.some(a => a === '--in-place' || a === '-i' || a.startsWith('-i') ||
      (cmd === 'perl' && /^-[a-zA-Z]*i/.test(a)))
    if (inPlace) nonFlag.forEach(a => addTarget(ctx, a, cmd))
    return
  }
  if (cmd === 'truncate') {
    nonFlag.forEach(a => addTarget(ctx, a, 'truncate'))
    return
  }
  if (cmd === 'dd') {
    args.forEach(a => {
      if (a.startsWith('of=')) addTarget(ctx, a.slice(3), 'dd')
    })
    return
  }
  if (cmd === 'git') {
    const subIdx = args.findIndex(a => !a.startsWith('-'))
    const sub = subIdx >= 0 ? args[subIdx] : ''
    if (['checkout', 'restore', 'reset', 'apply', 'stash', 'clean'].includes(sub)) {
      args.slice(subIdx + 1).forEach(a => addTarget(ctx, a, 'git'))
    }
    return
  }
  if (/^python(\d+(\.\d+)?)?$/.test(cmd) || cmd === 'py') {
    for (let i = 0; i < args.length; i++) {
      if (args[i] === '-c' && args[i + 1] !== undefined) {
        collectPythonWriteTargets(args[i + 1], ctx)
        ctx.state.codeHandled = true
        return
      }
      if (args[i] === '-m') {
        // 模块执行：模块源码不在命令行里，静态分析无从下手
        return
      }
      if (args[i] === '-X' || args[i] === '-W') {
        i++
        continue
      }
    }
    analyzeInterpreterScript(args, ctx, 'python')
    return
  }
  if (['node', 'nodejs', 'bun', 'deno'].includes(cmd)) {
    for (let i = 0; i < args.length; i++) {
      if ((args[i] === '-e' || args[i] === '--eval') && args[i + 1] !== undefined) {
        collectNodeWriteTargets(args[i + 1], ctx)
        ctx.state.codeHandled = true
        return
      }
    }
    analyzeInterpreterScript(args, ctx, 'node')
    return
  }
  if (['bash', 'sh', 'zsh', 'dash', 'pwsh', 'powershell'].includes(cmd)) {
    for (let i = 0; i < args.length; i++) {
      if ((args[i] === '-c' || args[i] === '-Command' || args[i] === '-command') && args[i + 1] !== undefined) {
        ctx.state.codeHandled = true
        analyzeCommand(args[i + 1], ctx, (ctx.depth || 0) + 1)
        return
      }
    }
  }
}

function analyzeCommand(command, ctx, depth) {
  if (depth > 4) {
    ctx.state.uncertain = true
    return
  }
  const prevDepth = ctx.depth || 0
  ctx.depth = depth
  const { shellText, heredocs } = extractHeredocs(command)
  const tokens = tokenizeShell(shellText)
  let segment = []
  const flush = () => {
    if (segment.length) analyzeShellSegment(segment, ctx)
    segment = []
  }
  for (const tok of tokens) {
    if (tok === ';' || tok === '|' || tok === '&&' || tok === '||') flush()
    else segment.push(tok)
  }
  flush()
  for (const h of heredocs) {
    const marker = String(h.markerLine || '').toLowerCase()
    if (/\bgit\s+apply\b/.test(marker)) {
      // 补丁正文里的 `*** Update File:` / `+++ b/...` 才是真正的写入目标
      extractPatchTargets(h.body).forEach(t => addTarget(ctx, t, 'git-apply'))
    } else if (/(^|[\s;&|])(?:[^\s;&|]*\/)?(?:python[\d.]*|py)(\s|$)/.test(marker)) {
      ctx.state.codeHandled = true
      collectPythonWriteTargets(h.body, ctx)
    } else if (/(^|[\s;&|])(?:[^\s;&|]*\/)?(?:node|nodejs|bun|deno)(\s|$)/.test(marker)) {
      ctx.state.codeHandled = true
      collectNodeWriteTargets(h.body, ctx)
    } else if (/(^|[\s;&|])(?:[^\s;&|]*\/)?(?:bash|sh|zsh|dash)(\s|$)/.test(marker)) {
      ctx.state.codeHandled = true
      analyzeCommand(h.body, ctx, depth + 1)
    }
  }
  ctx.depth = prevDepth
}

/**
 * 分析一条 Bash 命令是否真的会写入受保护文件，返回命中的目标或 null。
 */
function findProtectedBashWrite(command) {
  if (!command) return null
  const lower = String(command).toLowerCase().replace(/\\/g, '/')
  // 目录形式（`cp ... .webnovel/`）不含完整受保护后缀，也必须进入分析；
  // 真正的拦截仍由解析出的写入目标决定。
  const mentionsProtected = hasProtectedSuffixIn(command) ||
    lower.includes('.webnovel') || lower.includes('.story-system')
  // 解释器执行脚本文件时，受保护路径可能只写在脚本内容里。
  const runsScript = /\b(python[\d.]*|py|node|nodejs|bun|deno)\b[^\n|;&]*(\.py|\.js|\.mjs|\.cjs)\b/i.test(command)
  if (!mentionsProtected && !runsScript) {
    return null
  }
  const ctx = {
    writeTargets: [],
    state: { uncertain: false, writeCalls: 0, codeHandled: false },
    depth: 0,
    cwd: '',
  }
  analyzeCommand(command, ctx, 0)
  for (const item of ctx.writeTargets) {
    if (isProtected(item.target)) return item.target
  }
  if (ctx.state.uncertain) return '受保护路径（写入目标无法静态解析）'
  // 兜底：仅覆盖结构化分析没解析的 .NET 静态写入 API；不再用「全文同时出现
  // 受保护路径与写意图」的共现判定（`echo ... > /tmp/x` 曾被它误拦）。
  const dotnetWrite = /\[(?:system\.)?io\.file\]::(?:writealltext|writealllines|writeallbytes|appendalltext)\s*\(\s*['"]([^'"]+)['"]/i
  const dotnetHit = String(command).match(dotnetWrite)
  if (dotnetHit && isProtected(dotnetHit[1])) return dotnetHit[1]
  return null
}

/**
 * 诊断开关：把本次工具调用的参数**键名**打到 stderr。
 *
 * 之所以需要它：`filePath` vs `path` 这个键名决定守卫是否真正生效，
 * 但只有**真实宿主**能给出最终答案（本仓库没有可运行的 OpenCode 二进制）。
 * 在真机上设 WEBNOVEL_WRITE_GUARD_DEBUG=1 跑一次 Edit，看 stderr 打印的键名
 * 即可确证。不设该变量时零输出、零开销。
 */
function debugLog(tool, args) {
  if (process.env.WEBNOVEL_WRITE_GUARD_DEBUG !== '1') return
  let keys = []
  try {
    keys = args && typeof args === 'object' ? Object.keys(args) : []
  } catch {
    keys = ['<unreadable>']
  }
  try {
    process.stderr.write(
      `[write-guard] tool=${JSON.stringify(tool)} argKeys=${JSON.stringify(keys)}\n`)
  } catch {
    // stderr 不可写时不能让守卫失效
  }
}

/**
 * 核心判定，命中即 throw，由宿主拒绝该次工具调用。
 * 两代 hook 只在入参形状上不同：
 *   V1 → tool: input.tool,  args: output.args
 *   V2 → tool: event.tool, args: event.input
 */
export function guard(tool, args) {
  if (isDisabled()) return
  const name = String(tool || '').toLowerCase()
  const a = args || {}

  debugLog(tool, a)

  // 拦截所有会写文件的工具（write / edit / patch / ...）
  if (FILE_WRITE_TOOLS.has(name)) {
    const candidates = collectPathCandidates(a)
    const hit = candidates.find(p => isProtected(p))
    if (hit) {
      throw new Error(
        `🚫 禁止直接写入 ${hit}。` +
        `这些文件只能通过 CLI 命令写入：\n` +
        `  python webnovel.py chapter-commit\n` +
        `  python webnovel.py state set-chapter-status\n` +
        `如需临时禁用此保护，需在启动 OpenCode 的宿主进程环境中设置 ` +
        `WEBNOVEL_DISABLE_WRITE_GUARD=1（在命令里加前缀只影响子进程，不改变守卫判定）`
      )
    }
  }

  // 拦截 Bash 工具中的直接文件写入
  if (name === 'bash' || name === 'shell') {
    const command = a.command || ''
    const hit = findProtectedBashWrite(command)
    if (hit) {
      throw new Error(
        `🚫 禁止通过 Bash 直接写入受保护文件（${hit}）。` +
        `请使用 CLI 命令：python webnovel.py chapter-commit\n` +
        `如需临时禁用此保护，需在启动 OpenCode 的宿主进程环境中设置 ` +
        `WEBNOVEL_DISABLE_WRITE_GUARD=1；在 Bash 命令里加此前缀只影响子进程，不会改变守卫判定。`
      )
    }
  }
}

export default {
  id: PLUGIN_ID,

  // ── OpenCode V2 ──
  async setup(ctx) {
    await ctx.tool.hook('execute.before', (event) => {
      guard(event.tool, event.input)
    })
  },

  // ── OpenCode V1（>= 1.18.29 支持 object 入口）──
  async server() {
    return {
      'tool.execute.before': async (input, output) => {
        guard(input.tool, output.args)
      },
    }
  },
}

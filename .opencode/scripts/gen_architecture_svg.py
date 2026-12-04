#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成 docs/architecture-overview.svg —— 一张自包含的分层架构图。

为什么不依赖 mermaid / graphviz / matplotlib：三者在本机都没有（实测），
而架构图应当**随仓库可变**、不需要任何渲染工具链就能看。
SVG 是纯文本、可 diff、可缩放、浏览器与 VS Code 直接打开。

布局是硬编码坐标（1600×1180），因为图形结构是稳定的：6 个分层 + 3 条入口。
改动结构时改 `LAYERS` 里的条目即可，不用碰绘制逻辑。
"""
from __future__ import annotations

from pathlib import Path

W, H = 1640, 1080
FONT = "'Microsoft YaHei', 'PingFang SC', 'Noto Sans CJK SC', sans-serif"
MONO = "'Cascadia Code', Consolas, 'Courier New', monospace"

# 主题色：与 dashboard 暗色主题同源（深底 + 青绿主色 + 琥珀警示）
BG = "#0f1419"
PANEL = "#161d26"
PANEL_ALT = "#1c2530"
BORDER = "#2b3947"
TEXT = "#e6edf3"
MUTED = "#8b98a5"
ACCENT = "#4ec9b0"
BLUE = "#569cd6"
AMBER = "#d7a94b"
RED = "#e06c75"
PURPLE = "#c586c0"


def esc(text: str) -> str:
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def rect(x, y, w, h, *, fill=PANEL, stroke=BORDER, rx=8, sw=1.2, dash=None, opacity=None):
    attrs = [f'x="{x}"', f'y="{y}"', f'width="{w}"', f'height="{h}"',
             f'rx="{rx}"', f'fill="{fill}"', f'stroke="{stroke}"', f'stroke-width="{sw}"']
    if dash:
        attrs.append(f'stroke-dasharray="{dash}"')
    if opacity is not None:
        attrs.append(f'opacity="{opacity}"')
    return f"<rect {' '.join(attrs)}/>"


def text(x, y, s, *, size=13, fill=TEXT, anchor="start", weight="400", family=None, opacity=None):
    fam = family or FONT
    extra = f' opacity="{opacity}"' if opacity is not None else ""
    return (f'<text x="{x}" y="{y}" font-family="{fam}" font-size="{size}" '
            f'fill="{fill}" text-anchor="{anchor}" font-weight="{weight}"{extra}>{esc(s)}</text>')


def arrow(x1, y1, x2, y2, *, color=BORDER, sw=1.6, dash=None, marker="arrow"):
    d = f' stroke-dasharray="{dash}"' if dash else ""
    return (f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{color}" '
            f'stroke-width="{sw}"{d} marker-end="url(#{marker})"/>')


def badge(x, y, s, *, fill, tone=TEXT, size=11, padx=7, h=18):
    w = len(s) * (size * 0.62) + padx * 2
    return (rect(x, y - h + 4, w, h, fill=fill, stroke="none", rx=4)
            + text(x + padx, y, s, size=size, fill=tone))


def layer(y, h, title, subtitle, color):
    """一个横向分层容器：左侧竖色条 + 标题 + 副标题。"""
    out = [rect(40, y, W - 80, h, fill=PANEL, stroke=BORDER)]
    out.append(rect(40, y, 5, h, fill=color, stroke="none", rx=2))
    out.append(text(60, y + 26, title, size=15, fill=color, weight="700"))
    out.append(text(60, y + 46, subtitle, size=11, fill=MUTED))
    return "".join(out)


def box(x, y, w, h, lines, *, color=BORDER, fill=PANEL_ALT, size=12, sub_size=10.5,
        title_fill=TEXT, sub_fill=MUTED, tag=None):
    """标准节点：第一行标题（加粗），其余行为次要说明。"""
    out = [rect(x, y, w, h, fill=fill, stroke=color, rx=6)]
    out.append(text(x + 12, y + 22, lines[0], size=size, fill=title_fill, weight="700"))
    for i, line in enumerate(lines[1:]):
        out.append(text(x + 12, y + 22 + 17 * (i + 1), line, size=sub_size, fill=sub_fill))
    if tag:
        out.append(badge(x + w - 12 - (len(tag) * 7 + 14), y + 8, tag,
                         fill=color + "22", tone=color, size=10))
    return "".join(out)


def build() -> str:
    p = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" '
         f'viewBox="0 0 {W} {H}" font-family="{FONT}">']
    p.append(f'<rect width="{W}" height="{H}" fill="{BG}"/>')
    p.append('<defs>')
    for name, color in (("arrow", BORDER), ("arrowA", ACCENT), ("arrowR", RED), ("arrowB", BLUE)):
        p.append(f'<marker id="{name}" viewBox="0 0 10 10" refX="9" refY="5" '
                 f'markerWidth="7" markerHeight="7" orient="auto-start-reverse">'
                 f'<path d="M 0 0 L 10 5 L 0 10 z" fill="{color}"/></marker>')
    p.append('</defs>')

    # ── 标题 ───────────────────────────────────────────────
    p.append(text(40, 44, "webnovel-writer · 架构总览", size=26, weight="700"))
    p.append(text(40, 70, "v4.2.0 · 事件溯源为唯一事实源 · 五路投影为派生物 · 三层写保护 · 技术/语义分离的门禁",
                  size=12.5, fill=MUTED))
    p.append(text(W - 40, 44, "2888 后端用例 · 155 前端用例", size=12, fill=MUTED, anchor="end"))
    p.append(text(W - 40, 64, "78 模块 · 44 CLI · 16 skills · 6 agents · 12 页面", size=12,
                  fill=MUTED, anchor="end"))

    # ── L0 宿主层 ─────────────────────────────────────────
    y0 = 92
    p.append(layer(y0, 118, "① 宿主 · OpenCode 2", "作者只在这一层活动；V1 已明确不支持", BLUE))
    bw, gap = 340, 12
    x = 60
    p.append(box(x, y0 + 50, bw, 64, ["16 skills", "写 / 批写 / 审 / 删 / 改 / 导出 / 发布…"], color=BLUE))
    x += bw + gap
    p.append(box(x, y0 + 50, bw, 64, ["6 agents", "context · observer · writer", "data · reviewer · deconstruction"], color=BLUE))
    x += bw + gap
    p.append(box(x, y0 + 50, bw, 64, ["7 斜杠命令", "shell 块在提交前注入 CLI 输出（只读）"], color=BLUE))
    x += bw + gap
    p.append(box(x, y0 + 50, bw, 64, ["1 插件 write-guard", "execute.before 运行时拦截 SSOT 写"], color=RED))

    # ── L1 权限 ───────────────────────────────────────────
    y1 = 222
    p.append(layer(y1, 74, "② 写保护（三层互补）", "不依赖单一机制：权限判定 → 子 agent 规则集 → 运行时兜底", RED))
    x = 60
    p.append(box(x, y1 + 34, 372, 28, ["① 顶层 permissions · 7 条 edit deny"], color=RED, size=11.5))
    p.append(box(x + 388, y1 + 34, 372, 28, ["② agent permissions · deny-all 后逐条放行"], color=RED, size=11.5))
    p.append(box(x + 776, y1 + 34, 372, 28, ["③ write-guard.js · 运行时抛错"], color=RED, size=11.5))

    # ── L2 执行层：六层流水线 ──────────────────────────────
    y2 = 308
    p.append(layer(y2, 206, "③ 六层流水线 · data_modules/ 78 模块", "层间产物全部落盘：runtime/chapter-NNN.{context,trace}.json", ACCENT))
    cols = [
        ("① Knowledge", ["references/ 24 文件", "BM25 reference_search"], 24),
        ("② Reasoning", ["genres/ 6 题材", "ranker · weights"], 24),
        ("③ Contract", ["MASTER_SETTING.json", "story_system_engine", "override 版本化"], 24),
        ("④ Context", ["context_manager 1106 行", "_build_pack()", "+ memory orchestrator"], 24),
        ("⑤ Commit", ["review_schema 525", "chapter_commit 487", "canon_locks 238"], 24),
        ("⑥ Projection", ["5 个 writer", "state·index·summary", "memory·vector"], 24),
    ]
    cw, cgap = 236, 14
    x = 60
    for i, (title, lines, _) in enumerate(cols):
        ch = 96
        p.append(box(x, y2 + 58, cw, ch, [title] + lines, color=ACCENT))
        p.append(text(x + cw / 2, y2 + 58 + ch + 20, f"L{i + 1}", size=11, fill=MUTED, anchor="middle"))
        if i < len(cols) - 1:
            p.append(arrow(x + cw + 2, y2 + 58 + ch / 2, x + cw + cgap - 2, y2 + 58 + ch / 2,
                           color=ACCENT, marker="arrowA"))
        x += cw + cgap

    # ── L3 提交链细节（横向展开）────────────────────────────
    y3 = 522
    p.append(layer(y3, 168, "④ 一次提交的判定链", "只有技术故障拒章；语义问题降级为 review_flags（triage: null 待仲裁）", AMBER))
    steps = [
        ("草稿", "占位符扫描\n章纲节点覆盖"),
        ("审查 ×6", "6 维度并行\nCED 三口径"),
        ("canon lock", "允许值集合比对\n冲突 → rejected"),
        ("build_commit", "技术故障才拒\n语义 → flags"),
        ("路由", "required_writers\n(s)"),
        ("5 路投影", "state·index·summary\nmemory·vector"),
    ]
    sw_, sgap = 240, 14
    x = 60
    for i, (t, sub) in enumerate(steps):
        p.append(box(x, y3 + 56, sw_, 66, [t] + sub.split("\n"), color=AMBER))
        if i < len(steps) - 1:
            p.append(arrow(x + sw_ + 2, y3 + 56 + 33, x + sw_ + sgap - 2, y3 + 56 + 33,
                           color=AMBER, marker="arrow"))
        x += sw_ + sgap
    p.append(text(60, y3 + 146, "技术故障 = 章纲节点缺失 · 实体消歧未决 · 审查输出不可解析 · 违背 canon lock",
                  size=11.5, fill=MUTED))

    # ── L4 SSOT ───────────────────────────────────────────
    y4 = 698
    p.append(layer(y4, 190, "⑤ 事件溯源（SSOT）", "publish_event() 是唯一写入口；rebuild 会擦除未登记的新顶层字段", PURPLE))
    # 左：事件源
    p.append(box(60, y4 + 60, 300, 106,
                 ["StoryEvent（10 种）", "character_state_changed · relationship_changed",
                  "world_rule_revealed/broken · power_breakthrough",
                  "artifact_obtained · promise_created/paid_off",
                  "open_loop_created/closed"], color=PURPLE, size=12))
    # 中：日志
    p.append(box(392, y4 + 60, 260, 106,
                 ["事件日志", ".story-system/events/*.event.json",
                  "SQLite story_events 表",
                  "commits/chapter_NNN.commit.json",
                  "＋ chapter_committed"], color=PURPLE))
    # 右：派生
    p.append(box(684, y4 + 60, 300, 106,
                 ["ssot_enforcer 967 行", "verify_consistency() 检漂移",
                  "rebuild_state_json() 确定性回放",
                  "_NON_EVENT_FIELDS（10）白名单",
                  "_SPECIAL_MERGE_FIELDS 专用合并"], color=PURPLE))
    # 最右：产物
    p.append(box(1016, y4 + 60, 564, 106,
                 ["投影产物（每本书独立）",
                  "state.json 53 KB · index.db 917 KB · vectors.db 10.7 MB",
                  "memory_scratchpad.json 241 KB · projection_log.jsonl",
                  "story/*.md 5 份人读投影 · runtime/*.context.json 调试快照",
                  "canon_locks.json 刻意放在这里（不进 state.json）"], color=PURPLE))
    p.append(arrow(362, y4 + 113, 388, y4 + 113, color=PURPLE, marker="arrowB"))
    p.append(arrow(654, y4 + 113, 680, y4 + 113, color=PURPLE, marker="arrowB"))
    p.append(arrow(986, y4 + 113, 1012, y4 + 113, color=PURPLE, marker="arrowB"))

    # ── L5 入口 ───────────────────────────────────────────
    y5 = 904
    p.append(layer(y5, 120, "⑥ 三条入口 · 同一套实现", "CLI 与面板共用同一函数，避免「两边算得不一样」", BLUE))
    entries = [
        ("宿主内", "16 skills + 6 agents", "→ python .opencode/scripts/webnovel.py"),
        ("终端 / CI", "44 顶层命令 · 7 斜杠命令", "→ 同一个 argparse 入口"),
        ("浏览器", "FastAPI app.py 2311 行", "→ 12 页面 React + ECharts"),
    ]
    ew, egap = 500, 14
    x = 60
    for t, s1, s2 in entries:
        p.append(box(x, y5 + 56, ew, 46, [t, f"{s1}  {s2}"], color=BLUE))
        x += ew + egap

    # ── 页脚 ──────────────────────────────────────────────
    p.append(text(40, H - 16, "数据来源：本仓库 v4.2.0 实测（模块行数、用例数、真书 58 章数据量）。"
                              "与 CLAUDE.md 不一致处以代码为准，见 docs/ARCHITECTURE.md §7。",
                  size=10.5, fill=MUTED))
    p.append("</svg>")
    return "".join(p)


if __name__ == "__main__":
    out = Path(__file__).resolve().parents[2] / "docs" / "architecture-overview.svg"
    out.write_text(build(), encoding="utf-8")
    print(f"written: {out}  ({out.stat().st_size} bytes)")

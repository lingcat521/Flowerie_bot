#!/usr/bin/env python3
"""生成 Flowerie_bot 全量模块依赖图（SVG）。

节点 = src/ 下每个 Python 模块（不含 __init__.py 展示，但计入统计）
边   = AST import 关系（含函数内 import、相对导入归一）
产物 = flowerie-architecture-full.svg
用法 = python3 tools/gen_full_graph.py [仓库根] [-o 输出目录]
"""
from __future__ import annotations

import argparse
import ast
import collections
import html
import os
import re

ORDER = [
    ("entry",    "入口 · 组合根",         "#e11d74"),
    ("adapters", "适配器 · 协议接入",     "#0284c7"),
    ("core",     "核心 · 运行时/路由",    "#7c3aed"),
    ("services", "服务 · 业务能力",       "#059669"),
    ("data",     "数据 · 配置/模型/持久化", "#d97706"),
    ("ext",      "扩展 · 插件/SDK/传输",  "#64748b"),
    ("other",    "其他 · 未分类",         "#6b7280"),
]
LAYER_IDX = {k: i for i, (k, *_) in enumerate(ORDER)}
# 与 tools/gen_architecture.py 保持同一套层归属；未登记的 src 模块归 other 并全量渲染
LAYER_PREFIXES = {
    "src.adapters": "adapters",
    "src.core": "core", "src.runtime": "core", "src.identity": "core",
    "src.services": "services", "src.business": "services",
    "src.repositories": "data", "src.config_store": "data", "src.migration": "data",
    "src.plugins": "ext", "src.transport": "ext", "src.sdk": "ext", "src.utils": "ext",
}
LAYER_EXACT = {
    "main": "entry",
    "src": "data", "src.__init__": "data", "src.config": "data", "src.models": "data",
}
_SORTED_PREFIXES = sorted(LAYER_PREFIXES, key=len, reverse=True)


def layer_of(m):
    if m in LAYER_EXACT:
        return LAYER_EXACT[m]
    for prefix in _SORTED_PREFIXES:
        if m.startswith(prefix + "."):
            return LAYER_PREFIXES[prefix]
    if m == "src" or m.startswith("src."):
        return "other"
    return None

def scan(root):
    mods, edges = {}, set()
    files = []
    for b, d, f in os.walk(os.path.join(root, "src")):
        d[:] = [x for x in d if x != "__pycache__"]
        files += [os.path.join(b, x) for x in f if x.endswith(".py")]
    if os.path.exists(os.path.join(root, "main.py")):
        files.append(os.path.join(root, "main.py"))
    for p in files:
        rel = os.path.relpath(p, root).replace(os.sep, "/")
        m = rel[:-3].replace("/", ".")
        try:
            src = open(p, encoding="utf-8").read()
            tree = ast.parse(src)
        except (SyntaxError, UnicodeDecodeError):
            continue
        syms = 0
        for n in tree.body:
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                syms += 1
            elif isinstance(n, ast.ClassDef):
                syms += 1 + sum(1 for x in n.body if isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef)))
        mods[m] = {"file": rel, "lines": src.count("\n") + 1, "syms": syms, "imports": set()}
        pkg = m.rsplit(".", 1)[0] if "." in m else ""
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                for a in n.names:
                    mods[m]["imports"].add(a.name)
            elif isinstance(n, ast.ImportFrom):
                if n.level:
                    parts = pkg.split(".")
                    ups = n.level - 1
                    base = ".".join(parts[: len(parts) - ups]) if ups < len(parts) else ""
                    tgt = (base + "." + n.module) if n.module else base
                else:
                    tgt = n.module or ""
                if tgt:
                    mods[m]["imports"].add(tgt)
                    for a in n.names:
                        mods[m]["imports"].add(tgt + "." + a.name)
    known = set(mods)
    for m, d in mods.items():
        for t in d["imports"]:
            parts = t.split(".")
            for i in range(len(parts), 0, -1):
                c = ".".join(parts[:i])
                if c in known and c != m:
                    edges.add((m, c))
                    break
    return mods, edges

def short(m):
    p = m.split(".")
    if p and p[0] == "src":
        p = p[1:]
    if len(p) >= 2 and p[0] in ("adapters", "core", "services", "repositories"):
        return ".".join(p[1:])
    return ".".join([x for x in p if x != "__init__"] or p)

def build(mods, edges, version):
    lay = collections.defaultdict(list)
    for m in mods:
        L = layer_of(m)
        lay[L or "other"].append(m)
    active = [item for item in ORDER if lay.get(item[0])]
    indeg = collections.Counter(t for _, t in edges)
    outdeg = collections.Counter(s for s, _ in edges)
    BOXW, BOXH, GAPX, GAPY, COLS = 172, 42, 10, 9, 8
    PADL, W = 46, 1600
    y = 130
    pos, bands = {}, []
    for key, title, color in active:
        ms = [m for m in sorted(lay.get(key, [])) if not m.endswith(".__init__")]
        if not ms:
            continue
        rows = (len(ms) + COLS - 1) // COLS
        bh = rows * (BOXH + GAPY) - GAPY + 40
        bands.append((key, title, color, y, bh, len(lay.get(key, []))))
        for i, m in enumerate(ms):
            r, c = divmod(i, COLS)
            pos[m] = (PADL + 40 + c * (BOXW + GAPX), y + 28 + r * (BOXH + GAPY))
        y += bh + 18
    H = y + 44
    def esc(s): return html.escape(str(s))
    o = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" font-family="Noto Sans CJK SC, Segoe UI, sans-serif">',
         f'<rect width="{W}" height="{H}" fill="#f7f9fc"/>',
         f'<text x="{PADL}" y="52" fill="#0f172a" font-size="30" font-weight="700">Flowerie_bot 花璃 · 全量模块依赖图</text>',
         f'<text x="{PADL}" y="78" fill="#475569" font-size="13.5">{len(mods)} 个模块 / {len(edges)} 条 import 依赖 / {sum(d["syms"] for d in mods.values())} 个顶层符号 · {version}</text>',
         f'<text x="{PADL}" y="98" fill="#94a3b8" font-size="12">节点=src 下每个 Python 模块与 main（__init__ 不单独成节点但计入模块数）· 线=跨层 import 方向（同层 import 见分层图的矩阵）· 放大查看 · 由 tools/gen_full_graph.py 生成</text>']
    # 层带（压在底下）
    for _key, title, color, by, bh, _nc in bands:
        o.append(f'<rect x="{PADL}" y="{by}" width="{W-2*PADL}" height="{bh}" rx="12" fill="{color}" opacity="0.055"/>')
        o.append(f'<rect x="{PADL}" y="{by}" width="3" height="{bh}" rx="1.5" fill="{color}" opacity="0.9"/>')
        o.append(f'<text x="{PADL+12}" y="{by+18}" fill="{color}" font-size="13.5" font-weight="700">{esc(title)}</text>')
    # 边
    for a, b in edges:
        if a not in pos or b not in pos:
            continue
        x1, y1 = pos[a][0] + BOXW / 2, pos[a][1] + BOXH / 2
        x2, y2 = pos[b][0] + BOXW / 2, pos[b][1] + BOXH / 2
        # 同层 import 太密（281 条），留给分层图的矩阵表达
        if layer_of(a) == layer_of(b):
            continue
        d = abs(LAYER_IDX.get(layer_of(a), len(ORDER) - 1) - LAYER_IDX.get(layer_of(b), len(ORDER) - 1))
        op = 0.40 if d == 1 else (0.20 if d == 2 else 0.10)
        wd = 1.1 if d == 1 else 0.85
        o.append(f'<path d="M{x1:.0f},{y1:.0f} L{x2:.0f},{y2:.0f}" stroke="#334155" stroke-width="{wd}" opacity="{op}"/>')
    # 节点
    for _key, _title, color in active:
        for m, (x, yy) in pos.items():
            if layer_of(m) != key:
                continue
            o.append(f'<rect x="{x}" y="{yy}" width="{BOXW}" height="{BOXH}" rx="7" fill="#ffffff" stroke="{color}" stroke-width="1.2"/>')
            o.append(f'<rect x="{x}" y="{yy}" width="4.5" height="{BOXH}" rx="2" fill="{color}" opacity="0.85"/>')
            o.append(f'<text x="{x+11}" y="{yy+17}" fill="#111827" font-size="11.5" font-weight="600">{esc(short(m)[:24])}</text>')
            o.append(f'<text x="{x+11}" y="{yy+31}" fill="#7c8798" font-size="9.5">{mods[m]["lines"]}L · {mods[m]["syms"]}sym · 入{indeg.get(m,0)} 出{outdeg.get(m,0)}</text>')
    o.append("</svg>")
    return "\n".join(o)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("root", nargs="?", default=".")
    ap.add_argument("-o", "--out", default=None)
    a = ap.parse_args()
    root = os.path.abspath(a.root)
    out = os.path.abspath(a.out or root)
    mods, edges = scan(root)
    try:
        v = "v" + re.search(r'^version\s*=\s*"([^"]+)"', open(os.path.join(root, "pyproject.toml"), encoding="utf-8").read(), re.M).group(1)
    except Exception:
        v = "v?"
    open(os.path.join(out, "flowerie-architecture-full.svg"), "w", encoding="utf-8").write(build(mods, edges, v))
    print(f"{len(mods)} 模块 / {len(edges)} 依赖 · {v}")

if __name__ == "__main__":
    main()

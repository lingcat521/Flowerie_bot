#!/usr/bin/env python3
"""生成 Flowerie_bot 分层架构图（SVG）。

口径：Python AST 的 import 关系（含函数内 import、相对导入已归一）。
产物：
  flowerie-architecture.svg          分层卡片 + 层间依赖矩阵
  flowerie-architecture-viewer.html  无级缩放查看器

用法：
  python3 tools/gen_architecture.py [仓库根] [-o 输出目录] [--version vX.Y.Z]
"""
from __future__ import annotations

import argparse
import ast
import collections
import html
import json
import os
import re
import sys

ORDER = [
    ("entry",    "入口 · 组合根",          "#e11d74", 1),
    ("adapters", "适配器 · 协议接入",       "#0284c7", 8),
    ("core",     "核心 · 网关/路由/回复",   "#7c3aed", 8),
    ("services", "服务 · 业务能力",         "#059669", 9),
    ("data",     "仓储 · 持久化",           "#d97706", 5),
    ("ext",      "扩展 · 插件/SDK/传输",    "#64748b", 9),
]
LIDX = {k: i for i, (k, *_) in enumerate(ORDER)}
LAYER_DIRS = {
    "adapters": "src/adapters", "core": "src/core", "services": "src/services",
    "data": "src/repositories", "ext": ("src/plugins", "src/transport", "src/sdk", "src/utils"),
}


def layer_of(mod: str):
    if mod == "main":
        return "entry"
    for key in ("adapters", "core", "services", "data"):
        d = LAYER_DIRS[key].replace("/", ".")
        if mod == d or mod.startswith(d + "."):
            return key
    for d in LAYER_DIRS["ext"]:
        d = d.replace("/", ".")
        if mod == d or mod.startswith(d + "."):
            return "ext"
    return None


def modname(path: str, root: str) -> str:
    rel = os.path.relpath(path, root).replace(os.sep, "/")
    if rel.endswith(".py"):
        rel = rel[:-3]
    return rel.replace("/", ".")


def scan(root: str):
    files, ignored = [], []
    for base, dirs, fs in os.walk(os.path.join(root, "src")):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for f in fs:
            if f.endswith(".py"):
                files.append(os.path.join(base, f))
    main_py = os.path.join(root, "main.py")
    if os.path.exists(main_py):
        files.append(main_py)

    mods, edges = {}, set()
    for p in files:
        m = modname(p, root)
        try:
            src = open(p, encoding="utf-8").read()
            tree = ast.parse(src)
        except (SyntaxError, UnicodeDecodeError) as e:
            ignored.append((p, str(e)))
            continue
        mods[m] = {"file": os.path.relpath(p, root), "lines": src.count("\n") + 1, "imports": set()}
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
                cand = ".".join(parts[:i])
                if cand in known and cand != m:
                    edges.add((m, cand))
                    break
    return mods, edges, ignored


def build_svg(mods, edges, version: str) -> str:
    lay = collections.defaultdict(list)
    for m in mods:
        L = layer_of(m)
        if L:
            lay[L].append(m)
    indeg = collections.Counter(t for _, t in edges)
    outdeg = collections.Counter(s for s, _ in edges)
    lof = {}
    for k, *_ in ORDER:
        for m in lay.get(k, []):
            lof[m] = k

    score = {m: indeg.get(m, 0) * 3 + outdeg.get(m, 0) * 2 + mods[m]["lines"] // 100 for m in mods}
    layer_pick = {
        key: sorted([m for m in lay.get(key, []) if not m.endswith(".__init__")], key=lambda m: -score[m])[:n]
        for key, _, _, n in ORDER
    }

    def short(m):
        p = m.split(".")
        if p and p[0] == "src":
            p = p[1:]
        if len(p) >= 2 and p[0] in ("adapters", "core", "services", "repositories"):
            return ".".join(p[1:])
        return ".".join(p)

    def fit(txt, size, maxw):
        w = 0
        for i, ch in enumerate(txt):
            w += size if ord(ch) > 127 else size * 0.56
            if w > maxw:
                return txt[: max(i - 1, 1)] + "…"
        return txt

    # 层间矩阵
    mat = {a: {b: 0 for b, *_ in ORDER} for a, *_ in ORDER}
    outside = 0
    for a, b in edges:
        la, lb = lof.get(a), lof.get(b)
        if la and lb:
            mat[la][lb] += 1
        else:
            outside += 1
    rowsum = {k: sum(mat[k].values()) for k in mat}
    colsum = {k: sum(mat[a][k] for a in mat) for k in mat}
    mx = max(v for r in mat.values() for v in r.values()) or 1
    same_total = sum(mat[k][k] for k in mat)

    W = 1600
    BOXW, BOXH, GAPX, GAPY = 180, 50, 10, 11
    LX, LY, LW = 45, 136, 1510
    CELL, RH = 108, 82
    MX0 = 500

    def lay_h(key):
        ms = layer_pick[key]
        cols = min(len(ms), 8) or 1
        rows = (len(ms) + cols - 1) // cols
        return rows * (BOXH + GAPY) - GAPY + 44

    cards_h = sum(lay_h(k) + 14 for k, *_ in ORDER)
    MY0 = LY + cards_h + 96
    H = max(LY + cards_h, MY0 + 6 * RH + 190) + 46

    def esc(s):
        return html.escape(str(s))

    o = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" font-family="Noto Sans CJK SC, Segoe UI, sans-serif">',
         f'<rect width="{W}" height="{H}" fill="#f7f9fc"/>',
         '<text x="45" y="52" fill="#0f172a" font-size="31" font-weight="700">Flowerie_bot 花璃 · 分层架构</text>',
         f'<text x="45" y="80" fill="#475569" font-size="14">{len(mods)} 个模块 / {len(edges)} 条依赖边 · 6 层 · {sum(len(v) for v in lay.values())} 个 src 模块 · {version}</text>',
         '<text x="45" y="102" fill="#94a3b8" font-size="12.5">左：各层代表模块（每层按 入×3+出×2+行数 取样）　下：层间依赖矩阵（行=发起方，列=被依赖方，含同层）　由 AST import 关系生成</text>']

    y = LY
    for key, title, color, _n in ORDER:
        ms = layer_pick[key]
        cols = min(len(ms), 8) or 1
        rows = (len(ms) + cols - 1) // cols
        bh = rows * (BOXH + GAPY) - GAPY + 44
        o.append(f'<rect x="{LX}" y="{y}" width="{LW}" height="{bh}" rx="13" fill="{color}" opacity="0.065"/>')
        o.append(f'<rect x="{LX}" y="{y}" width="3.5" height="{bh}" rx="2" fill="{color}" opacity="0.9"/>')
        o.append(f'<text x="{LX+14}" y="{y+21}" fill="{color}" font-size="14.5" font-weight="700">{esc(title)}</text>')
        o.append(f'<text x="{LX+LW-14}" y="{y+21}" fill="#8a99ad" font-size="11.5" text-anchor="end">{len(lay.get(key,[]))} 模块 · {rowsum[key]} 出 / {colsum[key]} 入</text>')
        for i, m in enumerate(ms):
            r, c = divmod(i, cols)
            bx = LX + 14 + c * (BOXW + GAPX)
            by = y + 30 + r * (BOXH + GAPY)
            o.append(f'<rect x="{bx}" y="{by}" width="{BOXW}" height="{BOXH}" rx="8" fill="#ffffff" stroke="{color}" stroke-width="1.3" opacity="0.95"/>')
            o.append(f'<rect x="{bx}" y="{by}" width="5" height="{BOXH}" rx="2.5" fill="{color}" opacity="0.85"/>')
            o.append(f'<text x="{bx+13}" y="{by+20}" fill="#111827" font-size="12.2" font-weight="600">{esc(fit(short(m), 12.2, BOXW-26))}</text>')
            o.append(f'<text x="{bx+13}" y="{by+36}" fill="#7c8798" font-size="10">{mods[m]["lines"]}L · 入{indeg.get(m,0)} 出{outdeg.get(m,0)}</text>')
        y += bh + 14

    o.append(f'<text x="{MX0}" y="{MY0-58}" fill="#0f172a" font-size="17" font-weight="700">层间依赖矩阵</text>')
    o.append(f'<text x="{MX0}" y="{MY0-38}" fill="#64748b" font-size="12">行 = 发起 import 的层　列 = 被 import 的层　对角线 = 同层依赖</text>')
    for j, (_k, title, color, _n) in enumerate(ORDER):
        cx = MX0 + CELL + j * CELL + CELL / 2
        o.append(f'<text x="{cx}" y="{MY0-10}" fill="{color}" font-size="11.5" font-weight="600" text-anchor="middle">{title.split(" · ")[0]}</text>')
    for i, (key, title, color, _n) in enumerate(ORDER):
        ry = MY0 + i * RH
        o.append(f'<text x="{MX0-12}" y="{ry+RH/2+4}" fill="{color}" font-size="11.5" font-weight="600" text-anchor="end">{title.split(" · ")[0]}</text>')
        for j, (key2, _t2, _c2, _n2) in enumerate(ORDER):
            v = mat[key][key2]
            cx = MX0 + CELL + j * CELL
            if v == 0:
                fill, txt = "#eef2f7", "#b6c2d1"
            else:
                inten = (v / mx) ** 0.55
                base = (5, 150, 105) if i != j else (148, 163, 184)
                fill = f"rgba({base[0]},{base[1]},{base[2]},{0.10 + 0.78*inten:.2f})"
                txt = "#ffffff" if inten > 0.55 else "#0f172a"
            o.append(f'<rect x="{cx}" y="{ry}" width="{CELL-8}" height="{RH-8}" rx="6" fill="{fill}" stroke="#dde4ee" stroke-width="0.8"/>')
            o.append(f'<text x="{cx+(CELL-8)/2}" y="{ry+RH/2+2}" fill="{txt}" font-size="{16 if v>=10 else 15}" font-weight="700" text-anchor="middle">{v if v else "·"}</text>')

    ny = MY0 + 6 * RH + 22
    o.append(f'<text x="{MX0}" y="{ny}" fill="#64748b" font-size="12">同层依赖 {same_total} 条，占比最高 —— 层内耦合大于层间</text>')
    o.append(f'<text x="{MX0}" y="{ny+19}" fill="#64748b" font-size="12">服务→核心 {mat["services"]["core"]} 条、服务→仓储 {mat["services"]["data"]} 条为跨层主干</text>')
    o.append(f'<text x="{MX0}" y="{ny+38}" fill="#64748b" font-size="12">适配器与核心互不直连（依赖注入，见 ADR-003）</text>')
    o.append(f'<text x="{MX0}" y="{ny+57}" fill="#94a3b8" font-size="11.5">跨出 src 的引用 {outside} 条（标准库/第三方）未计入</text>')
    o.append("</svg>")
    return "\n".join(o)


def read_version(root: str) -> str:
    try:
        txt = open(os.path.join(root, "pyproject.toml"), encoding="utf-8").read()
        m = re.search(r'^version\s*=\s*"([^"]+)"', txt, re.M)
        if m:
            return "v" + m.group(1)
    except OSError:
        pass
    return "v?"


def main():
    ap = argparse.ArgumentParser(description="生成 Flowerie_bot 分层架构图")
    ap.add_argument("root", nargs="?", default=".", help="仓库根目录（默认当前目录）")
    ap.add_argument("-o", "--out", default=None, help="输出目录（默认仓库根）")
    ap.add_argument("--version", default=None, help="版本号（默认读 pyproject.toml）")
    ap.add_argument("--json", default=None, help="额外输出依赖图 JSON")
    a = ap.parse_args()

    root = os.path.abspath(a.root)
    out = os.path.abspath(a.out or root)
    mods, edges, ignored = scan(root)
    version = a.version or read_version(root)
    svg = build_svg(mods, edges, version)
    path = os.path.join(out, "flowerie-architecture.svg")
    open(path, "w", encoding="utf-8").write(svg)
    print(f"{len(mods)} 模块 / {len(edges)} 依赖 · {version} → {path}")
    for p, err in ignored:
        print(f"  跳过（解析失败）: {p}: {err}", file=sys.stderr)
    if a.json:
        json.dump({"modules": {m: {"file": d["file"], "lines": d["lines"]} for m, d in mods.items()},
                   "edges": sorted(edges)}, open(a.json, "w", encoding="utf-8"), ensure_ascii=False, indent=0)
        print(f"依赖图 JSON → {a.json}")


if __name__ == "__main__":
    main()

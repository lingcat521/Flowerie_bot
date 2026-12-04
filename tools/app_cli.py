#!/usr/bin/env python3
"""flowerie app —— 插件应用作者工具（3.0.0.txt §6.5「开发工具建议先做三条命令」）。

    python tools/app_cli.py check ./group-journal
    python tools/app_cli.py test  ./group-journal [--cases cases.json]
    python tools/app_cli.py pack  ./group-journal [--out group-journal.zip]

入口脚本，**无 side-effect import**：本模块只导入标准库；src/ 的实现模块在各子命令
处理函数内延迟导入。输出中文；--json 输出机器可读报告；--color always|never|auto
（auto = 仅 tty 加色）。
"""
import argparse
import json
import os
import sys

# ===================== 颜色（可选） =====================

_RESET = "\x1b[0m"
_COLORS = {"red": "\x1b[31m", "green": "\x1b[32m", "yellow": "\x1b[33m",
           "cyan": "\x1b[36m", "gray": "\x1b[90m"}


class Painter:
    """按 --color 策略给文本上色；never/非 tty 时原样返回。"""

    def __init__(self, mode: str, stream) -> None:
        if mode == "auto":
            self.enabled = bool(getattr(stream, "isatty", lambda: False)())
        else:
            self.enabled = mode == "always"

    def __call__(self, text: str, color: str) -> str:
        if not self.enabled or color not in _COLORS:
            return text
        return "%s%s%s" % (_COLORS[color], text, _RESET)


# ===================== 路径 =====================

def _ensure_src_path() -> str:
    """把仓库根放进 sys.path（脚本位于 tools/，根是其父目录）。"""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if root not in sys.path:
        sys.path.insert(0, root)
    return root


def _print_json(obj) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, indent=2) + "\n")


# ===================== 子命令 =====================

def cmd_check(args: argparse.Namespace) -> int:
    _ensure_src_path()
    from src.plugins.app_check import SEV_ERROR, SEV_FATAL, SEV_WARNING, check_app

    report = check_app(args.app_dir)
    if args.json:
        _print_json(report.to_dict())
        return report.exit_code
    paint = Painter(args.color, sys.stdout)
    issues = report.issues
    print("flowerie app check —— %s @ %s（evidence: %s）"
          % (paint(report.app_id or "?", "cyan"), paint(report.version or "?", "cyan"),
             report.evidence))
    if not issues:
        print(paint("✓ 通过：没有发现问题（%d 个组件）" % len(report.components), "green"))
    else:
        by_kind: dict = {}
        for issue in issues:
            by_kind.setdefault(issue.kind, []).append(issue)
        print(paint("✗ 发现 %d 个问题（%d 个组件被检查）：" % (len(issues), len(report.components)),
                    "red"))
        for issue in issues:
            where = " · ".join(p for p in (issue.component, issue.method, issue.field) if p)
            sev_color = {"fatal": "red", "error": "red", "warning": "yellow"}.get(issue.severity, "yellow")
            print("  %s [%s] %s —— %s"
                  % (paint(issue.severity, sev_color), issue.kind, paint(where, "cyan"),
                     issue.message))
        sev_counts = {s: sum(1 for i in issues if i.severity == s)
                      for s in (SEV_FATAL, SEV_ERROR, SEV_WARNING) if any(i.severity == s for i in issues)}
        print(paint("汇总: %s" % " ".join("%s=%d" % kv for kv in sev_counts.items()), "gray"))
    return report.exit_code


def cmd_test(args: argparse.Namespace) -> int:
    _ensure_src_path()
    from src.plugins.app_test import test_app

    report = test_app(args.app_dir, cases_path=args.cases)
    if args.json:
        _print_json(report.to_dict())
        return report.exit_code
    paint = Painter(args.color, sys.stdout)
    counts = report.counts()
    print("flowerie app test —— %s（%d 个用例，%d 个组件进程）"
          % (paint(report.app_id or "?", "cyan"), len(report.cases), len(report.components)))
    for status in report.components:
        flag = paint("✓", "green") if status.handshake_ok else paint("✗ 握手失败", "red")
        print("  组件 %-12s %s" % (status.component, flag))
        if status.handshake_error:
            print("      %s" % status.handshake_error)
    outcome_color = {"pass": "green", "handshake_failure": "red", "permission_denied": "yellow",
                     "wrong_result": "red", "error": "red"}
    for case in report.cases:
        mark = paint("✓", "green") if case.passed else paint("✗", "red")
        print("  %s %-28s [%s] %s" % (mark, case.name, case.kind,
                                      paint(case.outcome, outcome_color.get(case.outcome, "red"))))
        if case.message:
            print("      %s" % case.message)
    print("汇总: %s" % " ".join("%s=%d" % kv for kv in counts.items()))
    return report.exit_code


def cmd_pack(args: argparse.Namespace) -> int:
    _ensure_src_path()
    from src.plugins.app_pack import pack_app

    report = pack_app(args.app_dir, out_zip=args.out)
    if args.json:
        _print_json(report.to_dict())
        return report.exit_code
    paint = Painter(args.color, sys.stdout)
    print("flowerie app pack —— %s" % paint(report.app_id or "?", "cyan"))
    if not report.ok:
        print(paint("✗ 拒绝打包（%d 个阻断问题）：" % len(report.refused), "red"))
        for item in report.refused:
            where = " · ".join(p for p in (item.get("component"), item.get("field")) if p)
            print("  [%s] %s —— %s" % (item.get("kind"), paint(where, "cyan"), item.get("message")))
        return report.exit_code
    print(paint("✓ 已生成 %s（%d 个文件，%d 字节）" % (report.zip_path, report.file_count,
                                                    report.total_bytes), "green"))
    for arcname in report.files:
        if arcname.endswith("manifest.json") or arcname.endswith("manifest.checksums.json"):
            print("  %-56s %s" % (arcname, paint(report.checksums.get(arcname, "")[:16], "gray")))
    if report.warnings:
        print(paint("警告 %d 条（不阻断打包）：" % len(report.warnings), "yellow"))
        for item in report.warnings:
            print("  [%s] %s —— %s" % (item.get("kind"), item.get("component"), item.get("message")))
    return report.exit_code


# ===================== 入口 =====================

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="flowerie app",
                                     description="Flowerie 插件应用作者工具（check / test / pack）")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("app_dir", help="应用目录（含 flowerie.app.json 与 components/）")
        p.add_argument("--json", action="store_true", help="输出机器可读的 JSON 报告")
        p.add_argument("--color", choices=("auto", "always", "never"), default="auto",
                       help="彩色输出（auto=仅 tty）")

    p_check = sub.add_parser("check", help="静态检查：缺失依赖/契约不一致/平台产物缺失/未声明权限")
    add_common(p_check)
    p_check.set_defaults(func=cmd_check)

    p_test = sub.add_parser("test", help="用真实插件进程跑约定用例")
    add_common(p_test)
    p_test.add_argument("--cases", default=None, help="用例 JSON 路径（默认 <app_dir>/cases.json）")
    p_test.set_defaults(func=cmd_test)

    p_pack = sub.add_parser("pack", help="生成可离线导入的 ZIP")
    add_common(p_pack)
    p_pack.add_argument("--out", default=None, help="输出 ZIP 路径（默认 <app_id>.zip）")
    p_pack.set_defaults(func=cmd_pack)
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        print("中断", file=sys.stderr)
        return 130
    except Exception as e:  # noqa: BLE001 - CLI 层把实现异常翻成可读错误
        print("flowerie app: %s: %s" % (type(e).__name__, e), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

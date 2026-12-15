#!/usr/bin/env python
"""从 src/config_store/schema.py 生成 docs/3.0/CONFIG_REFERENCE.md（配置库键索引）。

数据源：``BUILTIN_KEYS`` / ``ENV_MANAGED_KEYS``（``_key(...)`` 调用的字面参数）；
分组取自元组内部的 ``# ---- 分组名 ----`` 注释行，与 schema.py 的注释分组一致。

用法::

    python tools/gen_config_reference.py                 # 生成并写回 docs/3.0/CONFIG_REFERENCE.md
    python tools/gen_config_reference.py --check         # 与现有文件比对，有差异返回非零（CI 守卫）
    python tools/gen_config_reference.py --output X.md   # 写到指定路径

可重复执行：纯函数式拼装、按 schema.py 声明顺序输出（不做排序变换），重跑结果逐字节稳定。
默认值的权威性由 tests/test_migration_from_2x.py::test_builtin_registry_covers_all_global_settings_fields
断言守护（注册表默认值与 src/config.py Settings 逐字一致），本脚本只做渲染、不做截断或改写。
"""
from __future__ import annotations

import argparse
import ast
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = REPO_ROOT / "src" / "config_store" / "schema.py"
DEFAULT_OUTPUT = REPO_ROOT / "docs" / "3.0" / "CONFIG_REFERENCE.md"

# schema.py 里以名字引用的常量（_key 的 effective_mode / source 关键字参数）
_NAME_CONSTANTS = {
    "MODE_IMMEDIATE": "immediate",
    "MODE_RECONNECT": "reconnect",
    "MODE_RESTART": "restart",
    "SOURCE_BUILTIN": "builtin",
    "SOURCE_ENV_MANAGED": "env_managed",
}

_MODE_CN = {
    "immediate": "立即生效",
    "reconnect": "需重连本账号",
    "restart": "需重启宿主",
}

_GROUP_COMMENT = re.compile(r"^\s*#\s*-{2,}\s*(.+?)\s*-{2,}\s*$")
_TABLE_HEADER = ("键名", "作用域", "类型", "默认", "生效模式", "说明")


class KeyRow:
    """一个配置键的注册元数据（来自 _key(...) 调用的字面参数）。"""

    def __init__(self, node: ast.Call) -> None:
        args = node.args
        if len(args) != 3:
            raise ValueError(f"_key() 调用参数数不是 3: 行 {node.lineno}")
        if not all(isinstance(a, (ast.Constant, ast.List, ast.Tuple)) for a in args[:2]) \
                or not isinstance(args[2], (ast.Constant, ast.List, ast.Tuple)):
            raise ValueError(f"_key() 调用参数不是字面量: 行 {node.lineno}")
        self.key = ast.literal_eval(args[0])  # noqa: S001 - 字面量，非用户输入
        self.value_type = ast.literal_eval(args[1])  # noqa: S001
        self.default = ast.literal_eval(args[2])  # noqa: S001
        self.inheritable = True
        self.effective_mode = "immediate"
        self.source = "builtin"
        self.description = ""
        for kw in node.keywords:
            if kw.arg is None:
                raise ValueError(f"_key() 不接受 **kwargs: 行 {node.lineno}")
            if kw.arg == "validation":
                self.validation = ast.literal_eval(kw.value)  # noqa: S001 - 字面 dict，非用户输入
                continue
            if isinstance(kw.value, ast.Constant):
                value: object = kw.value.value
            elif isinstance(kw.value, ast.Name):
                value = _NAME_CONSTANTS.get(kw.value.id)
                if value is None:
                    raise ValueError(f"未知常量名 {kw.value.id}: 行 {node.lineno}")
            else:
                raise ValueError(f"_key() 关键字参数不是字面量: 行 {node.lineno}")
            if kw.arg == "inheritable":
                self.inheritable = bool(value)
            elif kw.arg == "effective_mode":
                self.effective_mode = str(value)
            elif kw.arg == "source":
                self.source = str(value)
            elif kw.arg == "description":
                self.description = str(value)
        self.lineno = node.lineno

    @property
    def validation(self) -> dict:
        return getattr(self, "_validation", {"type": self.value_type})

    @validation.setter
    def validation(self, value: dict) -> None:
        self._validation = value

    def scope_cell(self) -> str:
        return "global" + ("（可继承）" if self.inheritable else "（不可继承）")

    def type_cell(self) -> str:
        vtype = self.validation.get("type") or self.value_type
        parts = [vtype]
        if "enum" in self.validation:
            parts.append("（%s）" % "/".join(str(v) if v != "" else "空" for v in self.validation["enum"]))
        elif "min" in self.validation and "max" in self.validation:
            subject = "列表长度" if vtype == "list_int" else "取值"
            parts.append(f"（{subject} {self.validation['min']}~{self.validation['max']}）")
        elif "min" in self.validation:
            parts.append(f"（最小 {self.validation['min']}）")
        if "regex" in self.validation:
            parts.append(f"（正则 {self.validation['regex']}）")
        return "".join(parts)

    def default_cell(self) -> str:
        if self.default is None or self.default == "":
            return "（空）"
        if isinstance(self.default, bool):
            return "true" if self.default else "false"
        if isinstance(self.default, (list, tuple)):
            return "[%s]" % ", ".join(str(v) for v in self.default)
        return str(self.default)

    def mode_cell(self) -> str:
        return f"{self.effective_mode}（{_MODE_CN.get(self.effective_mode, '?')}）"


def _escape(text: object) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def load_sections() -> list[tuple[str, list[KeyRow]]]:
    """解析 schema.py，返回 [(分组名, [KeyRow...])]，顺序与源文件一致。"""
    source = SCHEMA_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(SCHEMA_PATH))
    lines = source.splitlines()
    sections: list[tuple[str, list[KeyRow]]] = []
    for node in tree.body:
        if isinstance(node, ast.AnnAssign):
            assign_target, assign_value = node.target, node.value
        elif isinstance(node, ast.Assign) and len(node.targets) == 1:
            assign_target, assign_value = node.targets[0], node.value
        else:
            continue
        if not (isinstance(assign_target, ast.Name)
                and assign_target.id in ("BUILTIN_KEYS", "ENV_MANAGED_KEYS")
                and isinstance(assign_value, (ast.Tuple, ast.List))):
            continue
        registry_name = assign_target.id
        # 元组内部的 # ---- 分组名 ---- 注释行（含组内行号）
        group_marks: list[tuple[int, str]] = []
        for lineno, line in enumerate(lines, start=1):
            if lineno < node.lineno or lineno > (node.end_lineno or lineno):
                continue
            match = _GROUP_COMMENT.match(line)
            if match:
                group_marks.append((lineno, match.group(1).strip()))
        title = "启动环境管理键（env_managed，面板只读，写拒绝）" if registry_name == "ENV_MANAGED_KEYS" \
            else "全局键（builtin，面板可读写）"
        fallback_group = "未分组" if registry_name == "BUILTIN_KEYS" else None
        rows: list[KeyRow] = []
        key_group: dict[str, KeyRow | None] = {}
        for element in assign_value.elts:
            if registry_name == "BUILTIN_KEYS" and isinstance(element, ast.Constant) and element.value is None:
                continue  # 组间空行占位
            if not isinstance(element, ast.Call):
                raise ValueError(f"{registry_name} 元素不是 _key() 调用: 行 {element.lineno}")
            row = KeyRow(element)
            group: str | None = fallback_group
            for mark_lineno, mark_name in group_marks:
                if mark_lineno < element.lineno:
                    group = mark_name
                else:
                    break
            rows.append(row)
            key_group[row.key] = group
        # 合并到分段结果：同一注册表内保持声明顺序，按分组切分（env_managed 无内部分组时整段直出）
        ordered_groups: dict[str | None, list[KeyRow]] = {}
        for row in rows:
            ordered_groups.setdefault(key_group[row.key], []).append(row)
        sections.append((title, [(g, ordered_groups[g]) for g in ordered_groups]))
    return sections


def render(sections: list[tuple[str, list[tuple[str, list[KeyRow]]]]]) -> str:
    out: list[str] = [
        "# Flowerie 3.0.0 配置库键索引",
        "",
        "> 生成方式：`python tools/gen_config_reference.py` 从 `src/config_store/schema.py` 的",
        "> `BUILTIN_KEYS` / `ENV_MANAGED_KEYS` 全量程序化生成（含中文 description）；schema 加键或改描述后重跑即更新，",
        "> 请勿手改本文件；`--check` 模式用于 CI 漂移守卫。",
        "> **默认值与 `src/config.py` 逐字一致（有自动断言守护：",
        "> `tests/test_migration_from_2x.py::test_builtin_registry_covers_all_global_settings_fields`）**；",
        "> 作用域 / 类型 / 生效模式 / 校验均取自注册表元数据，未做人工改写。",
        "",
        "## 读表说明",
        "",
        "- **作用域**：注册键均为 `global`。软件 / 账号 / 连接类配置（`BOT_QQ`、`QQ_PROTOCOL`、`CLIENT_PROFILE`、",
        "  `NAPCAT_*`、`MILKY_*` 等）不进全局注册表，由身份记录与连接参数承载（design.md §2 键归属裁决）；",
        "  取值优先级为「会话覆盖 > 账号覆盖 > 软件默认 > 全局默认 > 内置默认」，仅对可继承键生效。",
        "- **生效模式**：`immediate`（改完立即生效）/ `reconnect`（需重连本账号）/ `restart`（需重启宿主）。",
        "- **校验**：`int/float` 的范围为取值范围；`list_int` 的范围为列表长度；`enum` 为允许值；`str` 可带正则。",
        "- **默认（空）**：注册表默认值为 `None`（`list_int` 键留空 = 不限制 / 使用处另行解析）。",
        "- **导出脱敏**：说明中标注「导出脱敏」的密钥类键，导出 / 日志 / 插件上下文只出引用与状态，绝不出明文。",
        "",
    ]
    for title, groups in sections:
        total = sum(len(rows) for _, rows in groups)
        # 标题形如「全局键（builtin，面板可读写）」，把项数并入括号：…（…，229 项）
        out.append(f"## {title[:-1]}，{total} 项）")
        out.append("")
        for group, rows in groups:
            if group is not None:
                out.append(f"### {group}（{len(rows)} 项）")
                out.append("")
            out.append("| " + " | ".join(_TABLE_HEADER) + " |")
            out.append("|" + "|".join([" --- "] * len(_TABLE_HEADER)) + "|")
            for row in rows:
                cells = [row.key, row.scope_cell(), row.type_cell(), row.default_cell(),
                         row.mode_cell(), row.description]
                out.append("| " + " | ".join(_escape(c) for c in cells) + " |")
            out.append("")
    return "\n".join(out).rstrip() + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成配置库键索引文档")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="输出文件路径")
    parser.add_argument("--check", action="store_true", help="只比对不写回：有差异返回 1")
    args = parser.parse_args(argv)

    if not SCHEMA_PATH.is_file():
        print(f"找不到 schema: {SCHEMA_PATH}", file=sys.stderr)
        return 2
    text = render(load_sections())
    if args.check:
        existing = args.output.read_text(encoding="utf-8") if args.output.is_file() else None
        if existing == text:
            print(f"[ok] {args.output} 与 schema 一致")
            return 0
        print(f"[diff] {args.output} 与 schema 不一致，请重跑 python tools/gen_config_reference.py",
              file=sys.stderr)
        return 1
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(text, encoding="utf-8")
    print(f"[written] {args.output}（{text.count(chr(10)) + 1} 行）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

r"""Code Scanning 回归：日志不得输出密钥（py/clear-text-logging-sensitive-data，True Positive）。

审计：验收脚本曾用 _masked_key(value) 把「长度 + 前 3 位」写进 CI 日志。
CodeQL 不认这种自定义脱敏函数（返回值仍是从密钥派生的字符串）→ 判为明文日志。
修复：日志实参只用「比较得到的布尔结论」挑选常量文案，密钥值本身根本不进日志参数。

本文件用两条源码级不变量把修复钉住（不需要跑起整个验收脚本）：
1. rec()/print() 的实参里不得出现「由敏感来源派生的表达式」（纯比较除外 —— 比较只产生布尔值）；
2. 敏感来源不得进入字符串格式化构造（f-string / % / str.format）。
3. 覆盖间接路径：`vals = store.read_values()` 后直接 `f"{vals}"` / 整份容器进日志同样禁用。
"""
import ast
import os
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ACCEPTANCE = os.path.join(ROOT, "tests", "acceptance_check.py")
LOG_CALLS = ("rec", "print")
SENSITIVE_HINTS = ("KEY", "SECRET", "TOKEN", "PASSWORD", "PASSWD", "CREDENTIAL")
CONTAINER_CALLS = ("read_values", "read_env")


def _tree():
    return ast.parse(Path(ACCEPTANCE).read_text(encoding="utf-8"))


def _call_name(node):
    if not isinstance(node, ast.Call):
        return ""
    return getattr(node.func, "attr", None) or getattr(node.func, "id", None) or ""


def _is_sensitive_name(node):
    return (isinstance(node, ast.Constant) and isinstance(node.value, str)
            and any(h in node.value.upper() for h in SENSITIVE_HINTS))


def _is_sensitive_source(node):
    """是否是「敏感来源」表达式：xxx.get("...KEY...") / os.getenv("...") / read_values()。"""
    if isinstance(node, ast.Call):
        name = _call_name(node)
        if name == "getenv":
            return True
        if name in CONTAINER_CALLS:
            return True
        if name in ("get", "getvalue"):
            for a in list(node.args) + [k.value for k in node.keywords]:
                if _is_sensitive_name(a):
                    return True
    if isinstance(node, ast.Subscript):
        return _is_sensitive_name(node.slice) or _is_sensitive_source(node.value)
    return False



def _tainted_names(tree):
    """整份密钥容器（read_values()/read_env() 的返回值）被赋给的局部变量名。"""
    tainted = set()
    changed = True
    while changed:
        changed = False
        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign):
                continue
            value = node.value
            is_container = (isinstance(value, ast.Call) and _call_name(value) in CONTAINER_CALLS) or (
                isinstance(value, ast.Name) and value.id in tainted)
            if not is_container:
                continue
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id not in tainted:
                    tainted.add(target.id)
                    changed = True
    return tainted


def _contains_sensitive(node, tainted=frozenset()):
    """递归判断表达式是否含有敏感来源/整份密钥容器（Comparisons 只产生布尔值，剪枝）。"""
    if isinstance(node, ast.Compare):
        return False
    if isinstance(node, ast.Name) and node.id in tainted:
        return True
    if _is_sensitive_source(node):
        return True
    return any(_contains_sensitive(child, tainted) for child in ast.iter_child_nodes(node))


def _calls(tree=None):
    tree = tree if tree is not None else _tree()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if name in LOG_CALLS:
                yield node


def _scan_log_leaks(tree, tainted):
    found = []
    for node in _calls(tree):
        name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
        for arg in list(node.args) + [k.value for k in node.keywords]:
            if _contains_sensitive(arg, tainted):
                found.append((getattr(node, "lineno", 0), name))
    return found


def test_no_secret_expression_in_log_arguments():
    """禁用形状：rec(..., _masked_key(ev.get("DEEPSEEK_API_KEY"))) / rec(..., f"{vals}")。"""
    tree = _tree()
    tainted = _tainted_names(tree)
    leaks = _scan_log_leaks(tree, tainted)
    assert not leaks, (
        "acceptance_check.py 的日志实参里出现敏感来源派生表达式（会明文进日志）：%s" % leaks)


def test_secret_never_enters_string_formatting():
    """禁用形状：f"{key}" / "%s" % key / "...".format(key) —— 格式化即泄漏。"""
    tree = _tree()
    tainted = _tainted_names(tree)
    for node in ast.walk(tree):
        bad = False
        if isinstance(node, ast.JoinedStr):
            bad = _contains_sensitive(node, tainted)
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
            bad = _contains_sensitive(node.right, tainted)
        elif isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "format":
            bad = _contains_sensitive(node, tainted)
        assert not bad, (
            "acceptance_check.py:%d 敏感来源被塞进字符串格式化" % getattr(node, "lineno", 0))


def test_analyzer_catches_indirect_container_logging():
    """防回归：分析器必须能抓住 read_values() 经局部变量进入 f-string/日志的间接路径。"""
    tree = ast.parse('vals = store.read_values()\n'
                     'rec(True, "x", f"{vals}")\n'
                     'ok = vals.get("DEEPSEEK_API_KEY") == "x"\n'
                     'rec(ok, "y", f"ok={ok}")\n')
    tainted = _tainted_names(tree)
    assert "vals" in tainted
    leaks = _scan_log_leaks(tree, tainted)
    assert leaks, "间接容器泄漏未被分析器发现"


def test_masking_helper_is_gone():
    """脱敏函数必须删掉：留着就会诱导「回显密钥片段」，而 CodeQL 不认它。"""
    src = Path(ACCEPTANCE).read_text(encoding="utf-8")
    assert "_masked_key" not in src

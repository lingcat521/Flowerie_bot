"""Code Scanning path-injection 回归：#plugin_id 必须先过 id 校验再拼路径。

审计结论（任务书 §2）：
- True Positive：manager.uninstall() 曾直接用表单传入的 id 拼路径做 shutil.rmtree
  （plugin_panel 的 "id" 表单字段 → uninstall(str(form.get("id", "")))），
  id 里带 ../ 即可删除 plugin_dir 之外的目录。
- 同类风险：_file_read/_file_write 的 commonpath 检查是拿
  "由 id 推导出的 base" 去比，base 本身就可能已在 plugin_dir 之外。

修复：新增 _PLUGIN_ID_RE（与 manifest 同源）+ _plugin_base()（先校验 id，
再对 plugin_dir 做包含性检查），uninstall 与 file 操作全部改用它。
本文件用真实 PluginManager 行为测试固定这些不变量（源码路径锚定仓库根）。
"""
import ast
import os
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MANAGER = ROOT / "src" / "plugins" / "manager.py"


def _source() -> str:
    return MANAGER.read_text(encoding="utf-8")


def _plugin_id_pattern() -> str:
    """从源码 AST 里取出真实的 _PLUGIN_ID_RE 模式（而不是测试里另写一份）。"""
    tree = ast.parse(_source())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                getattr(t, "id", "") == "_PLUGIN_ID_RE" for t in node.targets):
            call = node.value
            return call.args[0].value
    raise AssertionError("manager.py 里找不到 _PLUGIN_ID_RE")


class _Cfg:
    def __init__(self, plugin_dir):
        self.PLUGIN_DIR = str(plugin_dir)


class _Repo:
    def __init__(self, rows=None):
        self.rows = dict(rows or {})
        self.deleted = []

    def get_plugin(self, plugin_id):
        return self.rows.get(plugin_id)

    def list_plugins(self):
        return list(self.rows.values())

    def delete_plugin(self, plugin_id):
        self.deleted.append(plugin_id)
        return self.rows.pop(plugin_id, None) is not None


def _manager(tmp_path, rows=None):
    from src.plugins.manager import PluginManager

    plugin_dir = tmp_path / "plugins"
    plugin_dir.mkdir(exist_ok=True)
    mgr = PluginManager(config=_Cfg(plugin_dir), repository=_Repo(rows), sender=None)
    return mgr, plugin_dir


def test_plugin_id_regex_rejects_traversal_ids():
    """拼路径用的 id 绝不能出现 ../、绝对路径、分隔符等越界形态。"""
    rx = re.compile(_plugin_id_pattern())
    for bad in ("../../etc", "..", "../x", "/etc/passwd", "a/b", "a\\b", "..%2f..",
                "A", "1abc", "", "-x", "a" * 40, "plugin.id"):
        assert not rx.fullmatch(bad), "应拒绝 id：%r" % bad


def test_plugin_id_regex_accepts_legal_ids():
    """合法 id（与 manifest 同源规则）必须放行，避免为过扫描破坏业务（§13）。"""
    rx = re.compile(_plugin_id_pattern())
    for good in ("ml_go", "echo", "flowerie-plugin", "a", "p" + "x" * 30):
        assert rx.fullmatch(good), "应接受 id：%r" % good


def test_uninstall_rejects_traversal_without_touching_outside(tmp_path):
    mgr, plugin_dir = _manager(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "keep.txt"
    victim.write_text("别删我", encoding="utf-8")
    for bad in ("../../outside", "../outside", "/etc", "a/b", "..", ""):
        ok, message = mgr.uninstall(bad)
        assert ok is False and "非法" in message, (bad, ok, message)
    assert victim.is_file() and victim.read_text(encoding="utf-8") == "别删我"
    assert mgr.repository.deleted == [], "非法 id 不该触达 repository.delete_plugin"


def test_uninstall_valid_plugin_only_removes_its_own_dir(tmp_path):
    mgr, plugin_dir = _manager(tmp_path)
    target = plugin_dir / "good"
    target.mkdir()
    (target / "manifest.json").write_text("{}", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("keep", encoding="utf-8")
    mgr.repository.rows["good"] = {"id": "good"}
    ok, _message = mgr.uninstall("good")
    assert ok is True
    assert not target.exists()
    assert outside.is_file()
    assert mgr.repository.deleted == ["good"]


def test_plugin_base_rejects_traversal_and_symlink_escape(tmp_path):
    mgr, plugin_dir = _manager(tmp_path)
    good = plugin_dir / "plug_a"
    good.mkdir()
    base = mgr._plugin_base("plug_a")
    assert base is not None and os.path.realpath(base) == os.path.realpath(good)
    for bad in ("../outside", "../../etc", "/etc", "..", "a/b", "bad id", ""):
        assert mgr._plugin_base(bad) is None, bad
    outside = tmp_path / "outside"
    outside.mkdir()
    link = plugin_dir / "link_escape"
    try:
        os.symlink(outside, link)
    except (OSError, NotImplementedError) as exc:
        pytest.skip("本机文件系统不支持符号链接：%s" % exc)
    assert mgr._plugin_base("link_escape") is None, "symlink 指向 plugin_dir 外必须拒绝"


def test_file_helpers_reject_escape_and_stay_inside_plugin_dir(tmp_path):
    mgr, plugin_dir = _manager(tmp_path)
    plug = plugin_dir / "plug_a"
    plug.mkdir()
    (plug / "note.txt").write_text("hello", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_text("TOP-SECRET", encoding="utf-8")

    assert mgr._file_read("plug_a", "note.txt") == {"ok": True, "content": "hello"}
    # rel 路径穿越 / 绝对路径 / symlink 逃逸都被拒绝
    for rel in ("../outside/secret.txt", "/etc/passwd", "../outside"):
        res = mgr._file_read("plug_a", rel)
        assert res["ok"] is False and "TOP-SECRET" not in str(res), (rel, res)
    res = mgr._file_write("plug_a", "../outside/pwn.txt", "x")
    assert res["ok"] is False
    assert not (outside / "pwn.txt").exists()
    # 恶意 plugin_id 不能读取目录外文件（无论规范化与否，结果都不得越界）
    for bad_id in ("../../outside", "/etc", "..%2f..", "plug_a/../outside"):
        res = mgr._file_read(bad_id, "secret.txt")
        assert res["ok"] is False and "TOP-SECRET" not in str(res), (bad_id, res)
    # 合法写入待在 plugin 目录内
    res = mgr._file_write("plug_a", "sub/out.txt", "data")
    assert res["ok"] is True
    assert (plug / "sub" / "out.txt").read_text(encoding="utf-8") == "data"
    # symlink 逃逸（若文件系统支持）
    link = plug / "escape.txt"
    try:
        os.symlink(secret, link)
    except (OSError, NotImplementedError) as exc:
        pytest.skip("本机文件系统不支持符号链接：%s" % exc)
    res = mgr._file_read("plug_a", "escape.txt")
    assert res["ok"] is False and "TOP-SECRET" not in str(res), res

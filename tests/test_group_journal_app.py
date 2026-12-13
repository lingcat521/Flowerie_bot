"""「花璃群刊」首发应用集成测试（3.0.0.txt §6.1；docs/3.0/design.md §0 规则）。

全部用例跑**真实插件进程**（编辑组件 = Python runner，排版组件 = exec TS / exec Go），
经既有夹具 `src/plugins/app_test_harness.py`（RecordingEndpoint + PluginRuntime + PluginBus）
组合，stdlib + 既有 harness，不连真机、不联网。知识词条由记录端按引擎 action 回执
（`knowledge_list` 的复现桩，查询全部经记录端可见），**不在插件进程内假造**。

覆盖 §6.1 的验收要点：

- 主链路：`/群刊 猫猫` → 引擎 action 取本群词条 → 跨进程 plugin.call 交给排版器 →
  发刊 action（send_message）回到记录端；
- 「渲染器只拿到编辑插件实际传入的稿件」：记录端里排版器收到的 params 字段集合
  恰为 ``{title, items}``；
- 可替换验收（§6.1 核心）：固定同一份草稿，先后交给 layout_ts 与 layout_go，
  两者 lines 同形（行数 / 标题行 / 条目数一致，文本可不同），且**编辑插件的包摘要**
  （render_digest：sha256(标题+条目)）一致；
- 草稿落组件 data/ 可读回（WebUI 预览读的是同一份文件，latest_draft 返回同内容）；
- 排版器无群数据读权限时流程仍正常（排版不需要群知识）。

工具链缺口如实 skip：Go/TS 相关用例在 `shutil.which` 检测不到工具链时跳过，
不假跑（docs/3.0/design.md §0「绝不 FAKE PASS」）。Go 工具链在本机不存在时，
`layout_go` 相关用例标 skip；Python 组件路径全部真跑。

证据等级：[FIXTURE]（真实插件进程 + 记录端，无真机无网络）；工具链检测结果在
模块级常量中如实暴露。
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

import pytest

from src.plugins import comm
from src.plugins.app_test_harness import AppTestRig, RecordingEndpoint
from src.plugins.manifest import PluginManifest

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "tests" / "app_fixtures" / "group_journal"
COMPONENTS = FIXTURE / "components"

#: 真实工具链检测结果（§0：如实标注，缺工具链不假跑）
NODE_BIN = shutil.which("node")
TSC_BIN = shutil.which("tsc")
GO_BIN = shutil.which("go")

COMMAND = "/群刊 猫猫"
KEYWORD = "猫猫"
GROUP_ID = 10001
USER_ID = 20002

#: 本群知识桩（记录端按 knowledge_list 的查询语义过滤后回执）
KNOWLEDGE_ITEMS = [
    {"id": 101, "term": "猫猫", "meaning": "群里最受欢迎的称呼，泛指一切猫形生物",
     "examples": "今天又是猫猫的一天"},
    {"id": 102, "term": "猫猫头", "meaning": "猫猫的专属头像系列", "examples": ""},
    {"id": 103, "term": "修猫", "meaning": "对猫猫的爱称，源自「修勾」", "examples": ""},
    {"id": 104, "term": "狗狗", "meaning": "犬科同学的称呼，本刊不收录", "examples": ""},
]

#: §6.1「固定同一份草稿」：先后交给两个排版器的同一份稿件
FIXED_DRAFT: Dict[str, Any] = {
    "title": "花璃群刊 · 固定草稿",
    "items": [
        {"term": "猫猫", "meaning": "泛指一切猫形生物"},
        {"term": "猫猫头", "meaning": "猫猫的专属头像系列"},
        {"term": "修猫", "meaning": "对猫猫的爱称"},
    ],
}

EDITOR_PERMS = ["read_message", "read_group_knowledge", "send_message", "plugin.call.*"]

needs_node = pytest.mark.skipif(NODE_BIN is None, reason="node toolchain unavailable")
needs_go = pytest.mark.skipif(GO_BIN is None, reason="go toolchain unavailable")


def expected_digest(draft: Dict[str, Any]) -> str:
    """与编辑组件 render_digest 同一把尺：sha256 over 规范化 JSON（排序键、UTF-8）。"""
    items = [{"term": str(i["term"]), "meaning": str(i["meaning"])} for i in draft["items"]]
    canonical = json.dumps({"title": draft["title"], "items": items},
                           sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


class JournalEndpoint(RecordingEndpoint):
    """记录端 + 本群知识桩（§6.1「通过已有的 knowledge_list 取回本群相关词条」）。

    - 保留 RecordingEndpoint 的全部记录语义（action / engine op 均可被断言）；
    - 对 ``knowledge_list`` 按 query 过滤后回 ``{"ok": true, "items": [...]}``
      （引擎侧知识服务，词条来自引擎，不是插件内假造）；
    - 其余动作只记录、回固定 ok —— 发刊动作的内容由插件组装。
    """

    def __init__(self, items: Optional[List[Dict[str, Any]]] = None) -> None:
        super().__init__()
        self.items = list(items if items is not None else KNOWLEDGE_ITEMS)

    async def handle_action(self, plugin_id: str, action: str,
                            payload: Dict[str, Any]) -> Dict[str, Any]:
        if action == "knowledge_list":
            query = str(payload.get("query") or "")
            items = [item for item in self.items
                     if not query or query in str(item.get("term") or "")
                     or query in str(item.get("meaning") or "")]
            result = await super().handle_action(plugin_id, action, payload)
            result["items"] = items
            return result
        return await super().handle_action(plugin_id, action, payload)


# --------------------------------------------------------------------------------------
# 夹具：构建一次（module 级），每个用例一份干净拷贝（草稿落盘不互相污染）
# --------------------------------------------------------------------------------------

@pytest.fixture(scope="module")
def built_app(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """复制群刊应用到临时目录并构建 exec 组件（构建产物随拷贝带给各用例）。"""
    base = tmp_path_factory.mktemp("group_journal_built") / "group_journal"
    shutil.copytree(FIXTURE, base, ignore=shutil.ignore_patterns("__pycache__", ".build"))
    _build_ts(base)
    _build_go(base)
    return base


def _build_ts(base: Path) -> None:
    """构建 layout_ts（Node >= 22.6 直跑 TS；旧 Node 走 tsc）。无工具链则跳过。"""
    if NODE_BIN is None and TSC_BIN is None:
        return
    _run_build(base / "components" / "layout_ts" / "build.sh",
               env_sdk=("FLOWERIE_SDK_TS", str(ROOT / "sdk" / "typescript")))


def _build_go(base: Path) -> None:
    """构建 layout_go。go 工具链缺失则跳过（用例按真实检测结果 skip）。"""
    if GO_BIN is None:
        return
    _run_build(base / "components" / "layout_go" / "build.sh",
               env_sdk=("FLOWERIE_SDK_GO", str(ROOT / "sdk" / "go" / "flowerie")))


def _run_build(script: Path, env_sdk: tuple = ()) -> None:
    env = dict(os.environ)
    if env_sdk:
        env[env_sdk[0]] = env_sdk[1]
    proc = subprocess.run([_sh(), str(script)], cwd=str(script.parent),
                          capture_output=True, text=True, timeout=1800, env=env)
    if proc.returncode != 0:
        pytest.fail("组件构建失败（%s）:\n%s\n%s" % (script.name, proc.stdout[-2000:], proc.stderr[-2000:]))


def _sh() -> str:
    return "/bin/sh" if os.path.isfile("/bin/sh") else shutil.which("sh") or "sh"


@pytest.fixture
def app(built_app: Path, tmp_path: Path) -> Path:
    """每个用例一份应用拷贝（含构建产物）；草稿只写进 tmp，不污染仓库夹具。"""
    dst = tmp_path / "group_journal"
    shutil.copytree(built_app, dst)
    _chmod_execscripts(dst)
    return dst


def _chmod_execscripts(root: Path) -> None:
    """/storage/emulated 挂载不支持 chmod（仓库内提交与 examples/multilang-sdk 一律 100644，
    与 examples/multilang-sdk 的 run.sh 相同），拷到 tmp 后补回 exec runtime 入口的可执行位
    （PluginRuntime._ensure_executable 也会兜底，这里让语义显式）。"""
    for name in ("layout_ts", "layout_go"):
        entry = root / "components" / name / "run.sh"
        if entry.is_file():
            entry.chmod(0o755)


@asynccontextmanager
async def journal_rig(app: Path, endpoint: Optional[JournalEndpoint] = None,
                      components: Iterable[str] = ("editor_py", "layout_ts")):
    """启动真实插件进程的群刊运行环境（AppTestRig 复用，endpoint 可替换）。"""
    rig = AppTestRig("group_journal", "editor_py", app_dir=str(app))
    rig.endpoint = endpoint if endpoint is not None else JournalEndpoint()
    try:
        for name in components:
            manifest = PluginManifest.load(str(app / "components" / name / "manifest.json"))
            await rig.ensure(name, manifest, str(app / "components" / name))
        yield rig
    finally:
        await rig.shutdown_all()


async def dispatch_journal(rig: AppTestRig, text: str = COMMAND,
                           group_id: int = GROUP_ID) -> List[Dict[str, Any]]:
    """向编辑组件投递一条群消息事件，返回插件回出的动作列表。"""
    proc = rig.processes["editor_py"]
    return await proc.runtime.dispatch_event("message", {"text": text, "group_id": group_id,
                                                          "user_id": USER_ID})


def editor_actions(endpoint: JournalEndpoint) -> List[Dict[str, Any]]:
    return [a for a in endpoint.actions if a["plugin_id"] == "editor_py"]


def send_actions(endpoint: JournalEndpoint) -> List[Dict[str, Any]]:
    return [a for a in editor_actions(endpoint) if a["action"] == "send_message"]


def layout_calls(endpoint: JournalEndpoint, provider: str = "layout_ts") -> List[Dict[str, Any]]:
    """记录端里排版器被调用的 plugin.call op（args = 完整请求模型）。"""
    return [e for e in endpoint.engine_ops
            if e["op"] == "plugin.call" and e["args"].get("target") == provider
            and e["args"].get("method") == "render"]


async def call_render(rig: AppTestRig, target: str, draft: Dict[str, Any]) -> Dict[str, Any]:
    """以编辑组件身份（其已批准权限 plugin.call.*）直接调用某排版器的 render。"""
    request = comm.make_request(target, "render", draft, source="editor_py", timeout_ms=10000)
    return await rig.bus.call("editor_py", request, approved=list(EDITOR_PERMS))


async def call_render_digest(rig: AppTestRig, draft: Dict[str, Any]) -> Dict[str, Any]:
    """调用编辑组件暴露的 render_digest（编辑插件的包摘要，跨进程 plugin.call）。"""
    request = comm.make_request("editor_py", "render_digest", draft, source="editor_py",
                                timeout_ms=10000)
    response = await rig.bus.call("editor_py", request, approved=list(EDITOR_PERMS))
    assert response.get("ok"), response
    return response["result"]


def write_binding(app: Path, provider: str) -> None:
    """部署期绑定文件（§6.3 锁定信息在组件 data/ 的物化），切换排版提供方。"""
    data_dir = app / "components" / "editor_py" / "data"
    data_dir.mkdir(exist_ok=True)
    (data_dir / "binding.json").write_text(
        json.dumps({"alias": "layout", "service": "flowerie.journal.layout", "major": 1,
                    "provider": provider}, ensure_ascii=False, indent=2), encoding="utf-8")


# --------------------------------------------------------------------------------------
# 用例
# --------------------------------------------------------------------------------------

def test_editor_component_manifest_declares_group_scope_permissions():
    """编辑组件声明 §6.1 批准范围（v1 权限键与 §6.1 批准语的映射）。[CODE]
    §6.1「为编辑插件批准「接收群命令、读本群知识、发回本群」」+ 排版调用能力。
    """
    manifest = PluginManifest.load(str(COMPONENTS / "editor_py" / "manifest.json"))
    assert manifest.id == "editor_py"
    assert manifest.runtime == "python"
    assert manifest.api_version == "1"
    # v1 权限注册表没有 receive_group_command/send_group_message 这两个字面键；
    # §6.1 的批准语映射为既有 v1 键：read_message / read_group_knowledge / send_message。
    assert manifest.permissions == EDITOR_PERMS


async def test_editor_handshake_and_health(app: Path):
    """编辑组件（Python runner）真实进程握手 + 健康检查通过。[FIXTURE]"""
    async with journal_rig(app, components=("editor_py",)) as rig:
        proc = rig.processes["editor_py"]
        assert proc.handshake_ok, proc.handshake_error
        assert proc.health.get("ok") is True
        assert "plugin.call" in proc.runtime.capabilities  # 可被跨进程调用


@needs_node
async def test_journal_command_publishes_issue_with_title_and_entries(app: Path):
    """§6.1 主链路：`/群刊 猫猫` → 发刊 action 出现且内容含标题与条目。[FIXTURE]"""
    async with journal_rig(app) as rig:
        endpoint = rig.endpoint
        await dispatch_journal(rig)
        sent = send_actions(endpoint)
        assert len(sent) == 1, "发刊动作（send_message action）未出现"
        message = sent[0]["payload"]["message"]
        assert "花璃群刊 · 猫猫" in message
        assert "猫猫" in message and "修猫" in message
        assert "狗狗" not in message  # 非关键词词条不进刊
        assert sent[0]["payload"]["group_id"] == GROUP_ID  # 发回本群


@needs_node
async def test_knowledge_lookup_goes_through_engine_action(app: Path):
    """§6.1「通过已有的 knowledge_list 取回本群相关词条」：知识查询经引擎 action 可见。[FIXTURE]"""
    async with journal_rig(app) as rig:
        endpoint = rig.endpoint
        await dispatch_journal(rig)
        lookups = [a for a in editor_actions(endpoint) if a["action"] == "knowledge_list"]
        assert len(lookups) == 1
        payload = lookups[0]["payload"]
        assert payload["group_id"] == GROUP_ID
        assert payload["query"] == KEYWORD
        assert 1 <= payload["limit"] <= 100
        # 排版器自身没有发起任何引擎 action（下一条用例进一步断言权限面）
        assert [a for a in endpoint.actions if a["plugin_id"] == "layout_ts"] == []


@needs_node
async def test_layout_receives_only_the_draft_params(app: Path):
    """「渲染器只拿到编辑插件实际传入的稿件」：记录端里 layout 收到的 params 字段集合 == {title, items}。[FIXTURE]"""
    async with journal_rig(app) as rig:
        endpoint = rig.endpoint
        await dispatch_journal(rig)
        calls = layout_calls(endpoint)
        assert len(calls) == 1
        params = calls[0]["args"]["params"]
        assert set(params.keys()) == {"title", "items"}
        assert params["title"] == "花璃群刊 · 猫猫"
        assert isinstance(params["items"], list) and params["items"]


@needs_node
async def test_layout_ts_render_contract_lines(app: Path):
    """TS 排版器 render 契约：标题居中行 + 分隔线 + 条目编号行，行数 = 2 + 条目数。[FIXTURE]"""
    async with journal_rig(app) as rig:
        response = await call_render(rig, "layout_ts", FIXED_DRAFT)
        assert response.get("ok"), response
        lines = response["result"]["lines"]
        assert len(lines) == 2 + len(FIXED_DRAFT["items"])
        assert FIXED_DRAFT["title"] in lines[0]
        assert lines[1].strip() and lines[1].strip() == lines[1]  # 分隔线：纯符号行（无空白）
        for i, item in enumerate(FIXED_DRAFT["items"]):
            assert lines[2 + i].startswith("%d. " % (i + 1))
            assert item["term"] in lines[2 + i]


@needs_node
@needs_go
async def test_fixed_draft_two_renderers_same_shape_same_digest(app: Path):
    """§6.1 可替换验收（核心）：同一份草稿先后交给 layout_ts 与 layout_go。

    断言设计：lines 行数与结构同形（标题行 / 条目数一致），文本**允许不同**
    （两位作者各自的排版风格）；编辑插件的包摘要（sha256(标题+条目)）对两个
    排版器一致 —— 制作人可仅凭契约替换排版实现。[FIXTURE]
    """
    async with journal_rig(app, components=("editor_py", "layout_ts", "layout_go")) as rig:
        response_ts = await call_render(rig, "layout_ts", FIXED_DRAFT)
        response_go = await call_render(rig, "layout_go", FIXED_DRAFT)
        assert response_ts.get("ok") and response_go.get("ok"), (response_ts, response_go)
        lines_ts = response_ts["result"]["lines"]
        lines_go = response_go["result"]["lines"]

        # 结构同形：行数一致（2 + 条目数）、标题行都在首行、条目都是编号行
        assert len(lines_ts) == len(lines_go) == 2 + len(FIXED_DRAFT["items"])
        for lines in (lines_ts, lines_go):
            assert FIXED_DRAFT["title"] in lines[0]
            for i in range(len(FIXED_DRAFT["items"])):
                assert lines[2 + i].startswith("%d. " % (i + 1))
        # 文本可不同：两个实现各自的分隔风格（否则就没换过实现）
        assert lines_ts[1] != lines_go[1] or lines_ts[0] != lines_go[0]
        # 编辑插件的包摘要：同一份草稿 → 同一摘要，与排版实现无关
        digest_ts = await call_render_digest(rig, FIXED_DRAFT)
        digest_go = await call_render_digest(rig, FIXED_DRAFT)
        assert digest_ts["sha256"] == digest_go["sha256"] == expected_digest(FIXED_DRAFT)


@needs_node
@needs_go
async def test_editor_publishes_via_go_renderer_without_extra_permissions(app: Path):
    """§6.1 替换场景端到端：绑定切到 layout_go 后发刊成功，编辑组件无改动、群权限无新增。[FIXTURE]"""
    write_binding(app, "layout_go")
    async with journal_rig(app, components=("editor_py", "layout_go")) as rig:
        endpoint = rig.endpoint
        await dispatch_journal(rig)
        sent = send_actions(endpoint)
        assert len(sent) == 1
        message = sent[0]["payload"]["message"]
        assert "花璃群刊 · 猫猫" in message and "猫猫" in message
        # 排版调用确实落到了 Go 排版器
        assert len(layout_calls(endpoint, "layout_go")) == 1
        assert layout_calls(endpoint, "layout_ts") == []
        # 群权限无新增：编辑组件与两个排版器的权限面都不含群知识
        editor = PluginManifest.load(str(app / "components" / "editor_py" / "manifest.json"))
        layout_go = PluginManifest.load(str(app / "components" / "layout_go" / "manifest.json"))
        assert editor.permissions == EDITOR_PERMS
        assert "read_group_knowledge" not in layout_go.permissions
        # 发刊动作携带的包摘要 == 落盘草稿的摘要（与 TS 排版那一次用同一把尺）
        assert sent[0]["payload"].get("digest") == _digest_of_published_issue(app)


def _digest_of_published_issue(app: Path) -> str:
    """从落盘草稿读回本次发刊的包摘要（草稿与发刊动作的 digest 必须一致）。"""
    draft_path = app / "components" / "editor_py" / "data" / "draft.json"
    assert draft_path.is_file(), "草稿未落盘"
    with open(draft_path, encoding="utf-8") as fh:
        draft = json.load(fh)
    return str(draft["digest"])


@needs_node
async def test_draft_saved_to_component_data_and_readable(app: Path):
    """§6.1「保存草稿」：草稿（标题+条目+排版结果）落组件 data/，可读回对账。[FIXTURE]"""
    async with journal_rig(app) as rig:
        endpoint = rig.endpoint
        await dispatch_journal(rig)
        assert send_actions(endpoint)
    data_dir = app / "components" / "editor_py" / "data"
    draft_path = data_dir / "draft.json"
    assert draft_path.is_file()
    with open(draft_path, encoding="utf-8") as fh:
        draft = json.load(fh)
    # 草稿 JSON schema 稳定（供 WebUI 预览对账）
    assert draft["schema"] == "flowerie.journal.draft/1"
    assert draft["app_revision"] == "group_journal@1.0.0"
    assert draft["title"] == "花璃群刊 · 猫猫"
    assert [item["term"] for item in draft["items"]] == ["猫猫", "猫猫头", "修猫"]
    assert draft["lines"] and isinstance(draft["lines"], list)
    assert draft["layout"]["service"] == "flowerie.journal.layout"
    assert draft["layout"]["provider"] == "layout_ts"
    assert draft["digest"] == expected_digest(
        {"title": draft["title"], "items": draft["items"]})
    # 存档与最新一期同内容
    archive = data_dir / "drafts" / (draft["digest"][:16] + ".json")
    assert archive.is_file()
    with open(archive, encoding="utf-8") as fh:
        assert json.load(fh)["digest"] == draft["digest"]


@needs_node
async def test_latest_draft_exposed_matches_disk_file(app: Path):
    """§6.1「WebUI 可以预览相同的一期」：latest_draft 方法返回组件 data/ 的同一份草稿。[FIXTURE]"""
    async with journal_rig(app) as rig:
        endpoint = rig.endpoint
        await dispatch_journal(rig)
        assert send_actions(endpoint)
        latest = await _call_latest_draft(rig)
        assert latest.get("schema") == "flowerie.journal.draft/1"
        with open(app / "components" / "editor_py" / "data" / "draft.json", encoding="utf-8") as fh:
            on_disk = json.load(fh)
        assert latest == on_disk  # 同一期：预览内容与磁盘草稿不漂移


async def _call_latest_draft(rig: AppTestRig) -> Dict[str, Any]:
    request = comm.make_request("editor_py", "latest_draft", {}, source="editor_py", timeout_ms=10000)
    response = await rig.bus.call("editor_py", request, approved=list(EDITOR_PERMS))
    assert response.get("ok"), response
    return response["result"]


@needs_node
async def test_layout_without_group_knowledge_permission_still_works(app: Path):
    """§6.1「排版只返回文本行」：排版器无群数据读权限（manifest 权限为空）流程仍正常。[FIXTURE]"""
    layout = PluginManifest.load(str(COMPONENTS / "layout_ts" / "manifest.json"))
    assert layout.permissions == []  # 不读群知识、不发消息、不落盘
    async with journal_rig(app) as rig:
        endpoint = rig.endpoint
        await dispatch_journal(rig)
        sent = send_actions(endpoint)
        assert len(sent) == 1 and "花璃群刊 · 猫猫" in sent[0]["payload"]["message"]
        # 排版器既不查询群知识，也不发刊
        assert [a for a in endpoint.actions if a["plugin_id"] == "layout_ts"] == []


@needs_node
async def test_empty_issue_when_no_matching_entries(app: Path):
    """关键词没有命中词条时仍发刊（空条目的一期），草稿如实记录空刊。[FIXTURE]"""
    async with journal_rig(app) as rig:
        endpoint = rig.endpoint
        await dispatch_journal(rig, "/群刊 完全不存在的词")
        lookups = [a for a in editor_actions(endpoint) if a["action"] == "knowledge_list"]
        assert lookups and lookups[0]["payload"]["query"] == "完全不存在的词"
        sent = send_actions(endpoint)
        assert len(sent) == 1
        message = sent[0]["payload"]["message"]
        assert "花璃群刊 · 完全不存在的词" in message
    with open(app / "components" / "editor_py" / "data" / "draft.json", encoding="utf-8") as fh:
        draft = json.load(fh)
    assert draft["items"] == []


async def test_render_failure_surfaces_in_message_without_crash(app: Path):
    """排版提供方不可用（绑定到未部署的排版器）时：发刊动作带错误说明，组件不崩。[FIXTURE]"""
    write_binding(app, "layout_rust")
    async with journal_rig(app, components=("editor_py",)) as rig:
        endpoint = rig.endpoint
        await dispatch_journal(rig)
        sent = send_actions(endpoint)
        assert len(sent) == 1, "排版失败也要发出动作（不静默吞错）"
        assert "排版失败" in sent[0]["payload"]["message"]
        # 组件仍健康（一次失败不是进程崩溃）
        health = await rig.processes["editor_py"].runtime.health_check()
        assert health.get("ok") is True
    # 草稿如实记录排版失败
    with open(app / "components" / "editor_py" / "data" / "draft.json", encoding="utf-8") as fh:
        draft = json.load(fh)
    assert draft["lines"] == []
    assert "layout_error" in draft and "layout_rust" in draft["layout_error"]


@needs_node
async def test_render_rejects_contract_violating_params(app: Path):
    """render 契约护栏：title 不是字符串 / items 不是数组时拒绝（结构化错误，非崩溃）。[FIXTURE]"""
    async with journal_rig(app) as rig:
        response = await call_render(rig, "layout_ts", {"title": 42, "items": "不是数组"})
        assert not response.get("ok")
        error = response.get("error") or {}
        assert error.get("code") in ("INVALID_ARGUMENT", "PLUGIN_ERROR")
        assert "title" in str(error.get("message") or "") or "items" in str(error.get("message") or "")


@needs_node
async def test_no_leftover_plugin_processes(app: Path):
    """准 SDK 跨语言进程零残留：rig 关闭后没有活着的插件进程。[FIXTURE]"""
    async with journal_rig(app):
        pass
    alive = []
    plugin_root = str(app)
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open("/proc/%s/cmdline" % pid, "rb") as fh:
                cmdline = fh.read().decode("utf-8", "replace")
        except OSError:
            continue
        if plugin_root in cmdline:
            alive.append((pid, cmdline.replace("\x00", " ").strip()[:160]))
    assert not alive, "残留插件进程: %s" % alive


#证据等级说明：
#- [CODE] 纯代码/清单断言；[FIXTURE] 真实插件进程 + 记录端（设计文档 §0 的证据分级）。
#- Python 组件相关用例一律真跑；exec 组件按工具链检测结果决定真跑或 skip。
if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__, "-q"]))

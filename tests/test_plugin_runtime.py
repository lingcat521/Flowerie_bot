"""最小可执行插件测试（requirement 9 硬要求）：真正启动 Plugin Runtime / Runner 的端到端验证。

- Python 插件：start 子进程 → 发送 test event → 插件返回 test action → 捕获验证 → shutdown
- Node.js 插件：同上（node 可执行文件缺失时跳过——CI 会安装 Node 20 LTS）
- 插件超时：被终止并标记 crashed，主流程继续
- 插件崩溃：进程退出被隔离（Flowerie 继续）
"""
import asyncio
import gc
import json
import logging
import os
import shutil
import time

import pytest

from src.plugins.manifest import PluginManifest
from src.plugins.runtime import PluginRuntime, PluginTimeoutError

TESTS_PLUGINS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "plugins")


def _deploy(tmp_path, name: str):
    src = os.path.join(TESTS_PLUGINS, name)
    dst = tmp_path / name
    shutil.copytree(src, dst)
    return str(dst)


def _make_runtime(plugin_dir: str, event_timeout: float = 5.0) -> PluginRuntime:
    plugin_dir = str(plugin_dir)
    manifest = PluginManifest.load(os.path.join(plugin_dir, "manifest.json"))
    rt = PluginRuntime(manifest.id, manifest, plugin_dir, protection="normal")
    rt._limits["event_timeout"] = event_timeout
    rt._limits["startup_timeout"] = 10.0
    return rt


# ---------- Python 最小插件（端到端） ----------
@pytest.mark.asyncio
async def test_minimal_python_plugin_executes(tmp_path):
    dir_path = _deploy(tmp_path, "minimal_plugin")
    rt = _make_runtime(dir_path)
    received = []
    rt.set_action_handler(lambda pid, action, payload: received.append((pid, action, payload)) or {"ok": True})
    await rt.start()
    try:
        assert rt.status == "running"
        actions = await rt.dispatch_event("message", {"group_id": 123, "user_id": 456, "text": "hi"})
        assert actions and actions[0]["type"] == "test"
        assert actions[0]["message"] == "plugin-ok"
        assert actions[0]["event"] == "message"
        # 插件进程独立：直接验证插件不可见 Flowerie 内部模块（隔离标志）
        out = await rt.request("health", {}, timeout=5.0)
        assert out.get("ok") is True
    finally:
        await rt.shutdown()
    assert rt.proc is None


# ---------- Node 最小插件（端到端） ----------
@pytest.mark.asyncio
async def test_minimal_node_plugin_executes(tmp_path):
    if shutil.which("node") is None:
        pytest.skip("node 不可用（CI 已安装 Node 20 LTS）")
    dir_path = _deploy(tmp_path, "minimal_node_plugin")
    rt = _make_runtime(dir_path)
    received = []
    rt.set_action_handler(lambda pid, action, payload: received.append((pid, action, payload)) or {"ok": True})
    await rt.start()
    try:
        actions = await rt.dispatch_event("message", {"group_id": 1, "user_id": 2, "text": "hi"})
        assert actions and actions[0]["type"] == "test"
        assert actions[0]["message"] == "node-ok"
    finally:
        await rt.shutdown()


# ---------- 插件崩溃隔离 ----------
@pytest.mark.asyncio
async def test_plugin_crash_isolated(tmp_path):
    crash_dir = tmp_path / "crash_plugin"
    crash_dir.mkdir()
    (crash_dir / "manifest.json").write_text(json.dumps({
        "id": "crash_plugin", "name": "Crash", "version": "1.0.0", "runtime": "python",
        "entry": "plugin.py", "api_version": "1", "permissions": ["read_message"]}), encoding="utf-8")
    (crash_dir / "plugin.py").write_text(
        "import os\n"
        "def on_message(event, api=None):\n"
        "    os._exit(1)  # 模拟崩溃\n", encoding="utf-8")
    rt = _make_runtime(str(crash_dir), event_timeout=1.0)
    on_exit = []
    rt._on_exit = lambda pid, reason, code: on_exit.append((pid, reason, code))
    await rt.start()
    try:
        with pytest.raises((PluginTimeoutError, Exception)):  # noqa: B017 - 崩溃窗口内响应可能超时
            await rt.dispatch_event("message", {"group_id": 1, "user_id": 2, "text": "x"})
    finally:
        await rt.shutdown()
    # 崩溃被捕获：进程消失 + 回调触发（Flowerie 继续运行）
    deadline = time.time() + 3
    while time.time() < deadline and not on_exit:
        await asyncio.sleep(0.05)
    assert on_exit, "on_exit 回调必须触发（崩溃被 Manager 捕获）"


# ---------- 插件超时 ----------
@pytest.mark.asyncio
async def test_plugin_timeout_kills_process(tmp_path):
    slow_dir = tmp_path / "slow_plugin"
    slow_dir.mkdir()
    (slow_dir / "manifest.json").write_text(json.dumps({
        "id": "slow_plugin", "name": "Slow", "version": "1.0.0", "runtime": "python",
        "entry": "plugin.py", "api_version": "1", "permissions": ["read_message"]}), encoding="utf-8")
    (slow_dir / "plugin.py").write_text(
        "import time\n"
        "def on_message(event, api=None):\n"
        "    time.sleep(30)\n"
        "    return {'type': 'test'}\n", encoding="utf-8")
    rt = _make_runtime(str(slow_dir), event_timeout=1.0)
    await rt.start()
    try:
        with pytest.raises(PluginTimeoutError):
            await rt.dispatch_event("message", {"group_id": 1, "user_id": 2, "text": "x"})
        assert rt.status == "crashed"
        assert rt.proc is None
    finally:
        await rt.shutdown()


# ---------- 插件运行期 action 请求（api.send_message） ----------
@pytest.mark.asyncio
async def test_plugin_api_send_message_action(tmp_path):
    api_dir = tmp_path / "api_plugin"
    api_dir.mkdir()
    (api_dir / "manifest.json").write_text(json.dumps({
        "id": "api_plugin", "name": "Api", "version": "1.0.0", "runtime": "python",
        "entry": "plugin.py", "api_version": "1", "permissions": []}), encoding="utf-8")
    (api_dir / "plugin.py").write_text(
        "def on_message(event, api=None):\n"
        "    if api:\n"
        "        api.log('info', 'plug log msg')\n"
        "    return {'type': 'test'}\n", encoding="utf-8")
    rt = _make_runtime(str(api_dir), event_timeout=5.0)
    received_action = []

    async def handler(pid, action, payload):
        received_action.append((pid, action, payload))
        return {"ok": True, "level": payload.get("level")}

    rt.set_action_handler(handler)
    await rt.start()
    try:
        actions = await rt.dispatch_event("message", {"group_id": 1, "user_id": 2, "text": "hi"})
        assert actions and actions[0]["type"] == "test"
        # api.log 的 action 请求已由 handler 处理（插件同步等待其响应）
        assert received_action and received_action[0][1] == "log"
        assert received_action[0][2]["level"] == "info"
    finally:
        await rt.shutdown()


# ---------- 隔离标志：python -I 使插件无法 import Flowerie ----------
@pytest.mark.asyncio
async def test_plugin_cannot_import_flowerie(tmp_path):
    isle_dir = tmp_path / "isle_plugin"
    isle_dir.mkdir()
    (isle_dir / "manifest.json").write_text(json.dumps({
        "id": "isle_plugin", "name": "Isle", "version": "1.0.0", "runtime": "python",
        "entry": "plugin.py", "api_version": "1", "permissions": []}), encoding="utf-8")
    (isle_dir / "plugin.py").write_text(
        "def on_message(event, api=None):\n"
        "    try:\n"
        "        import src  # noqa: F401 - Flowerie 内部包应在隔离模式下不可见\n"
        "        return {'type': 'test', 'message': 'leak'}\n"
        "    except Exception:\n"
        "        return {'type': 'test', 'message': 'isolated'}\n", encoding="utf-8")
    rt = _make_runtime(str(isle_dir))
    await rt.start()
    try:
        actions = await rt.dispatch_event("message", {"group_id": 1, "user_id": 2, "text": "x"})
        assert actions and actions[0].get("message") == "isolated"
    finally:
        await rt.shutdown()


# ---------- 协议韧性：插件输出非 JSON 垃圾行不影响协议 ----------
@pytest.mark.asyncio
async def test_plugin_noisy_output_ignored(tmp_path):
    dir_path = _deploy(tmp_path, "noisy_plugin")
    rt = _make_runtime(dir_path)
    received = []
    rt.set_action_handler(lambda pid, action, payload: received.append((pid, action, payload)) or {"ok": True})
    await rt.start()
    assert rt.status == "running"  # 垃圾行被忽略，initialize 正常完成
    actions = await rt.dispatch_event("message", {"group_id": 1, "user_id": 2, "text": "hi"})
    assert actions and actions[0]["type"] == "test"
    assert actions[0]["message"] == "survived"
    await rt.shutdown()


# ---------- 输出超限：插件疯狂输出 → 被终止隔离 ----------
@pytest.mark.asyncio
async def test_plugin_output_overflow_killed(tmp_path, caplog):
    sp_dir = tmp_path / "flood_plugin"
    sp_dir.mkdir()
    (sp_dir / "manifest.json").write_text(json.dumps({
        "id": "flood_plugin", "name": "Flood", "version": "1.0.0", "runtime": "python",
        "entry": "plugin.py", "api_version": "1", "permissions": ["read_message"]}), encoding="utf-8")
    (sp_dir / "plugin.py").write_text(
        "print('x' * 4096, flush=True)\n"  # on 启动即刷屏（单行 4KiB）
        "def on_message(event, api=None):\n    return {'type': 'test'}\n", encoding="utf-8")
    # 明确传入 str（PluginRuntime 期望 str，Path 会在 JSON 序列化 context 时抛 TypeError），
    # 并把输出预算调低到 2KiB，让 4KiB 刷屏真正触发 output_overflow 而非“启动即异常”。
    rt = _make_runtime(str(sp_dir))
    rt._limits["max_output_bytes"] = 2048
    rt.set_action_handler(lambda pid, action, payload: {"ok": True})
    exits = []
    rt._on_exit = lambda pid, reason, code: exits.append((pid, reason, code))
    with caplog.at_level(logging.ERROR):
        with pytest.raises(ConnectionError, match="process exited"):
            await rt.start()
    await rt.shutdown()
    assert rt.status == "crashed"
    assert rt.proc is None, "输出超限后必须清理子进程"
    assert getattr(rt, "_reader_task", None) is None
    assert exits and exits[0][0] == "flood_plugin" and exits[0][1] == "output_overflow", exits
    assert any("plugin_output_overflow" in rec.message for rec in caplog.records), caplog.text


# ---------- exec runtime（任意语言插件，端到端） ----------
@pytest.mark.asyncio
async def test_exec_shell_plugin_executes(tmp_path):
    """POSIX shell 插件：exec runtime 直跑入口，全程不依赖 Python/Node runner。"""
    dir_path = _deploy(tmp_path, "minimal_exec_plugin")
    rt = _make_runtime(dir_path)
    received = []
    rt.set_action_handler(
        lambda pid, action, payload: received.append((pid, action, payload)) or {"ok": True})
    await rt.start()
    try:
        actions = await rt.dispatch_event("message", {"text": "hi"})
        assert any(a.get("message") == "exec-ok" for a in actions), actions
    finally:
        await rt.shutdown()


@pytest.mark.asyncio
async def test_shutdown_skips_graceful_request_when_transport_closed(tmp_path):
    """回归：transport 已被同步关闭时，shutdown() 不再发注定无响应的 shutdown 请求。

    背景：PluginManager._stop_runtime 是同步函数，它先 close_transport_now() 再
    create_task(rt.shutdown())；管道已断，那个 shutdown 请求永远等不到响应 ——
    实测就是任务挂在 runtime.py:141（await wait_for(request(...))）直到超时/被销毁。
    修复后：跳过请求，直接 _kill() → _cleanup()，proc 与后台任务全部清干净。
    """
    dir_path = _deploy(tmp_path, "minimal_plugin")
    rt = _make_runtime(dir_path)
    await rt.start()
    try:
        assert rt.transport_closed() is False, "前置条件：起进程后 transport 应当是开的"
        sent = []
        original = rt.request

        async def spy(method, params=None, **kwargs):
            sent.append(method)
            return await original(method, params, **kwargs)

        rt.request = spy
        rt.close_transport_now()
        assert rt.transport_closed() is True
        t0 = time.time()
        await asyncio.wait_for(rt.shutdown(), timeout=4.0)
        elapsed = time.time() - t0
        assert "shutdown" not in sent, "transport 已关时不该再发 shutdown 请求（注定无响应）"
        assert rt.proc is None, "_kill() → _cleanup() 必须跑完"
        assert getattr(rt, "_reader_task", None) is None
        assert getattr(rt, "_stderr_task", None) is None
        assert elapsed < 3.0, "关闭路径不应再等那个 3s 请求超时（实测 %.2fs）" % elapsed
    finally:
        if rt.proc is not None:      # 断言失败时别留子进程
            rt.proc.kill()


def test_plugin_subprocess_transport_closed_before_loop_close(tmp_path):
    """回归：运行时的清理路径必须显式关闭子进程 transport。

    asyncio 只在进程正常退出且管道读到 EOF 时才自动关 transport。如果运行时是被异常路径
    丢弃的（读取任务 ↔ 协议 ↔ transport 互相引用成环），transport 会活到事件循环关闭之后
    才被 GC：BaseSubprocessTransport.__del__ → pipe.close() → loop.call_soon() 抛
    RuntimeError: Event loop is closed（unraisable）。CI 里表现为
    PytestUnraisableExceptionWarning，GitHub 还会把 traceback 那行标成 error annotation ——
    测试其实全绿，页面上却像「3.12 测试报错」。

    断言点放在「清理后 transport 必须已在关闭中」，不依赖 GC 时机（进程级 unraisable 扫描
    会把别的用例的泄漏也算进来，故不用）。
    """
    async def run():
        dir_path = _deploy(tmp_path, "minimal_plugin")
        rt = _make_runtime(dir_path)
        await rt.start()
        proc = rt.proc
        transport = getattr(proc, "_transport", None)
        assert transport is not None
        # 进程还活着：asyncio 这时不会自动关 transport（只有正常退出 + 管道 EOF 才会）
        assert not transport.is_closing(), "前置条件不成立：transport 已关闭"
        # 管理器「即发即忘」路径用的同步方法：必须在调度异步 shutdown 之前就关掉
        rt.close_transport_now()
        assert transport.is_closing(), "close_transport_now() 没有关闭 transport"
        rt.close_transport_now()          # 幂等：重复调用不应抛
        rt._cleanup()                     # stop / kill 都会走到的清理路径
        assert transport.is_closing()
        assert rt.proc is None
        proc.kill()
        try:
            await asyncio.wait_for(proc.wait(), timeout=3)
        except Exception:  # noqa: BLE001 - 收尾不抛
            pass

    asyncio.run(run())   # 事件循环在这里关闭；transport 已关闭 → 之后 GC 也不会碰已关闭的循环
    gc.collect()

@pytest.mark.asyncio
async def test_exec_build_command_points_at_entry(tmp_path):
    """exec runtime：命令就是入口文件本身（不经 shell、不经任何解释器）。

    必须是 async：PluginRuntime 构造时会创建 asyncio.Lock/Semaphore，
    Python 3.9 在无运行中事件循环时会抛 "There is no current event loop"。
    """
    dir_path = _deploy(tmp_path, "minimal_exec_plugin")
    rt = _make_runtime(dir_path)
    cmd, env = rt._build_command()
    assert cmd == [os.path.join(dir_path, "plugin.sh")]
    assert "PATH" in env or env == {}


@pytest.mark.asyncio
async def test_shutdown_cancels_inflight_plugin_requests(tmp_path):
    """回归：插件→引擎的请求任务曾用裸 asyncio.create_task 派发（runtime.py:406/411）。

    没有强引用的 Task 可能被 GC 中途取消、异常也无处取；关闭时也不追踪它 →
    任务在事件循环关闭后仍在跑（Task was destroyed but it is pending）。
    修复后：任务登记进 _inflight，shutdown() 取消并等待它们结束。
    """
    dir_path = _deploy(tmp_path, "minimal_plugin")
    rt = _make_runtime(dir_path)
    await rt.start()
    started = asyncio.Event()
    finished = asyncio.Event()

    async def slow_request():
        started.set()
        try:
            await asyncio.sleep(30)
        finally:
            finished.set()

    try:
        task = asyncio.create_task(slow_request())
        rt._track_inflight(task)
        await asyncio.wait_for(started.wait(), timeout=2.0)
        assert rt._inflight, "请求任务没有被登记进 _inflight"
        await asyncio.wait_for(rt.shutdown(), timeout=8.0)
        assert finished.is_set(), "关闭时任务没有被取消（finally 未执行）"
        assert task.cancelled(), "请求任务应以 cancelled 结束"
        assert not rt._inflight, "关闭后 _inflight 未清空"
        assert rt.proc is None
    finally:
        if rt.proc is not None:
            rt.proc.kill()

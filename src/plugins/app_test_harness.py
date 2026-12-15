"""app test harness —— `flowerie app test` 的运行时夹具（§6.5）。

## 来源与移植裁决

本模块**移植**自 `tests/sdk/harness.py`（跨语言夹具）的骨架，而不是 import 它：
`src/plugins/` 不得依赖 `tests/`（测试文件不随产线代码发布，且 harness.py 顶部就
import 了 PluginManager / SettingsRepository 这类引擎重型依赖，与本工具「stdlib +
插件进程」的离线目标不符）。移植点（保留了语义、换了实现）：

- 「记录消息的测试端」→ `RecordingEndpoint`：harness.py 的 `CapturingSender` 记录
  引擎代发的消息；这里改为记录**插件 → 引擎**的 action / engine op 请求（内存队列，
  不是真 socket，不做真网络）。
- 「真实插件进程」→ harness.py 的 `Rig` 经 PluginManager 启动；这里**直接复用**
  `PluginRuntime`（`start()` 里的 initialize 握手 / `health_check()` / `shutdown()`
  与 `runtime.py` 完全同源，不重写一遍 select 握手）——harness.py 的
  `standalone_probe` 手写 select 握手是「引擎不在场」时的诊断旁路，工具侧有引擎
  运行时可用，直接复用才是 §6.5 要求的「PluginRuntime 握手与健康检查」复用。
- 「真总线」→ 复用 `PluginRouter` + `PluginBus`（鉴权 / 定向调用 / trace），
  不经 PluginManager 的启用/批准流程（作者工具只跑约定用例，不落库）。
"""
import os
from collections import deque
from typing import Any, Deque, Dict, List

from src.plugins import comm
from src.plugins.manifest import PluginManifest
from src.plugins.permissions import PermissionManager
from src.plugins.router import PluginBus, PluginRouter
from src.plugins.runtime import PluginRuntime

#: 录制端默认回执（记录端不做真分发，只回 ok）
_RECORDER_OK = {"ok": True}


class RecordingEndpoint:
    """记录端：内存队列记录插件进程发来的 action / engine op 请求并回固定应答。

    不是真 socket、不做真网络（§6.5 的「记录消息的测试端」）。
    """

    def __init__(self) -> None:
        self.actions: Deque[Dict[str, Any]] = deque()
        self.engine_ops: Deque[Dict[str, Any]] = deque()
        self.denied_actions: Deque[Dict[str, Any]] = deque()
        self.max_records = 4096

    def _push(self, queue: Deque[Dict[str, Any]], record: Dict[str, Any]) -> None:
        queue.append(record)
        while len(queue) > self.max_records:
            queue.popleft()

    async def handle_action(self, plugin_id: str, action: str,
                            payload: Dict[str, Any]) -> Dict[str, Any]:
        self._push(self.actions, {"plugin_id": plugin_id, "action": action,
                                  "payload": dict(payload or {})})
        return dict(_RECORDER_OK)

    def record_denied_action(self, plugin_id: str, action: str,
                             payload: Dict[str, Any], reason: str) -> None:
        self._push(self.denied_actions, {"plugin_id": plugin_id, "action": action,
                                         "payload": dict(payload or {}),
                                         "reason": str(reason or "permission denied")})

    def record_engine_op(self, plugin_id: str, op: str, args: Dict[str, Any]) -> None:
        self._push(self.engine_ops, {"plugin_id": plugin_id, "op": op,
                                     "args": dict(args or {})})

    def records(self) -> List[Dict[str, Any]]:
        return list(self.actions)


class ComponentProcess:
    """一个组件的真进程：PluginRuntime 句柄 + 握手结果 + 健康检查结果。"""

    def __init__(self, component: str, manifest: PluginManifest, plugin_dir: str):
        self.component = component
        self.manifest = manifest
        self.plugin_dir = plugin_dir
        self.runtime = PluginRuntime(plugin_id=manifest.id, manifest=manifest,
                                     plugin_dir=plugin_dir)
        self.handshake_ok = False
        self.handshake_error = ""
        self.health: Dict[str, Any] = {}
        self.stderr_tail = ""

    async def start(self) -> bool:
        """启动并完成 initialize 握手 + health 检查；失败返回 False（异常已吞成文本）。"""
        try:
            await self.runtime.start()
        except Exception as e:  # noqa: BLE001 - 握手失败是一种结果分类，不是工具异常
            self.handshake_error = "%s: %s" % (type(e).__name__, e)
            self.stderr_tail = self._stderr()
            await self._shutdown_quietly()
            return False
        self.handshake_ok = True
        try:
            self.health = await self.runtime.health_check()
        except Exception as e:  # noqa: BLE001
            self.health = {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
        return True

    def _stderr(self) -> str:
        tail = str(getattr(self.runtime, "_stderr_tail", b"") or b"")
        try:
            return tail.decode("utf-8", errors="replace").strip()[-1200:]
        except Exception:  # noqa: BLE001
            return ""

    async def _shutdown_quietly(self) -> None:
        try:
            await self.runtime.shutdown()
        except Exception:  # noqa: BLE001 - 清理路径不抛
            pass
        finally:
            self.runtime.close_transport_now()


class AppTestRig:
    """一次 `app test` 的运行环境：按需启动组件进程 + 记录端 + PluginBus。

    组件进程按用例引用的组件**按需启动**（省内存）；已启动的复用同一进程。
    关闭时逐个 shutdown + close_transport，保证子进程可靠清理。
    """

    def __init__(self, app_id: str, entry_component: str, app_dir: str = ""):
        self.app_id = app_id
        self.entry_component = entry_component
        self.app_dir = os.path.abspath(app_dir) if app_dir else ""
        self.router = PluginRouter()
        self.bus = PluginBus(self.router)
        self.endpoint = RecordingEndpoint()
        self.processes: Dict[str, ComponentProcess] = {}
        self._approved: Dict[str, List[str]] = {}

    # ---------- 启动 ----------
    async def ensure(self, component: str, manifest: PluginManifest,
                     plugin_dir: str) -> ComponentProcess:
        """启动（或复用）一个组件进程，注册进 Router，注入记录端。"""
        if component in self.processes:
            return self.processes[component]
        proc = ComponentProcess(component, manifest, plugin_dir)

        async def _action_handler(plugin_id: str, action: str,
                                  payload: Dict[str, Any]) -> Dict[str, Any]:
            approved = self.approved_for(component, manifest)
            pm = PermissionManager(approved, "normal")
            if not pm.check(action):
                reason = pm.denied_reason(action)
                self.endpoint.record_denied_action(plugin_id, action, payload, reason)
                return {"ok": False, "denied": True, "error": reason}
            return await self.endpoint.handle_action(plugin_id, action, payload)

        proc.runtime.set_action_handler(_action_handler)
        proc.runtime.set_engine_op_handler(self._make_engine_op_handler(component))
        ok = await proc.start()
        if ok:
            self.router.register(manifest.id, proc.runtime,
                                 runtime_name=manifest.runtime,
                                 version=manifest.version,
                                 protocol_version=proc.runtime.protocol_version or "1")
        self.processes[component] = proc
        return proc

    def _make_engine_op_handler(self, component: str):
        """引擎反向通道：记录请求，并把插件发起的 plugin.call / plugin.emit 经
        PluginBus 真路由（鉴权 / 定向调用 / trace 全部复用总线）。"""

        async def handler(plugin_id: str, op: str, args: Dict[str, Any]) -> Dict[str, Any]:
            self.endpoint.record_engine_op(plugin_id, op, args)
            manifest = self.processes[component].manifest if component in self.processes else None
            approved = self.approved_for(component, manifest) if manifest is not None else []
            if op == "plugin.call" and manifest is not None:
                request = comm.make_request(
                    (args or {}).get("target"), (args or {}).get("method"),
                    (args or {}).get("params"), source=plugin_id,
                    hop_count=int((args or {}).get("hop_count") or 0),
                    trace_id=str((args or {}).get("trace_id") or ""))
                return await self.bus.call(plugin_id, request, approved=list(approved))
            if op == "plugin.emit" and manifest is not None:
                event = comm.make_event(
                    (args or {}).get("name"), (args or {}).get("payload"),
                    hop_count=int((args or {}).get("hop_count") or 0),
                    trace_id=str((args or {}).get("trace_id") or ""))
                return await self.bus.emit(plugin_id, event, approved=list(approved))
            if op == "context.get":
                return {"ok": True, "result": {"plugin_id": plugin_id}}
            return dict(_RECORDER_OK)

        return handler

    def set_approved(self, component: str, approved: List[str]) -> None:
        """记录某组件用例使用的授权集合（默认用组件 manifest 声明的权限）。"""
        self._approved[component] = [str(p) for p in approved]

    def reset_approvals(self) -> None:
        """清空 per-case 授权覆盖（授权集合只作用于声明它的那一条用例）。"""
        self._approved.clear()

    def approved_for(self, component: str, manifest: PluginManifest) -> List[str]:
        approved = self._approved.get(component)
        if approved is None:
            return list(manifest.permissions)
        return list(approved)

    # ---------- 关闭 ----------
    async def shutdown_all(self) -> None:
        """逐个优雅关闭；失败也保证 transport 关闭 + 进程被 kill（不抛）。"""
        for proc in list(self.processes.values()):
            try:
                if proc.handshake_ok:
                    await proc.runtime.shutdown()
            except Exception:  # noqa: BLE001 - 清理路径不抛
                pass
            finally:
                proc.runtime.close_transport_now()
                if proc.runtime.proc is not None and proc.runtime.proc.returncode is None:
                    try:
                        proc.runtime.proc.kill()
                    except (ProcessLookupError, OSError):
                        pass
        self.processes.clear()

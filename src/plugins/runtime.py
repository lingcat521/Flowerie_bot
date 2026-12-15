"""PluginRuntime：插件的子进程运行时（隔离 + 超时 + 崩溃保护）。

管理一个插件子进程（Python：`python3 -I python_runner.py`；Node：`node node_runner.js`），
通过 stdin/stdout JSON-Lines 完成 Plugin API v1 协议交互。

exec runtime：直接执行插件自带入口（编译产物或带 shebang 的脚本），语言不限，
插件自行实现同一套 JSON-Lines 协议，主进程不经 shell、不假设任何语言。

关键不变式：
- 子进程独立：插件无法 import Flowerie 内部类（python -I 隔离模式 + 最小化环境变量，
  环境变量白名单不含任何 API Key / Secret）
- 单次请求有超时（保护级别决定）；超时则杀进程 → 标记 crashed（Flowerie 继续运行）
- 进程异常退出时通过 on_exit 回调通知 PluginManager（标记 unhealthy）
- 输出累计字节超限即杀（资源限制真实生效，不只是文档）
- 读写均加锁串行化（请求与插件 action 响应互不交错）

超出请求数上限时只透露统一错误信息，不泄露额外细节。
"""
import asyncio
import json
import os
import shutil
import sys
import time
from typing import Any, Callable, Dict, List, Optional

from src.plugins.manifest import PluginManifest
from src.plugins.permissions import PermissionManager
from src.plugins.protocol import negotiate_initialize
from src.utils.logging_setup import get_logger

logger = get_logger(__name__)

# 环境变量白名单：插件进程不继承任何 Secret（API Key / Token 全部不注入）。
# LD_LIBRARY_PATH 仅含系统/解释器库目录（不含源码路径），共享库构建的解释器需要它。
# 插件 → Flowerie 的 action 请求使用独立 id 空间（高位偏移），与响应请求 id 永不相撞
_ACTION_ID_BASE = 1_000_000
# 插件并发 action 处理上限（背压：恶意插件不能无限堆积任务）
_MAX_CONCURRENT_ACTIONS = 8

_ENV_WHITELIST = ("PATH", "HOME", "LANG", "TMPDIR", "TEMP", "TMP", "NODE_PATH",
                  "LD_LIBRARY_PATH",
                  # Termux 兼容层（termux-exec）：exec runtime 插件脚本的 shebang 常写
                  # #!/usr/bin/env <lang>，需要 LD_PRELOAD 拦截 execve 并把 /usr/bin
                  # 重写到 $PREFIX/bin；TERMUX_APP__LEGACY_DATA_DIR 是 hook 放行
                  # /data/data 执行路径的依据。非 Termux 环境这些变量为空，透传无副作用。
                  "LD_PRELOAD", "TERMUX_APP__LEGACY_DATA_DIR",
                  # Perl：移动前缀的 Termux 环境里 perl 的 @INC 可能指向不存在的旧路径，
                  # PERL5LIB 让部署方显式补模块搜索路径；常规环境为空，透传无副作用。
                  "PERL5LIB")


class PluginTimeoutError(Exception):
    """插件请求超时（导致插件进程被杀）。"""


class PluginRuntime:
    """单个插件的子进程运行时。"""

    def __init__(self, plugin_id: str, manifest: PluginManifest, plugin_dir: str,
                 protection: str = "normal", on_exit: Optional[Callable[[str, int], None]] = None,
                 timeout_override: Optional[float] = None):
        self.plugin_id = plugin_id
        self.manifest = manifest
        self.plugin_dir = plugin_dir
        self.permissions = PermissionManager([], protection)
        self._limits = PermissionManager.limits(protection)
        if timeout_override is not None and protection != "normal":
            self._limits["event_timeout"] = float(timeout_override)
        self._on_exit = on_exit
        self.proc: Optional[asyncio.subprocess.Process] = None
        self._reader_task: Optional[asyncio.Task] = None
        self._writer_lock = asyncio.Lock()
        self._req_lock = asyncio.Lock()
        self._pending: Dict[int, asyncio.Future] = {}
        self._req_id = 0
        self._shutting_down = False
        self._output_bytes = 0
        self._start_ts = 0.0
        self.last_event_error: str = ""
        self.status = "stopped"  # stopped | starting | running | crashed | unhealthy
        #: 插件间通信的身份（任务书第 4 份 §四）：一个插件进程 = 一个实例；
        #: 多实例托管时由 Manager 显式指定（默认 "0" -> plugin.a#0）
        self.instance_id = "0"
        # Plugin Protocol v1：initialize 协商出的协议版本与插件声明的能力
        self.protocol_version: str = ""
        self.capabilities: set = set()
        self._action_handler: Optional[Callable[[str, str, Dict[str, Any]], Any]] = None
        #: Plugin Protocol v1 反向通道（config / permission / context），由 PluginManager 注入
        self._engine_op_handler: Optional[Callable[[str, str, Dict[str, Any]], Any]] = None
        self._action_sem = asyncio.Semaphore(_MAX_CONCURRENT_ACTIONS)
        self._kill_lock = asyncio.Lock()
        self._exit_notified = False
        self._last_exit_code = 0
        self._forced_exit_reason: Optional[str] = None
        #: 正在处理的「插件→引擎」请求任务（action / engine op）。必须保存引用：
        #: ① 无强引用的 Task 可能被 GC 中途取消、异常也无处取；
        #: ② 关闭时要 cancel 并等它们结束，否则事件循环关闭时报 Task was destroyed。
        self._inflight: set = set()

    # ---------- 生命周期 ----------
    async def start(self) -> None:
        """启动子进程并完成 initialize 握手；失败抛异常（由 Manager 记录状态）。"""
        if self.proc is not None:
            raise RuntimeError(f"plugin {self.plugin_id} already running")
        self.status = "starting"
        self._output_bytes = 0
        self._exit_notified = False
        self._forced_exit_reason = None
        self._last_exit_code = 0
        cmd, env = self._build_command()
        # stdout 行上限与 max_output_bytes 统一：默认 64KiB 的 StreamReader limit 会把
        # 合法的大动作响应（70KB 单行，远低于 256KiB 上限）误判成 output_overflow。
        line_limit = max(int(self._limits["max_output_bytes"]), 64 * 1024)
        self.proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,   # 捕获尾 4KB（诊断 + 日志），不落盘
            env=env,
            cwd=self.plugin_dir,
            limit=line_limit,
        )
        self._start_ts = time.time()
        self._stderr_tail = b""
        self._stderr_task = asyncio.create_task(self._stderr_loop())
        self._reader_task = asyncio.create_task(self._reader_loop())
        try:
            reply = await asyncio.wait_for(
                self.request("initialize", {"context": {
                    "plugin_dir": self.plugin_dir,
                    "data_dir": os.path.join(self.plugin_dir, "data"),
                    "protocol_version": "1",
                    # §四 Plugin Identity：插件进程没有别的途径知道自己的 id
                    # （exec runtime 的入口是任意语言的可执行文件），引擎按连接告诉它
                    "plugin_id": self.plugin_id,
                    "instance_id": self.instance_id,
                }}),
                timeout=self._limits["startup_timeout"],
            )
        except asyncio.TimeoutError:
            self.status = "crashed"
            await self._kill("initialize timeout")
            raise PluginTimeoutError(
                f"plugin {self.plugin_id} initialize 超过 {self._limits['startup_timeout']}s") from None
        except Exception:
            self.status = "crashed"
            await self._kill("initialize failed")
            raise
        ok, why, caps = negotiate_initialize(reply)
        if not ok:
            self.status = "crashed"
            await self._kill("protocol negotiation failed")
            raise RuntimeError(f"plugin {self.plugin_id} 协议协商失败：{why}")
        self.protocol_version = str((reply or {}).get("protocol_version") or "1")
        self.capabilities = set(caps)
        self.status = "running"
        logger.info("plugin_started id=%s runtime=%s protocol=%s capabilities=%d",
                    self.plugin_id, self.manifest.runtime, self.protocol_version,
                    len(self.capabilities), extra={"event": "plugin_lifecycle"})

    def transport_closed(self) -> bool:
        """transport 是否已关闭（或本来就没有）。关闭判定绝不抛。"""
        transport = getattr(self.proc, "_transport", None)
        if transport is None:
            return True
        try:
            return bool(transport.is_closing())
        except Exception:  # noqa: BLE001 - 关闭判定不抛
            return True

    async def shutdown(self, timeout: float = 5.0) -> None:
        """优雅停止：先发 shutdown 请求（插件执行 on_shutdown）→ 等待 → 强制清理。

        transport 已被同步关闭时（无运行中事件循环的兜底路径，或调用方显式关闭）
        **跳过**优雅请求：管道已断，请求不可能有响应，只会白等一个超时再 _kill()。
        """
        self._shutting_down = True
        try:
            if self.proc is not None:
                if not self.transport_closed():
                    try:
                        await asyncio.wait_for(self.request("shutdown", {}, timeout=min(timeout, 3.0)),
                                               timeout=timeout)
                    except Exception:  # noqa: BLE001 - 关闭路径不抛
                        pass
                await self._kill("shutdown")
            await self._drain_inflight()
        finally:
            self._shutting_down = False

    def _track_inflight(self, task) -> None:
        """登记「插件→引擎」请求任务（见 __init__ 里 _inflight 的说明）。"""
        self._inflight.add(task)
        task.add_done_callback(self._inflight.discard)

    async def _drain_inflight(self, timeout: float = 3.0) -> None:
        """取消并等待仍在跑的请求任务（关闭路径；绝不抛）。"""
        pending = [t for t in self._inflight if not t.done()]
        if not pending:
            self._inflight.clear()
            return
        for task in pending:
            task.cancel()
        try:
            await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=timeout)
        except Exception:  # noqa: BLE001 - 关闭路径不抛
            pass
        self._inflight.clear()

    async def _kill(self, reason: str) -> bool:
        """终止子进程并清理；并发调用只执行一次（返回是否由本次调用完成清理）。"""
        async with self._kill_lock:
            if self.proc is None:
                return False
            proc = self.proc
            # transport 已关时 asyncio 收不到子进程退出通知，proc.wait() 可能永远不返回 ——
            # 关闭路径用更短的等待（terminate → kill），不让事件循环关闭被挂住。
            wait_timeout = 0.5 if self.transport_closed() else 3.0
            try:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=wait_timeout)
                except asyncio.TimeoutError:
                    proc.kill()
                    await asyncio.wait_for(proc.wait(), timeout=wait_timeout)
            except Exception:  # noqa: BLE001
                pass
            self._last_exit_code = proc.returncode if proc.returncode is not None else 0
            self._cleanup()
            logger.info("plugin_stopped id=%s reason=%s", self.plugin_id, reason,
                        extra={"event": "plugin_lifecycle"})
            return True

    async def _stderr_loop(self) -> None:
        """收集插件 stderr 尾 4KB（超出丢弃；供崩溃诊断，不落盘）。"""
        try:
            while self.proc is not None and self.proc.stderr is not None:
                chunk = await self.proc.stderr.read(4096)
                if not chunk:
                    break
                self._stderr_tail = (self._stderr_tail + chunk)[-4096:]
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            return

    def _stderr_diagnostic(self) -> str:
        tail = str(getattr(self, "_stderr_tail", b"") or b"")[-4096:]
        try:
            return tail.decode("utf-8", errors="replace").strip()
        except Exception:  # noqa: BLE001
            return ""

    def _cleanup(self) -> None:
        for fut in list(self._pending.values()):
            if not fut.done():
                # 进程退出/被杀：挂起请求明确失败为 ConnectionError（可被调用方降级处理）
                fut.set_exception(ConnectionError(f"plugin {self.plugin_id} process exited"))
        self._pending.clear()
        current = None
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        for task, attr in ((getattr(self, "_reader_task", None), "_reader_task"),
                           (getattr(self, "_stderr_task", None), "_stderr_task")):
            if task is not None and not task.done() and task is not current:
                task.cancel()
            setattr(self, attr, None)
        for task in list(self._inflight):
            if not task.done():
                task.cancel()
        self.close_transport_now()
        self.proc = None

    def close_transport_now(self) -> None:
        """同步关闭子进程 transport（幂等；可在事件循环关闭前随时调用）。

        为什么必须显式关：asyncio 只在「进程正常退出 + 管道读到 EOF」时才自动关 transport。
        一旦运行时是被异常路径直接丢弃的（读取任务 ↔ 协议 ↔ transport 互相引用成环），
        它只能等循环 GC —— 而 GC 可能发生在**事件循环关闭之后**，此时
        BaseSubprocessTransport.__del__ → pipe.close() → loop.call_soon() 会抛
        RuntimeError: Event loop is closed（unraisable；CI 里被 GitHub 标成一行 error）。
        transport.close() 幂等：已关闭时直接返回，因此重复调用安全。
        """
        transport = getattr(self.proc, "_transport", None)
        if transport is None:
            return
        try:
            transport.close()
        except Exception:  # noqa: BLE001 - 清理路径绝不抛
            logger.debug("transport_close_failed id=%s", self.plugin_id)

    # ---------- 命令构造 ----------
    def _build_command(self) -> tuple:
        runner_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "runner")
        env = {k: os.environ.get(k, "") for k in _ENV_WHITELIST if k in os.environ}
        if not env.get("PATH"):
            env["PATH"] = "/usr/bin:/bin"
        # Perl 的 @INC 在二进制里编译写死（Android/Termux 前缀变动后即为旧路径）；
        # PERL5LIB 是唯一能覆盖它的入口。仅当检测到同前缀的 perl5 目录且用户未显式设置时注入，
        # 其它语言与已有配置一律不受影响。
        if not env.get("PERL5LIB"):
            _perl_lib = self._perl_lib_path()
            if _perl_lib:
                env["PERL5LIB"] = _perl_lib
        if self.manifest.runtime == "node":
            node_bin = shutil.which("node") or "node"
            cmd = [node_bin, os.path.join(runner_dir, "node_runner.js"),
                   "--dir", self.plugin_dir, "--entry", self.manifest.entry,
                   "--plugin-id", self.plugin_id]
        elif self.manifest.runtime == "python":
            cmd = [sys.executable, "-I",  # -I：隔离模式（忽略 PYTHONPATH / 用户 site）
                   os.path.join(runner_dir, "python_runner.py"),
                   "--dir", self.plugin_dir, "--entry", self.manifest.entry,
                   "--plugin-id", self.plugin_id]
        elif self.manifest.runtime == "exec":
            # 任意语言：入口文件即进程（编译产物 / 带 shebang 的可执行脚本）。
            # 插件自行实现 Plugin API v1 协议，主进程不假设任何语言、不经 shell。
            entry_path = os.path.abspath(os.path.join(self.plugin_dir, self.manifest.entry))
            self._ensure_executable(entry_path)
            cmd = [entry_path]
            # Android/Termux 等环境没有 /usr/bin/env：`#!/usr/bin/env ruby` 这类 shebang
            # 无法被内核解析，exec 会直接失败。此时退回「解释器绝对路径 + 脚本」的调用形式
            # （解释器从 PATH 里找，找不到就维持原样，让真实错误照常暴露）。
            interp = self._shebang_interpreter(entry_path)
            if interp:
                cmd = [interp, entry_path]
        else:
            raise RuntimeError(f"runtime {self.manifest.runtime} 不适用于子进程")
        return cmd, env

    @staticmethod
    def _perl_lib_path() -> "str | None":
        """返回与本解释器同前缀的 perl5 模块目录（供 PERL5LIB）；不存在则 None。"""
        try:
            perl_bin = shutil.which("perl")
        except Exception:  # noqa: BLE001 - 探测失败不影响插件启动
            return None
        if not perl_bin:
            return None
        prefix = os.path.dirname(os.path.dirname(os.path.realpath(perl_bin)))
        candidates = []
        lib5 = os.path.join(prefix, "lib", "perl5")
        if not os.path.isdir(lib5):
            return None
        for version in sorted(os.listdir(lib5), reverse=True):
            vdir = os.path.join(lib5, version)
            if not os.path.isdir(vdir):
                continue
            for sub in sorted(os.listdir(vdir)):
                subdir = os.path.join(vdir, sub)
                if os.path.isdir(subdir):
                    candidates.append(subdir)
            candidates.append(vdir)
        site = os.path.join(lib5, "site_perl")
        if os.path.isdir(site):
            for version in sorted(os.listdir(site), reverse=True):
                sdir = os.path.join(site, version)
                if os.path.isdir(sdir):
                    for sub in sorted(os.listdir(sdir)):
                        subdir = os.path.join(sdir, sub)
                        if os.path.isdir(subdir):
                            candidates.append(subdir)
                    candidates.append(sdir)
        return os.pathsep.join(candidates) if candidates else None

    @staticmethod
    def _shebang_interpreter(entry_path: str) -> "str | None":
        """shebang 为 `#!/usr/bin/env X` 但 `/usr/bin/env` 不存在时，返回 X 的绝对路径。

        Android / Termux / 精简容器里通常没有 `/usr/bin/env`，内核无法解析这类 shebang；
        返回解释器路径让调用方改成 `[解释器, 脚本]`，行为与 POSIX 环境一致。
        """
        import shutil

        try:
            with open(entry_path, "rb") as f:
                head = f.read(256)
        except OSError:
            return None
        if not head.startswith(b"#!"):
            return None
        first_line = head.split(b"\n", 1)[0][2:].strip()
        if not first_line:
            return None
        parts = first_line.decode("utf-8", "replace").split()
        if not parts:
            return None
        env_path = parts[0]
        # 只在 env 形式且该 env 确实不存在时介入；其它解释器路径交给内核
        if os.path.basename(env_path) != "env" or os.path.exists(env_path):
            return None
        if len(parts) < 2:
            return None
        return shutil.which(parts[1])

    @staticmethod
    def _ensure_executable(entry_path: str) -> None:
        """exec runtime：保证入口可执行（ZIP 解包不保留 Unix 执行位；Windows 无此概念）。"""
        if os.name == "nt":
            return
        try:
            mode = os.stat(entry_path).st_mode
            if not (mode & 0o111):
                os.chmod(entry_path, mode | 0o755)
        except OSError:
            # 权限/文件系统异常留给启动阶段的真实错误呈现，不在这里吞掉语义
            logger.warning("plugin_chmod_failed path=%s", entry_path,
                           extra={"event": "plugin_lifecycle"})

    # ---------- 协议 ----------
    async def _write(self, obj: Dict[str, Any]) -> None:
        if self.proc is None or self.proc.stdin is None:
            return
        data = json.dumps(obj, ensure_ascii=False) + "\n"
        async with self._writer_lock:
            try:
                self.proc.stdin.write(data.encode("utf-8"))
                await self.proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                logging_runtime_conn_lost(self.plugin_id)

    @property
    def runtime_name(self) -> str:
        """清单里的运行时名（python/node/exec/...）—— 插件间通信身份字段之一（§四）。"""
        return str(getattr(self.manifest, "runtime", "") or "")

    async def request(self, method: str, params: Optional[Dict[str, Any]] = None,
                      timeout: Optional[float] = None,
                      kill_on_timeout: bool = True) -> Dict[str, Any]:
        """发送请求并等待响应（默认用事件超时；超时杀进程）。

        kill_on_timeout=False 供插件间调用使用：一次慢调用不该升级成一次插件崩溃
        （插件间调用有自己的超时语义，见 router.PluginBus._deliver）。
        """
        if self.proc is None:
            raise RuntimeError(f"plugin {self.plugin_id} 未启动")
        timeout = timeout if timeout is not None else self._limits["event_timeout"]
        async with self._req_lock:
            return await self._request_now(method, params, timeout, kill_on_timeout)

    async def _request_now(self, method: str, params: Optional[Dict[str, Any]],
                           timeout: float, kill_on_timeout: bool = True) -> Dict[str, Any]:
        """真正的收发（**不持串行锁**）：调用方决定要不要串行化。

        为什么插件间调用必须能并发：插件是可重入的 —— B 正在处理引擎投递的一个请求，
        同时 A 又调用 B。若这里仍然串行化，引擎第二次向 B 投递时会排在第一次后面，
        整条链路就会卡到超时（实测：A->B->A 的回环从 PLUGIN_CALL_LOOP 退化成 TIMEOUT）。
        并发是安全的：请求用自增 id 区分，响应按 id 派发，写通道另有 _writer_lock 保护。
        """
        self._req_id += 1
        req_id = self._req_id
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._pending[req_id] = fut
        try:
            await self._write({"id": req_id, "method": method, "params": params or {}})
            try:
                result = await asyncio.wait_for(fut, timeout=timeout)
            except asyncio.TimeoutError:
                if kill_on_timeout:
                    self._forced_exit_reason = "timeout"
                    await self._kill("timeout")
                    self.status = "crashed"
                    self._notify_exit("timeout", self._last_exit_code)
                raise PluginTimeoutError(
                    f"plugin {self.plugin_id} {method} 超过 {timeout}s（已终止）") from None
        finally:
            self._pending.pop(req_id, None)
        if isinstance(result, dict) and result.get("error"):
            raise RuntimeError(f"plugin {self.plugin_id} {method} 返回错误: {result['error']}")
        payload_out = result.get("result") if isinstance(result, dict) else None
        return payload_out if isinstance(payload_out, dict) else {}

    async def comm_request(self, method: str, params: Dict[str, Any],
                           timeout: float = 5.0) -> Dict[str, Any]:
        """插件间通信投递（PluginBus 专用）：CALL / EVENT / CANCEL 三种方法共用一条通道。

        - 与普通请求走**同一套** JSON-Lines 协议与同一把写锁（不新造通道，§二十五 同理）；
        - 超时**不杀进程**：把 PluginTimeoutError 翻成 asyncio.TimeoutError 交给 Bus 处理。
        """
        if self.proc is None:
            raise ConnectionError("plugin %s 未启动" % self.plugin_id)
        try:
            # 不持串行锁：见 _request_now 的说明（插件必须可重入，否则 A->B->A 会死等）
            return await self._request_now(method, params, timeout, kill_on_timeout=False)
        except PluginTimeoutError:
            raise asyncio.TimeoutError() from None

    async def dispatch_event(self, event: str, payload: Dict[str, Any]) -> List[Dict[str, Any]]:
        """投递事件，返回插件动作列表（已截断到上限）。"""
        self.last_event_error = ""
        try:
            result = await self.request("event", {"event": event, "payload": payload})
        except (PluginTimeoutError, RuntimeError, ConnectionError):
            self.status = "crashed"
            raise
        err = result.get("error") or result.get("hook_error")
        if err:
            self.last_event_error = str(err)
            logger.warning("plugin_event_hook_error id=%s event=%s reason=%s",
                           self.plugin_id, event, self.last_event_error[:300],
                           extra={"event": "plugin_error"})
        actions = result.get("actions") or []
        max_actions = int(self._limits["max_actions"])
        if isinstance(actions, list) and len(actions) > max_actions:
            logger.warning("plugin_actions_truncated id=%s got=%d max=%d",
                           self.plugin_id, len(actions), max_actions,
                           extra={"event": "plugin_truncated"})
            actions = actions[:max_actions]
        return actions if isinstance(actions, list) else []

    # ---------- 插件运行期请求（action）路由 ----------
    def set_action_handler(self, handler: Callable[[str, str, Dict[str, Any]], Any]) -> None:
        """注入 action 处理器（由 PluginManager 实现：权限检查 + 真实副作用）。"""
        self._action_handler = handler

    def set_engine_op_handler(self, handler: Callable[[str, str, Dict[str, Any]], Any]) -> None:
        """注入 engine op 处理器（Plugin Protocol v1 反向通道：config / permission / context）。"""
        self._engine_op_handler = handler

    def supports(self, method: str) -> bool:
        """插件是否声明支持某个**可选**方法（引擎据此避免调用未声明的能力）。"""
        return method in self.capabilities

    async def _reader_loop(self) -> None:
        """读 stdout：解析响应行 / 插件 action 请求。异常/超限退出 → 杀进程 + on_exit 通知。"""
        reason = "process_exit"
        exit_code = 0
        try:
            while self.proc is not None and self.proc.stdout is not None:
                try:
                    raw = await self.proc.stdout.readline()
                except ValueError:
                    reason = "output_overflow"
                    break
                if not raw:
                    break
                self._output_bytes += len(raw)
                if self._output_bytes > self._limits["max_output_bytes"]:
                    reason = "output_overflow"
                    break
                try:
                    msg = json.loads(raw.decode("utf-8", errors="replace"))
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                msg_id = msg.get("id")
                # 插件 → Flowerie 的 action 请求优先判定（动作 id 独立命名空间：
                # 插件侧 action id 从 _ACTION_ID_BASE 起，绝不与响应请求 id 相撞）
                if msg.get("method") == "action" and self._action_handler is not None:
                    await self._action_sem.acquire()
                    self._track_inflight(asyncio.create_task(self._handle_action_line_sem(msg)))
                    continue
                if msg.get("method") == "engine":
                    # Plugin Protocol v1 反向通道（config / permission / context）
                    await self._action_sem.acquire()
                    self._track_inflight(asyncio.create_task(self._handle_engine_op_sem(msg)))
                    continue
                if isinstance(msg_id, int) and msg_id in self._pending:
                    fut = self._pending[msg_id]
                    if not fut.done():
                        fut.set_result(msg)
                    continue
        except asyncio.CancelledError:
            return
        except Exception:  # noqa: BLE001 - 读循环自身异常：视为连接断开
            reason = "reader_error"
        finally:
            if not self._shutting_down and self.proc is not None:
                proc = self.proc
                exit_code = proc.returncode if proc.returncode is not None else 0
                self.status = "crashed"
                log_reason = "output_overflow" if reason == "output_overflow" else reason
                if reason == "output_overflow":
                    logger.error("plugin_output_overflow id=%s bytes=%d（已终止）",
                                 self.plugin_id, self._output_bytes,
                                 extra={"event": "plugin_crash"})
                reason_out = "output_overflow" if reason == "output_overflow" else (
                    "process_exit" if reason == "process_exit" else reason)
                if self._forced_exit_reason:
                    reason_out = self._forced_exit_reason
                owned = await self._kill(reason)
                if owned:
                    self._notify_exit(reason_out, exit_code if reason_out != "output_overflow" else 0)
                logger.debug("plugin_reader_exit id=%s reason=%s code=%s",
                             self.plugin_id, log_reason, exit_code)

    async def _handle_engine_op_sem(self, msg: Dict[str, Any]) -> None:
        try:
            await self._handle_engine_op(msg)
        finally:
            self._action_sem.release()

    async def _handle_engine_op(self, msg: Dict[str, Any]) -> None:
        """Plugin Protocol v1 反向通道：插件 → 引擎（config / permission / context）。"""
        req_id = msg.get("id")
        params = msg.get("params") or {}
        op = str(params.get("op") or "")
        args = params.get("args") if isinstance(params.get("args"), dict) else {}
        try:
            if self._engine_op_handler is None:
                result = {"ok": False, "error": "no engine op handler"}
            else:
                result = await self._engine_op_handler(self.plugin_id, op, args)
                if not isinstance(result, dict):
                    result = {"ok": False, "error": "invalid op result"}
        except Exception as e:  # noqa: BLE001 - op 异常反馈插件，不杀进程
            result = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        await self._write({"id": req_id, "result": result})

    async def _handle_action_line_sem(self, msg: Dict[str, Any]) -> None:
        """带并发签名的 action 处理（防止插件刷请求堆积主进程任务）。"""
        try:
            await self._handle_action_line(msg)
        finally:
            self._action_sem.release()

    async def _handle_action_line(self, msg: Dict[str, Any]) -> None:
        """执行插件 action 请求并把结果写回插件（响应与请求互不阻塞）。"""
        req_id = msg.get("id")
        params = msg.get("params") or {}
        action = str(params.get("action") or "")
        payload = params.get("payload") if isinstance(params.get("payload"), dict) else {}
        try:
            if self._action_handler is None:
                result = {"ok": False, "error": "no action handler"}
            else:
                result = await self._action_handler(self.plugin_id, action, payload)
                if not isinstance(result, dict):
                    result = {"ok": False, "error": "invalid action result"}
        except Exception as e:  # noqa: BLE001 - 动作异常反馈插件，不杀进程
            result = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        await self._write({"id": req_id, "result": result})

    def _notify_exit(self, reason: str, code: int) -> None:
        if self._exit_notified:
            return
        self._exit_notified = True
        diag = self._stderr_diagnostic()
        if diag:
            logger.warning("plugin_stderr id=%s reason=%s code=%s stderr=%s",
                           self.plugin_id, reason, code, diag[:500],
                           extra={"event": "plugin_crash"})
        if self._on_exit is not None:
            try:
                self._on_exit(self.plugin_id, reason, code)
            except Exception:  # noqa: BLE001
                pass

    @property
    def healthy(self) -> bool:
        return self.status == "running"

    async def health_check(self) -> Dict[str, Any]:
        try:
            result = await self.request("health", {}, timeout=5.0)
            return {"ok": bool(result.get("ok", True)), "status": self.status}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "status": self.status, "error": type(e).__name__}


def logging_runtime_conn_lost(plugin_id: str) -> None:
    logger.warning("plugin_conn_lost id=%s", plugin_id, extra={"event": "plugin_crash"})

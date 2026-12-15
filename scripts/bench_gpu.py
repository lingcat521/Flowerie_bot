"""花璃 GPU 亲和性检查：证明目标服务端进程完全不接触 GPU。

为什么需要这个脚本：
  Linux 的 /proc/<pid> 没有「进程级 GPU 占用」（GPU 是全局资源），
  所以无法直接测「花璃用了多少 GPU」。但可以反过来证明：**根本没有 GPU 调用路径**。

检查四个层面：
  1. 代码层   —— 源码里是否引用图形库（cairo / skia / opengl / vulkan / webgl）
  2. 链接层   —— 目标进程加载的 .so 里是否有 libGL / libEGL / libGLESv2 / libvulkan
  3. 驱动层   —— 目标进程是否打开了 GPU 设备节点（/dev/mali*、/dev/kgsl*、/dev/dri*）
  4. 线程层   —— 目标进程是否有渲染线程（GPU 驱动通常起 RenderThread / gpu-worker）

用法：
    python3 scripts/bench_gpu.py --pid <Flowerie 服务进程 PID>   # 对正在运行的服务采样
    python3 scripts/bench_gpu.py --pid <PID> --json
    python3 scripts/bench_gpu.py                           # 不传 --pid 时只检查本脚本进程（仅供自检）

退出码：0 = 目标进程零 GPU 路径；1 = 发现 GPU 使用；2 = 目标进程不存在/无权读取等采样失败。
目标进程的 /proc/<pid>/maps/fd/task 需要可读（同用户运行；Termux/Android 跨 UID 可能无权限）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

# 图形栈相关库名（命中任一即说明进程可能用 GPU）
GPU_LIBS = (
    "libGL.so", "libGLX", "libEGL", "libGLESv2", "libvulkan",
    "libcairo", "libskia", "libgbm", "libdrm", "libwayland-client",
    "libX11", "libxcb",
)

# GPU 设备节点
GPU_DEVICES = (
    "/dev/mali0", "/dev/mali", "/dev/kgsl-3d0", "/dev/dri/card0",
    "/dev/dri/renderD128", "/dev/nvidia0", "/dev/vchiq", "/dev/vcsm",
)

# 渲染线程名特征
RENDER_THREADS = ("render", "gpu", "gl_", "vulkan", "skia")


class ProbeError(RuntimeError):
    """目标进程不可采样（不存在 / 已退出 / 无权限）。"""


def _resolve_pid(pid):
    if pid is None:
        return os.getpid()
    try:
        pid = int(pid)
    except (TypeError, ValueError) as exc:
        raise ProbeError(f"无效的 PID: {pid!r}") from exc
    if pid <= 0:
        raise ProbeError(f"无效的 PID: {pid}")
    if not os.path.isdir(f"/proc/{pid}"):
        raise ProbeError(f"目标进程 {pid} 不存在或已退出（/proc/{pid} 不可用）")
    return pid


def check_code(root):
    """代码层：在 src/ 里搜图形库引用。"""
    hits = []
    pat = re.compile(
        r"\b(cairo|skia|opengl|opengles|webgl|vulkan|pygame|moderngl|glfw|"
        r"PyQt|PySide|gtk|tkinter|matplotlib\.pyplot)\b", re.I)
    for dirpath, _dirnames, filenames in os.walk(root):
        if any(x in dirpath for x in (".git", "__pycache__", "/data", "/logs",
                                    "/scripts", "/docs", "/tests", "/examples")):
            continue
        for fn in filenames:
            if not fn.endswith((".py", ".html", ".css")):
                continue
            p = os.path.join(dirpath, fn)
            try:
                txt = open(p, encoding="utf-8", errors="ignore").read()
            except Exception:
                continue
            for m in pat.finditer(txt):
                line = txt[:m.start()].count("\n") + 1
                hits.append({
                    "file": p.replace(root + "/", ""),
                    "line": line,
                    "token": m.group(0),
                })
    return hits


def check_links(pid=None):
    """链接层：读 /proc/<pid>/maps 找目标进程已加载的图形库。"""
    pid = _resolve_pid(pid)
    path = f"/proc/{pid}/maps"
    found = []
    try:
        with open(path, encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                for lib in GPU_LIBS:
                    if lib in line:
                        parts = line.split()
                        mapped = parts[-1] if len(parts) > 5 else line.strip()
                        found.append({"lib": lib, "path": mapped})
                        break
    except FileNotFoundError as exc:
        raise ProbeError(f"目标进程 {pid} 不存在或已退出（无法读取 {path}）") from exc
    except PermissionError as exc:
        raise ProbeError(f"无权读取 {path}（目标进程可能属于其他用户）") from exc
    except OSError as exc:
        raise ProbeError(f"读取 {path} 失败: {exc}") from exc
    # 去重
    seen, uniq = set(), []
    for h in found:
        if h["lib"] not in seen:
            seen.add(h["lib"])
            uniq.append(h)
    return uniq


def _is_gpu_device_target(target):
    return (target in GPU_DEVICES or target.startswith("/dev/dri/")
            or target.startswith("/dev/mali") or target.startswith("/dev/kgsl"))


def check_devices(pid=None):
    """驱动层：GPU 设备节点是否存在且被目标进程打开。"""
    pid = _resolve_pid(pid)
    present = [d for d in GPU_DEVICES if os.path.exists(d)]
    opened = []
    fd_dir = f"/proc/{pid}/fd"
    try:
        fds = os.listdir(fd_dir)
    except FileNotFoundError as exc:
        raise ProbeError(f"目标进程 {pid} 不存在或已退出（无法读取 {fd_dir}）") from exc
    except PermissionError as exc:
        raise ProbeError(f"无权读取 {fd_dir}（目标进程可能属于其他用户）") from exc
    except OSError as exc:
        raise ProbeError(f"读取 {fd_dir} 失败: {exc}") from exc
    for fd in fds:
        try:
            target = os.readlink(f"{fd_dir}/{fd}")
        except OSError:
            continue
        if _is_gpu_device_target(target):
            opened.append(target)
    return present, sorted(set(opened))


def check_threads(pid=None):
    """线程层：找目标进程的渲染线程。"""
    pid = _resolve_pid(pid)
    task_dir = f"/proc/{pid}/task"
    threads = []
    try:
        tids = os.listdir(task_dir)
    except FileNotFoundError as exc:
        raise ProbeError(f"目标进程 {pid} 不存在或已退出（无法读取 {task_dir}）") from exc
    except PermissionError as exc:
        raise ProbeError(f"无权读取 {task_dir}（目标进程可能属于其他用户）") from exc
    except OSError as exc:
        raise ProbeError(f"读取 {task_dir} 失败: {exc}") from exc
    for tid in tids:
        try:
            name = open(f"{task_dir}/{tid}/comm", encoding="utf-8").read().strip()
        except Exception:
            continue
        threads.append({"tid": tid, "name": name})
    suspicious = [t for t in threads
                  if any(k in t["name"].lower() for k in RENDER_THREADS)]
    return threads, suspicious


def main(argv=None):
    ap = argparse.ArgumentParser(description="花璃 GPU 亲和性检查（可指定服务进程 --pid）")
    ap.add_argument("--pid", type=int, default=None,
                    help="目标 Flowerie 服务进程 PID；省略时只检查本脚本进程")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--root", default=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    args = ap.parse_args(argv)

    sampled_self = args.pid is None
    target_pid = args.pid if args.pid is not None else os.getpid()
    try:
        links = check_links(target_pid)
        devices_present, devices_opened = check_devices(target_pid)
        threads, render_threads = check_threads(target_pid)
    except ProbeError as exc:
        if args.json:
            print(json.dumps({
                "verdict": "采样失败",
                "target_pid": target_pid,
                "sampled_self": sampled_self,
                "error": str(exc),
            }, ensure_ascii=False, indent=2))
        print(f"[error] {exc}", file=sys.stderr)
        return 2

    code_hits = check_code(args.root)
    gpu_used = bool(code_hits or links or devices_opened or render_threads)
    verdict = "存在 GPU 使用" if gpu_used else "GPU 零路径"

    result = {
        "target_pid": target_pid,
        "sampled_self": sampled_self,
        "verdict": verdict,
        "code_references": code_hits,
        "loaded_gpu_libs": links,
        "gpu_devices_present": devices_present,
        "gpu_devices_opened": devices_opened,
        "thread_count": len(threads),
        "render_threads": render_threads,
    }
    exit_code = 1 if gpu_used else 0

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return exit_code

    print("=" * 76)
    print("花璃 GPU 亲和性检查")
    print("=" * 76)
    print()
    print(f"目标进程：PID {target_pid}" + ("（本脚本自身；未指定 --pid）" if sampled_self else ""))
    print()
    print(f"[1] 代码层 —— 图形库引用：{len(code_hits)} 处")
    if code_hits:
        for h in code_hits[:10]:
            print(f"      {h['file']}:{h['line']}  {h['token']}")
    else:
        print("      无（源码里没有 cairo / skia / opengl / vulkan / webgl 等）")
    print()
    print(f"[2] 链接层 —— 目标进程已加载的图形库：{len(links)} 个")
    if links:
        for h in links:
            print(f"      {h['lib']}  {h['path'][:60]}")
    else:
        print("      无（进程没加载 libGL / libEGL / libGLESv2 / libvulkan / libcairo）")
    print()
    print("[3] 驱动层 —— GPU 设备节点")
    print(f"      系统存在: {devices_present or '无'}")
    print(f"      目标进程打开: {devices_opened or '无'}")
    print()
    print(f"[4] 线程层 —— 共 {len(threads)} 个线程，渲染线程 {len(render_threads)} 个")
    if render_threads:
        for t in render_threads:
            print(f"      tid={t['tid']} name={t['name']}")
    else:
        names = ", ".join(t["name"] for t in threads[:6])
        print(f"      线程名: {names}")
    print()
    print("=" * 76)
    print(f"结论：{verdict}")
    print("=" * 76)
    if sampled_self:
        print()
        print("注意：未指定 --pid，本次只检查了本脚本进程；")
        print("      要证明 Flowerie 服务进程零 GPU 路径，请在服务运行时传 --pid <服务PID>。")
    print()
    print("说明：Linux 没有「进程级 GPU 占用」统计（GPU 是全局资源），")
    print("      所以无法直接测「花璃用了多少 GPU」。但上面四项任一命中即说明可能用 GPU；")
    print("      全部为零 = 目标进程根本没有 GPU 调用路径，GPU 占用恒为 0。")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())

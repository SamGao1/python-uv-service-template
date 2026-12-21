"""服务器性能采样与推理请求指标（CPU/内存/GPU + scheduler/RPS/延迟分位）。"""
from __future__ import annotations

import asyncio
import copy
import ctypes
import logging
import math
import os
import platform
import shutil
import socket
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

logger = logging.getLogger("service_admin.monitor")


def _find_nvidia_smi() -> str | None:
    candidates = [os.getenv("NVIDIA_SMI"), shutil.which("nvidia-smi"),
                  r"C:\Windows\System32\nvidia-smi.exe",
                  r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe",
                  "/usr/bin/nvidia-smi", "/usr/local/nvidia/bin/nvidia-smi"]
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return candidate
    return None


class SystemSampler:
    """只用标准库读取系统指标；GPU 指标优先走本机 nvidia-smi。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._prev_cpu: tuple[float, float] | None = None
        self._gpu_cache_ts = 0.0
        self._gpu_cache: list[dict] = []
        self._nvidia_smi = _find_nvidia_smi()
        self._gpu_checked = False

    # ------------------------------------------------------------------ CPU / 内存
    def _cpu_percent(self) -> float:
        try:
            if os.name == "nt":
                class FILETIME(ctypes.Structure):
                    _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]

                idle, kernel, user = FILETIME(), FILETIME(), FILETIME()
                if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
                    return 0.0
                to_int = lambda ft: (ft.dwHighDateTime << 32) | ft.dwLowDateTime  # noqa: E731
                idle_v, total_v = to_int(idle), to_int(kernel) + to_int(user)
            else:
                stat = Path("/proc/stat")
                if not stat.exists():
                    return 0.0
                fields = stat.read_text(encoding="utf-8").splitlines()[0].split()[1:]
                values = [int(value) for value in fields[:8]]
                idle_v = values[3] + (values[4] if len(values) > 4 else 0)
                total_v = sum(values)
            if self._prev_cpu is None:
                self._prev_cpu = (idle_v, total_v)
                return 0.0
            prev_idle, prev_total = self._prev_cpu
            self._prev_cpu = (idle_v, total_v)
            delta_total = total_v - prev_total
            delta_idle = idle_v - prev_idle
            if delta_total <= 0:
                return 0.0
            return round(max(0.0, min(100.0, (1.0 - delta_idle / delta_total) * 100.0)), 1)
        except Exception:  # noqa: BLE001
            return 0.0

    def _memory(self) -> dict:
        try:
            if os.name == "nt":
                class MEMORYSTATUSEX(ctypes.Structure):
                    _fields_ = [
                        ("dwLength", ctypes.c_uint32), ("dwMemoryLoad", ctypes.c_uint32),
                        ("ullTotalPhys", ctypes.c_uint64), ("ullAvailPhys", ctypes.c_uint64),
                        ("ullTotalPageFile", ctypes.c_uint64), ("ullAvailPageFile", ctypes.c_uint64),
                        ("ullTotalVirtual", ctypes.c_uint64), ("ullAvailVirtual", ctypes.c_uint64),
                        ("ullAvailExtendedVirtual", ctypes.c_uint64),
                    ]

                status = MEMORYSTATUSEX()
                status.dwLength = ctypes.sizeof(status)
                if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                    return {"used_mb": 0.0, "total_mb": 0.0, "percent": 0.0}
                total, available = status.ullTotalPhys, status.ullAvailPhys
            else:
                info: dict[str, int] = {}
                for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
                    key, _, rest = line.partition(":")
                    parts = rest.strip().split()
                    if parts:
                        info[key] = int(parts[0]) * 1024
                total = info.get("MemTotal", 0)
                available = info.get("MemAvailable")
                if available is None:
                    available = (info.get("MemFree", 0) + info.get("Buffers", 0) + info.get("Cached", 0))
            used = max(0, total - available)
            return {
                "used_mb": round(used / 1024 / 1024, 1),
                "total_mb": round(total / 1024 / 1024, 1),
                "percent": round(used / total * 100, 1) if total else 0.0,
            }
        except Exception:  # noqa: BLE001
            return {"used_mb": 0.0, "total_mb": 0.0, "percent": 0.0}

    def _process_rss_mb(self) -> float | None:
        try:
            if os.name == "nt":
                class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                    _fields_ = [
                        ("cb", ctypes.c_uint32), ("PageFaultCount", ctypes.c_uint32),
                        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
                    ]

                counters = PROCESS_MEMORY_COUNTERS()
                counters.cb = ctypes.sizeof(counters)
                kernel32 = ctypes.windll.kernel32
                kernel32.GetCurrentProcess.restype = ctypes.c_void_p
                handle = kernel32.GetCurrentProcess()
                psapi = ctypes.windll.psapi
                psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32]
                psapi.GetProcessMemoryInfo.restype = ctypes.c_int
                ok = psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb)
                return round(counters.WorkingSetSize / 1024 / 1024, 1) if ok else None
            statm = Path("/proc/self/statm").read_text(encoding="utf-8").split()
            return round(int(statm[1]) * os.sysconf("SC_PAGE_SIZE") / 1024 / 1024, 1)
        except Exception:  # noqa: BLE001
            return None

    # ------------------------------------------------------------------ GPU
    def _gpus(self) -> list[dict]:
        now = time.time()
        if now - self._gpu_cache_ts < 1.5:
            return copy.deepcopy(self._gpu_cache)
        if not self._gpu_checked:
            self._gpu_checked = True
            if self._nvidia_smi is None:
                self._nvidia_smi = _find_nvidia_smi()
        self._gpu_cache_ts = now
        if not self._nvidia_smi:
            self._gpu_cache = []
            return []
        command = [self._nvidia_smi, "--query-gpu=index,name,utilization.gpu,memory.used,memory.total,"
                                    "temperature.gpu,power.draw,power.limit", "--format=csv,noheader,nounits"]
        kwargs: dict = {"capture_output": True, "text": True, "timeout": 2.0}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            output = subprocess.run(command, **kwargs).stdout
        except Exception as exc:  # noqa: BLE001
            logger.debug("nvidia-smi 采样失败：%s", exc)
            self._gpu_cache = []
            return []
        gpus = []
        for line in output.splitlines():
            parts = [part.strip() for part in line.split(",")]
            if len(parts) < 8:
                continue

            def num(value: str) -> float | None:
                try:
                    return float(value)
                except ValueError:
                    return None

            try:
                index = int(float(parts[0]))
            except ValueError:
                continue
            used, total = num(parts[3]), num(parts[4])
            gpus.append({
                "index": index,
                "name": parts[1],
                "utilization": num(parts[2]),
                "memory_used_mb": used,
                "memory_total_mb": total,
                "memory_percent": round(used / total * 100, 1) if used is not None and total else None,
                "temperature_c": num(parts[5]),
                "power_w": num(parts[6]),
                "power_limit_w": num(parts[7]),
            })
        self._gpu_cache = gpus
        return copy.deepcopy(gpus)

    # ------------------------------------------------------------------ 采样
    def sample(self) -> dict:
        with self._lock:
            memory = self._memory()
            return {
                "ts": time.time(),
                "cpu_percent": self._cpu_percent(),
                "memory": memory,
                "gpus": self._gpus(),
                "host": {
                    "hostname": socket.gethostname(),
                    "platform": platform.platform(),
                    "cpu_count": os.cpu_count() or 1,
                },
                "process": {
                    "pid": os.getpid(),
                    "rss_mb": self._process_rss_mb(),
                },
            }


def _percentile(sorted_values: list[float], ratio: float) -> float | None:
    if not sorted_values:
        return None
    index = max(0, min(len(sorted_values) - 1, int(math.ceil(ratio * len(sorted_values))) - 1))
    return round(sorted_values[index], 2)


class RequestMetrics:
    def __init__(self, window_s: float = 30.0, max_latency: int = 2000):
        self.window_s = float(window_s)
        self._lock = threading.Lock()
        self._latencies: deque[float] = deque(maxlen=max_latency)
        self._completed: deque[float] = deque()
        self._in_flight = 0
        self._total = 0
        self._errors = 0
        self._items = 0

    def begin(self) -> None:
        with self._lock:
            self._in_flight += 1

    def end(self, started: float, ok: bool, items: int = 1) -> None:
        elapsed_ms = (time.perf_counter() - started) * 1000
        now = time.time()
        with self._lock:
            self._in_flight = max(0, self._in_flight - 1)
            self._total += 1
            self._items += int(items)
            if not ok:
                self._errors += 1
            self._latencies.append(elapsed_ms)
            self._completed.append(now)
            self._prune(now)

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_s
        while self._completed and self._completed[0] < cutoff:
            self._completed.popleft()

    def rps(self) -> float:
        with self._lock:
            self._prune(time.time())
            return round(len(self._completed) / self.window_s, 2)

    def snapshot(self) -> dict:
        now = time.time()
        with self._lock:
            self._prune(now)
            values = sorted(self._latencies)
            rps = round(len(self._completed) / self.window_s, 2)
            return {
                "total": self._total,
                "errors": self._errors,
                "items": self._items,
                "in_flight": self._in_flight,
                "rps": rps,
                "window_s": self.window_s,
                "latency_ms": {
                    "p50": _percentile(values, 0.50),
                    "p95": _percentile(values, 0.95),
                    "avg": round(sum(values) / len(values), 2) if values else None,
                    "samples": len(values),
                },
            }


class PerformanceMonitor:
    """后台采样系统性能；stats_provider 可选地返回调度器/工作池统计（queued/running）。"""

    def __init__(self, stats_provider=None, metrics: RequestMetrics | None = None, *,
                 interval: float = 2.0, history_size: int = 60, started_at: float | None = None):
        self.stats_provider = stats_provider
        self.metrics = metrics or RequestMetrics()
        self.interval = max(0.5, float(interval))
        self.started_at = started_at or time.time()
        self._sampler = SystemSampler()
        self._history: deque[dict] = deque(maxlen=max(1, int(history_size)))
        self._task: asyncio.Task | None = None
        self._system: dict | None = None
        self._lock = threading.Lock()

    async def start(self) -> None:
        self._system = await asyncio.to_thread(self._sampler.sample)
        self._append_history()
        self._task = asyncio.create_task(self._run(), name="service-admin-monitor")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self.interval)
            try:
                sample = await asyncio.to_thread(self._sampler.sample)
                self._system = sample
                self._append_history()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.exception("性能采样失败")

    def _append_history(self) -> None:
        if self._system is None:
            return
        gpus = self._system.get("gpus") or []
        gpu = gpus[0] if gpus else {}
        stats: dict = {}
        if callable(self.stats_provider):
            try:
                value = self.stats_provider()
                if isinstance(value, dict):
                    stats = value
            except Exception:  # noqa: BLE001
                stats = {}
        point = {
            "ts": self._system.get("ts"),
            "cpu_percent": self._system.get("cpu_percent"),
            "memory_percent": (self._system.get("memory") or {}).get("percent"),
            "gpu_percent": gpu.get("utilization"),
            "vram_percent": gpu.get("memory_percent"),
            "rps": self.metrics.rps(),
            "queued": stats.get("queued"),
            "running": stats.get("running"),
        }
        with self._lock:
            self._history.append(point)

    def system(self) -> dict:
        with self._lock:
            current = copy.deepcopy(self._system)
        if current is None:
            current = self._sampler.sample()
            with self._lock:
                self._system = current
                current = copy.deepcopy(current)
        return current

    def history(self) -> list[dict]:
        with self._lock:
            return list(self._history)

    def devices(self) -> list[dict]:
        system = self.system()
        options = []
        for gpu in system.get("gpus") or []:
            total_gb = (gpu.get("memory_total_mb") or 0) / 1024
            options.append({
                "value": f"cuda:{gpu['index']}",
                "label": f"GPU {gpu['index']} · {gpu.get('name') or 'GPU'}"
                         + (f" · {total_gb:.0f} GB" if total_gb else ""),
            })
        if not options:
            options.append({"value": "cuda:0", "label": "cuda:0（未检测到 nvidia-smi）"})
        options.append({"value": "cpu", "label": "CPU"})
        return options

"""Read-only cgroup memory accounting for the current service."""

from __future__ import annotations

import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)


def _read_uint(path: Path) -> int | None:
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if raw in ("", "max", "unlimited"):
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _read_cgroup_events(path: Path) -> dict[str, int]:
    events: dict[str, int] = {}
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition(" ")
            try:
                events[key.strip()] = int(value.strip())
            except ValueError:
                continue
    except OSError:
        pass
    return events


def _cgroup_memory_payload(
    version: str,
    path: str,
    limit_bytes: int | None,
    usage_bytes: int | None,
    peak_bytes: int | None,
    oom_kills: int | None,
    max_events: int | None,
) -> dict:
    def to_mb(value: int | None) -> float | None:
        return round(value / 1024 / 1024, 1) if value is not None else None

    limit_mb = to_mb(limit_bytes)
    usage_mb = to_mb(usage_bytes)
    peak_mb = to_mb(peak_bytes)
    usage_percent = (
        round(usage_bytes / limit_bytes * 100, 1)
        if limit_bytes and usage_bytes is not None
        else None
    )
    return {
        "available": True,
        "version": version,
        "path": path,
        "unlimited": limit_bytes is None,
        "limit_bytes": limit_bytes,
        "limit_mb": limit_mb,
        "usage_bytes": usage_bytes,
        "usage_mb": usage_mb,
        "usage_percent": usage_percent,
        "peak_bytes": peak_bytes,
        "peak_mb": peak_mb,
        "oom_kills": oom_kills,
        "max_events": max_events,
    }


def read_cgroup_memory(
    root: Path | None = None, proc_cgroup: Path | None = None
) -> dict:
    """Read this process's cgroup memory limit, usage, peak and OOM counters.

    Supports cgroup v2 (memory.max/current/peak/events) and v1
    (memory.limit_in_bytes/usage_in_bytes/max_usage_in_bytes). Returns
    ``{"available": False, "reason": ...}`` on Windows or when no memory
    controller is mounted. The function never writes to cgroup files.
    """
    if os.name == "nt" and root is None:
        return {"available": False, "reason": "非 Linux 系统"}
    cgroup_root = root or Path("/sys/fs/cgroup")
    proc_file = proc_cgroup or Path("/proc/self/cgroup")
    try:
        self_rel = ""
        try:
            for line in proc_file.read_text(encoding="utf-8").splitlines():
                parts = line.split(":", 2)
                if len(parts) == 3 and parts[0] == "0" and parts[1] == "":
                    self_rel = parts[2].strip().strip("/")
                    break
        except OSError:
            pass

        if (cgroup_root / "cgroup.controllers").is_file():
            base = cgroup_root / self_rel if self_rel else cgroup_root
            max_file = base / "memory.max"
            if not max_file.is_file():
                return {"available": False, "reason": "memory controller 未启用"}
            raw_max = max_file.read_text(encoding="utf-8").strip()
            try:
                limit_bytes = None if raw_max in ("", "max") else int(raw_max)
            except ValueError:
                limit_bytes = None
            usage_bytes = _read_uint(base / "memory.current")
            peak_bytes = _read_uint(base / "memory.peak")
            events = _read_cgroup_events(base / "memory.events")
            return _cgroup_memory_payload(
                "v2",
                "/" + self_rel if self_rel else "/",
                limit_bytes,
                usage_bytes,
                peak_bytes,
                events.get("oom_kill"),
                events.get("max"),
            )

        memory_root = cgroup_root / "memory"
        if memory_root.is_dir():
            v1_rel = ""
            try:
                for line in proc_file.read_text(encoding="utf-8").splitlines():
                    parts = line.split(":", 2)
                    if len(parts) == 3 and "memory" in parts[1].split(","):
                        v1_rel = parts[2].strip().strip("/")
                        break
            except OSError:
                pass
            base = memory_root / v1_rel if v1_rel else memory_root
            raw_limit = _read_uint(base / "memory.limit_in_bytes")
            # cgroup v1 represents "unlimited" as a value close to 2^63.
            limit_bytes = (
                None if raw_limit is None or raw_limit >= (1 << 60) else raw_limit
            )
            usage_bytes = _read_uint(base / "memory.usage_in_bytes")
            peak_bytes = _read_uint(base / "memory.max_usage_in_bytes")
            return _cgroup_memory_payload(
                "v1",
                "/" + v1_rel if v1_rel else "/",
                limit_bytes,
                usage_bytes,
                peak_bytes,
                None,
                None,
            )
    except Exception as exc:  # noqa: BLE001
        logger.debug("cgroup memory read failed: %s", exc)
        return {"available": False, "reason": type(exc).__name__}
    return {"available": False, "reason": "未找到 cgroup memory 文件"}

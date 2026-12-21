"""Worker 池配置：JSON 落盘、校验与原子写入；保存后需重启服务生效。"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, field_validator


class WorkerSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    device: str = Field(default="cuda:0", pattern=r"^(cpu|cuda(:\d+)?)$")
    enabled: bool = True


class PoolConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workers: list[WorkerSpec] = Field(min_length=1, max_length=16)
    max_queue_size: int = Field(default=256, ge=1, le=100000)
    request_timeout_s: float = Field(default=120.0, gt=0, le=3600)

    @field_validator("workers")
    @classmethod
    def _validate_workers(cls, workers: list[WorkerSpec]) -> list[WorkerSpec]:
        ids = [worker.id for worker in workers]
        if len(set(ids)) != len(ids):
            raise ValueError("Worker id 不能重复")
        if not any(worker.enabled for worker in workers):
            raise ValueError("至少启用一个 Worker")
        return workers

    def config_hash(self) -> str:
        payload = json.dumps(self.model_dump(mode="json"), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


class PoolConfigStore:
    """data/model_pool.json 的读取与原子写入；文件缺失时回落到 config.yaml 的默认模型池。"""

    def __init__(self, path: Path, defaults: dict):
        self.path = Path(path)
        self.defaults = PoolConfig.model_validate(defaults)

    def load(self) -> PoolConfig:
        if not self.path.exists():
            return self.defaults.model_copy(deep=True)
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"模型池配置读取失败：{self.path}: {exc}") from exc
        return PoolConfig.model_validate(data)

    def save(self, config: PoolConfig) -> PoolConfig:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=".model_pool.", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(config.model_dump(mode="json"), handle, ensure_ascii=False, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, self.path)
        except Exception:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise
        return config

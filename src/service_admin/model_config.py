"""Read, validate and persist the model-pool scheduler section of the YAML config."""

import hashlib
import os
import stat
import tempfile
import threading
from pathlib import Path

import yaml

from common_utils.model_pool import ModelScheduler

EDITABLE_FIELDS = ("workers", "max_queue", "queue_timeout")
DEFAULTS = {"workers": 1, "max_queue": 32, "queue_timeout": 30}
_WRITE_LOCK = threading.Lock()


class RevisionConflict(ValueError):
    """The file changed after the caller read it."""


class InvalidPools(ValueError):
    """The requested pool configuration cannot be applied by the scheduler."""


def _with_defaults(pools):
    if not isinstance(pools, dict):
        raise InvalidPools("model_pools 必须是映射")
    result = {}
    for name, config in pools.items():
        if not isinstance(config, dict):
            raise InvalidPools(f"{name}: 模型池配置必须是映射")
        entry = {
            "model": config.get("model"),
            "operations": list(config.get("operations") or [])
            if isinstance(config.get("operations"), list)
            else config.get("operations"),
        }
        for field, default in DEFAULTS.items():
            entry[field] = config.get(field, default)
        result[name] = entry
    return result


def _read_text(path: Path) -> str:
    with path.open(encoding="utf-8", newline="") as stream:
        return stream.read()


def _revision(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _load_yaml(text: str):
    settings = yaml.safe_load(text)
    if not isinstance(settings, dict):
        raise InvalidPools("配置文件根节点必须是映射")
    return settings


def _dump_pools(pools, newline="\n"):
    dumped = yaml.safe_dump(
        {"model_pools": pools},
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=None,
    ).rstrip("\n")
    return dumped.replace("\n", newline) if newline != "\n" else dumped


def update_model_pools_text(text: str, pools) -> str:
    """Rewrite only the model_pools node, keeping the rest of the file intact."""
    newline = "\r\n" if "\r\n" in text else "\n"
    dumped = _dump_pools(pools, newline)
    node = yaml.compose(text) if text.strip() else None

    if node is None:
        updated = dumped + newline
    elif not isinstance(node, yaml.MappingNode) or node.flow_style:
        settings = _load_yaml(text)
        settings["model_pools"] = pools
        updated = yaml.safe_dump(
            settings, sort_keys=False, allow_unicode=True, default_flow_style=False
        )
    else:
        updated = None
        for key, value in node.value:
            if isinstance(key, yaml.ScalarNode) and key.value == "model_pools":
                start = key.start_mark.index
                end = value.end_mark.index
                block = text[start:end]
                lines = block.splitlines(keepends=True)
                # yaml marks swallow trailing blank lines and standalone comments
                # before the next key; those belong to the following section.
                while lines and (
                    not lines[-1].strip() or lines[-1].lstrip().startswith("#")
                ):
                    lines.pop()
                end = start + len("".join(lines))
                updated = text[:start] + dumped + newline + text[end:]
                break
        if updated is None:
            separator = (
                "" if not text else ("" if text.endswith(("\n", "\r")) else newline)
            )
            if text.strip():
                separator += newline
            updated = text + separator + dumped + newline

    parsed = _load_yaml(updated)
    if parsed.get("model_pools") != pools:
        raise InvalidPools("写回后的配置校验失败")
    return updated


def _atomic_write(path: Path, text: str):
    mode = path.stat().st_mode if path.exists() else None
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(text.encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        if mode is not None and os.name == "posix":
            os.chmod(tmp_name, stat.S_IMODE(mode))
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


class ModelPoolStore:
    """Edit limits only. Model factories and operation bindings stay in code/YAML."""

    def __init__(self, path, settings, factories):
        self.path = Path(path).resolve()
        self.running = _with_defaults(settings["model_pools"])
        self.factories = factories

    def snapshot(self):
        text = _read_text(self.path)
        pools = _load_yaml(text)["model_pools"]
        ModelScheduler(pools, self.factories)
        return {
            "saved": {"pools": _with_defaults(pools), "revision": _revision(text)},
            "running": {"pools": self.running},
            "restart_required": self.running != _with_defaults(pools),
            "config_path": self.path.name,
        }

    def save(self, revision, updates):
        with _WRITE_LOCK:
            text = _read_text(self.path)
            if _revision(text) != revision:
                raise RevisionConflict("配置已变化，请刷新后重新编辑")
            pools = _load_yaml(text)["model_pools"]
            if set(updates) != set(pools):
                raise InvalidPools("不能新增或删除模型池")
            for name, update in updates.items():
                if set(update) != set(EDITABLE_FIELDS):
                    raise InvalidPools("只能修改副本数、队列上限和排队超时")
                pools[name] = {**pools[name], **update}
            ModelScheduler(pools, self.factories)
            updated = update_model_pools_text(text, pools)
            if _load_yaml(updated) != {**_load_yaml(text), "model_pools": pools}:
                raise InvalidPools("请先解除跨配置段的 YAML 引用")
            _atomic_write(self.path, updated)
            return self.snapshot()

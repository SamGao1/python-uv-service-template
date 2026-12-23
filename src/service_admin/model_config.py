"""Read model definitions from YAML and store local limits separately."""
import threading
from pathlib import Path

from common_utils.model_pool import ModelScheduler
from common_utils.pool_overrides import DEFAULTS, EDITABLE_FIELDS, read_pools, runtime_path, save_overrides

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


class ModelPoolStore:
    """Edit limits only. Model factories and operation bindings stay in code/YAML."""

    def __init__(self, path, settings, factories):
        self.path = Path(path).resolve()
        self.running = _with_defaults(settings["model_pools"])
        self.factories = factories

    def snapshot(self):
        defaults, settings, revision = read_pools(self.path)
        pools = settings["model_pools"]
        ModelScheduler(pools, self.factories)
        return {
            "saved": {"pools": _with_defaults(pools), "revision": revision},
            "defaults": {"pools": _with_defaults(defaults)},
            "running": {"pools": self.running},
            "restart_required": self.running != _with_defaults(pools),
            "config_path": str(runtime_path(self.path)),
        }

    def save(self, revision, updates):
        with _WRITE_LOCK:
            defaults, _, current = read_pools(self.path)
            if current != revision:
                raise RevisionConflict("配置已变化，请刷新后重新编辑")
            pools = dict(defaults)
            if set(updates) != set(pools):
                raise InvalidPools("不能新增或删除模型池")
            for name, update in updates.items():
                if set(update) != set(EDITABLE_FIELDS):
                    raise InvalidPools("只能修改副本数、队列上限和排队超时")
                pools[name] = {**pools[name], **update}
            ModelScheduler(pools, self.factories)
            save_overrides(self.path, defaults, pools)
            return self.snapshot()

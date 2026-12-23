"""Keep model definitions in YAML and persist only local tuning differences."""
import hashlib
import json
import os
import stat
import tempfile
from pathlib import Path

import yaml

DEFAULTS = {"workers": 1, "max_queue": 32, "queue_timeout": 30}
EDITABLE_FIELDS = tuple(DEFAULTS)


def runtime_path(path):
    path = Path(path).resolve()
    root = path.parent.parent if path.parent.name == "configs" else path.parent
    name = "model_pool.json" if path.stem in {"lightweight", "config"} else f"{path.stem}.model_pool.json"
    return root / "data" / name


def read_pools(path, get_pools=lambda settings: settings["model_pools"]):
    """Return YAML defaults, effective settings and a revision covering both files."""
    raw = Path(path).read_bytes()
    settings = yaml.safe_load(raw.decode("utf-8"))
    if not isinstance(settings, dict):
        raise ValueError("配置根节点必须是映射")
    defaults = get_pools(settings)
    digest = hashlib.sha256(raw)
    file = runtime_path(path)
    try:
        content = file.read_bytes()
    except FileNotFoundError:
        return defaults, settings, digest.hexdigest()
    digest.update(b"\0" + content)
    overrides = json.loads(content.decode("utf-8"))
    if not isinstance(overrides, dict):
        raise ValueError(f"{file}: 模型池覆盖配置必须是映射")
    pools = dict(defaults)
    for name, values in overrides.items():
        if name not in pools:
            continue
        if not isinstance(values, dict) or values.keys() - DEFAULTS.keys():
            raise ValueError(f"{file}: {name} 只允许覆盖模型池运行参数")
        pools[name] = {**defaults[name], **values}
    return defaults, {**settings, "model_pools": pools}, digest.hexdigest()


def save_overrides(path, defaults, pools):
    changes = {}
    for name, pool in pools.items():
        diff = {k: pool[k] for k, v in DEFAULTS.items() if pool[k] != defaults[name].get(k, v)}
        if diff:
            changes[name] = diff
    file = runtime_path(path)
    if not changes:
        file.unlink(missing_ok=True)
        return
    file.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(file, json.dumps(changes, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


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

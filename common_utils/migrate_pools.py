"""One-time migration of tracked YAML edits. Run from the repository root."""
import argparse
import subprocess
import tempfile
from pathlib import Path

import yaml

from common_utils.model_pool import ModelScheduler
from common_utils.pool_overrides import DEFAULTS, runtime_path, save_overrides


def migrate(path):
    path = Path(path).resolve().relative_to(Path.cwd().resolve())
    name = path.as_posix()
    if path.suffix not in {".yaml", ".yml"}:
        raise ValueError("请指定原模型池 YAML")
    if subprocess.run(["git", "diff", "--cached", "--quiet", "--", name]).returncode:
        raise ValueError("配置有暂存的修改，已停止迁移")
    original = subprocess.check_output(["git", "show", f"HEAD:{name}"])
    local = path.read_bytes()
    if original == local:
        return
    target = runtime_path(path)
    if target.exists():
        raise ValueError(f"已有运行配置 {target}，请手动核对")
    base = yaml.safe_load(original)
    current = yaml.safe_load(local)
    defaults = base.pop("model_pools")
    pools = current.pop("model_pools")
    if current != base or pools.keys() != defaults.keys():
        raise ValueError("存在非模型池参数修改，请手动核对")
    updates = {}
    for key, pool in pools.items():
        fixed = {k: v for k, v in pool.items() if k not in DEFAULTS}
        if fixed != {k: v for k, v in defaults[key].items() if k not in DEFAULTS}:
            raise ValueError(f"{key} 的模型定义发生变化，已停止迁移")
        updates[key] = {**DEFAULTS, **pool}
    ModelScheduler(updates, {p["model"]: dict for p in pools.values()})
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, prefix=path.name + ".", suffix=".bak",
                                     delete=False) as backup:
        backup.write(local)
    print("YAML backup:", backup.name)
    save_overrides(path, defaults, updates)
    if path.read_bytes() != local:
        raise RuntimeError("迁移期间文件发生变化，已保留当前 YAML，请核对备份和 JSON")
    subprocess.run(["git", "restore", "--worktree", "--", name], check=True)
    print("Runtime overrides:", target if target.exists() else "using defaults")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("yaml", type=Path)
    migrate(parser.parse_args().yaml)

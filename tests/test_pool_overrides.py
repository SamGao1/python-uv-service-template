import json
import subprocess

import pytest
import yaml

from common_utils.migrate_pools import migrate
from common_utils.pool_overrides import read_pools, runtime_path, save_overrides


def test_tuning_survives_new_defaults_and_reset(tmp_path):
    path = tmp_path / "config.yaml"
    base = {"a": {"model": "m", "operations": ["embed"], "workers": 2}}
    path.write_text(yaml.safe_dump({"model_pools": base}), encoding="utf-8")
    before = path.read_bytes()
    save_overrides(path, base, {"a": {"workers": 4, "max_queue": 32, "queue_timeout": 30}})
    assert path.read_bytes() == before
    file = runtime_path(path)
    assert json.loads(file.read_text(encoding="utf-8")) == {"a": {"workers": 4}}
    _, _, revision = read_pools(path)
    base["a"]["max_queue"] = 64
    base["new"] = {"model": "n", "operations": ["rank"], "workers": 3}
    path.write_text(yaml.safe_dump({"model_pools": base}), encoding="utf-8")
    defaults, settings, changed = read_pools(path)
    assert changed != revision
    assert settings["model_pools"] == {**base, "a": {**base["a"], "workers": 4}}
    save_overrides(path, defaults, {"a": {"workers": 2, "max_queue": 64, "queue_timeout": 30},
                                   "new": {"workers": 3, "max_queue": 32, "queue_timeout": 30}})
    assert not file.exists()
    file.write_text('{"a":{"model":"other"}}', encoding="utf-8")
    with pytest.raises(ValueError):
        read_pools(path)


def test_legacy_git_migration(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    def git(*args):
        return subprocess.check_output(["git", *args])
    git("init", "-q")
    (tmp_path / ".gitignore").write_text("/data/\n", encoding="utf-8")
    path = tmp_path / "configs/lightweight.yaml"
    path.parent.mkdir()
    original = "host: localhost\nmodel_pools:\n  bge: {model: bge, operations: [embed], workers: 3}\n"
    path.write_text(original, encoding="utf-8")
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=test@example.org",
        "-c", "commit.gpgsign=false", "commit", "-qm", "defaults")
    path.write_text(original.replace("localhost", "other"), encoding="utf-8")
    with pytest.raises(ValueError):
        migrate(path)
    assert not runtime_path(path).exists()
    path.write_text(original.replace("3", "5"), encoding="utf-8")
    local = path.read_bytes()
    migrate(path)
    assert not git("status", "--porcelain")
    assert path.read_text(encoding="utf-8") == original
    assert next((tmp_path / "data").glob("*.bak")).read_bytes() == local
    assert read_pools(path)[1]["model_pools"]["bge"]["workers"] == 5

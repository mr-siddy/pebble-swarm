from pathlib import Path

import pytest

from swarm import config, resources
from swarm.config import DEFAULT_DATABASE_URL, load_settings
from swarm.install import InstallError


def test_defaults(monkeypatch):
    monkeypatch.delenv("SWARM_DATABASE_URL", raising=False)
    monkeypatch.delenv("SWARM_HOME", raising=False)
    s = load_settings()
    assert s.database_url == DEFAULT_DATABASE_URL
    assert s.home == Path.home() / ".swarm"
    assert s.objects_dir == Path.home() / ".swarm" / "objects"


def test_env_overrides(monkeypatch, tmp_path):
    monkeypatch.setenv("SWARM_DATABASE_URL", "postgresql://x/y")
    monkeypatch.setenv("SWARM_HOME", str(tmp_path))
    s = load_settings()
    assert s.database_url == "postgresql://x/y"
    assert s.objects_dir == tmp_path / "objects"


@pytest.mark.parametrize("how", ["installed", "pebble-swarm"])
def test_the_app_never_falls_back_to_the_checkouts_database(monkeypatch, tmp_path, how):
    monkeypatch.delenv("SWARM_DATABASE_URL", raising=False)
    monkeypatch.setenv("SWARM_HOME", str(tmp_path))
    if how == "installed":
        monkeypatch.setattr(resources, "BUNDLE", tmp_path)
    else:
        monkeypatch.setattr(config, "AS_APP", True)
    with pytest.raises(InstallError, match="pebble-swarm start"):
        load_settings()
    monkeypatch.setenv("SWARM_DATABASE_URL", "postgresql://x/y")
    assert load_settings().database_url == "postgresql://x/y"


def test_a_checkouts_instance_id_is_unchanged():
    assert config.instance_id(Path("/nonexistent/.swarm"), DEFAULT_DATABASE_URL) == "4c746b1eaecf"

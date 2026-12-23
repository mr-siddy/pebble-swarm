import re
import stat
from dataclasses import replace
from pathlib import Path

import pytest
from psycopg.conninfo import conninfo_to_dict

from swarm import cli, config, install, resources


def test_create_read_and_keep(tmp_path):
    home = tmp_path / "home"
    assert install.read(home) is None
    a = install.create(home, 8711)
    assert install.read(home) == a and a.api_port == 8711
    assert len(a.db_password) >= 32 and a.db_password not in repr(a)
    assert stat.S_IMODE((home / install.FILE).stat().st_mode) == 0o600
    assert stat.S_IMODE(home.stat().st_mode) == 0o700
    assert install.save(replace(a, api_port=8712)) == install.read(home)


def test_the_id_survives_moving_the_home_and_changing_the_port(tmp_path):
    a = install.create(tmp_path / "a", 1)
    assert re.fullmatch("[0-9a-f]{12}", a.id) and config.instance_id(a.home, a.database_url) == a.id
    a.home.rename(tmp_path / "b")
    b = install.save(replace(install.read(tmp_path / "b"), db_port=5))
    assert b.name("pg") == a.name("pg") and config.instance_id(b.home, b.database_url) == a.id
    assert config.instance_id(b.home, "postgresql://other/db") == a.id


def test_names_are_per_home(tmp_path):
    a, b = install.create(tmp_path / "a", 1), install.create(tmp_path / "b", 1)
    assert a.name("postgres") != b.name("postgres") and a.db_password != b.db_password


def test_database_urls(tmp_path):
    a = install.create(tmp_path, 8700)
    host, inside = conninfo_to_dict(a.database_url), conninfo_to_dict(a.container_database_url)
    assert (host["host"], int(host["port"])) == ("127.0.0.1", a.db_port)
    assert (inside["host"], inside["port"]) == (a.name("postgres"), "5432")
    assert host["password"] == inside["password"] == a.db_password


def test_the_users_own_database_is_kept(tmp_path):
    a = install.create(tmp_path, 8700, "postgresql://me:secret@db/mine")
    assert install.read(tmp_path) == a and a.database_url == "postgresql://me:secret@db/mine"
    assert "secret" not in repr(a)


def test_a_damaged_file_is_an_error(tmp_path):
    (tmp_path / install.FILE).write_text("{")
    with pytest.raises(install.InstallError, match="install.json"):
        install.read(tmp_path)


def test_settings_follow_the_install(monkeypatch, tmp_path):
    for v in ("SWARM_DATABASE_URL", "SWARM_API_URL"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("SWARM_HOME", str(tmp_path))
    assert config.load_settings().database_url == config.DEFAULT_DATABASE_URL
    assert cli.api_url() == cli.DEFAULT_API_URL
    a = install.create(tmp_path, 8755)
    assert config.load_settings().database_url == a.database_url
    assert cli.api_url() == "http://127.0.0.1:8755"
    monkeypatch.setenv("SWARM_DATABASE_URL", "postgresql://other/db")
    monkeypatch.setenv("SWARM_API_URL", "http://127.0.0.1:1")
    assert config.load_settings().database_url == a.database_url       # chosen at the first start
    assert cli.api_url() == "http://127.0.0.1:1"


def test_default_home(monkeypatch, tmp_path):
    assert config.default_home() == Path.home() / ".swarm"
    monkeypatch.setattr(resources, "BUNDLE", tmp_path)
    assert config.default_home() == Path.home() / ".pebble-swarm"

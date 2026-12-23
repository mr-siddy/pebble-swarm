import pytest

from swarm.objects import CorruptObject, MissingObject, ObjectStore, sha256_hex


def test_put_get_roundtrip(tmp_path):
    store = ObjectStore(tmp_path)
    digest = store.put(b"hello")
    assert digest == sha256_hex(b"hello")
    assert store.get(digest) == b"hello"
    assert store.has(digest)


def test_put_is_idempotent(tmp_path):
    store = ObjectStore(tmp_path)
    assert store.put(b"x") == store.put(b"x")


def test_missing(tmp_path):
    with pytest.raises(MissingObject):
        ObjectStore(tmp_path).get("0" * 64)


def test_rejects_path_traversal(tmp_path):
    with pytest.raises(ValueError):
        ObjectStore(tmp_path).get("../../etc/passwd")


def test_detects_corruption(tmp_path):
    store = ObjectStore(tmp_path)
    digest = store.put(b"data")
    (tmp_path / digest[:2] / digest).write_bytes(b"tampered")
    with pytest.raises(CorruptObject):
        store.get(digest)


def test_put_repairs_corrupted_file(tmp_path):
    store = ObjectStore(tmp_path)
    digest = store.put(b"data")
    (tmp_path / digest[:2] / digest).write_bytes(b"trunc")
    assert store.put(b"data") == digest
    assert store.get(digest) == b"data"


def test_has_false_for_absent(tmp_path):
    assert not ObjectStore(tmp_path).has("0" * 64)


def test_no_temp_files_left(tmp_path):
    store = ObjectStore(tmp_path)
    digest = store.put(b"data")
    assert [p.name for p in (tmp_path / digest[:2]).iterdir()] == [digest]


def test_stored_mode_is_0644(tmp_path):
    store = ObjectStore(tmp_path)
    digest = store.put(b"data")
    assert (tmp_path / digest[:2] / digest).stat().st_mode & 0o777 == 0o644

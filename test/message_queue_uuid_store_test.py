import os
import tempfile
import time

import pytest

from pulsar.client.util import MessageQueueUUIDStore
from .test_utils import FullDisk


def test_uuid_store_iteration():
    with tempfile.TemporaryDirectory() as persistence_directory:
        store = MessageQueueUUIDStore(persistence_directory)
        # Iterating an empty store must not fall back to the sequence protocol,
        # which would call __getitem__(0).
        assert list(store) == []
        assert list(store.keys()) == []

        store["uuid-a"] = {"payload": 1}
        store["uuid-b"] = {"payload": 2}
        assert sorted(store) == ["uuid-a", "uuid-b"]
        assert sorted(store.keys()) == ["uuid-a", "uuid-b"]
        assert "uuid-a" in store
        assert store["uuid-a"] == {"payload": 1}

        del store["uuid-a"]
        assert list(store) == ["uuid-b"]
        assert store.get_time("uuid-b") <= time.time()


def test_uuid_store_missing_key_raises_key_error(tmp_path):
    """Every accessor reports a UUID removed by another process the same way."""
    store = MessageQueueUUIDStore(str(tmp_path))
    with pytest.raises(KeyError):
        store["acknowledged-elsewhere"]
    with pytest.raises(KeyError):
        store.get_time("acknowledged-elsewhere")
    with pytest.raises(KeyError):
        store.set_time("acknowledged-elsewhere")
    with pytest.raises(KeyError):
        del store["acknowledged-elsewhere"]


@pytest.mark.parametrize("limit", ["files", "blocks"])
def test_uuid_store_holds_what_it_cannot_write_in_memory(tmp_path, monkeypatch, limit):
    store = MessageQueueUUIDStore(str(tmp_path), subdirs=["uuids"])
    store["on-disk"] = {"payload": 0}
    FullDisk(monkeypatch, tmp_path, limit=limit)
    payload = {"payload": 1}
    before = time.time()
    store["held"] = payload
    payload["payload"] = 2

    assert os.listdir(str(tmp_path / "uuids")) == ["on-disk"]
    assert "held" in store
    assert sorted(store) == ["held", "on-disk"]
    assert store["held"] == {"payload": 1}
    published = store.get_time("held")
    assert before <= published <= time.time()
    store.set_time("held")
    assert store.get_time("held") >= published

    del store["held"]
    assert "held" not in store
    with pytest.raises(KeyError):
        store["held"]
    with pytest.raises(KeyError):
        del store["held"]


def test_uuid_store_writes_held_uuids_once_the_disk_is_writable(tmp_path, monkeypatch):
    store = MessageQueueUUIDStore(str(tmp_path), subdirs=["uuids"])
    other_process = MessageQueueUUIDStore(str(tmp_path), subdirs=["uuids"])
    disk = FullDisk(monkeypatch, tmp_path)
    store["a"] = 1
    store["b"] = 2
    store.persist_held()
    assert list(other_process) == []

    disk.free()
    store.persist_held()
    assert sorted(other_process) == ["a", "b"]
    assert other_process["a"] == 1
    # Another process can remove it now, and it does not come back.
    del other_process["a"]
    store.persist_held()
    assert list(store) == ["b"]

    disk.full = True
    store["c"] = 3
    disk.free()
    # Writing the next UUID shows that the disk is writable again.
    store["d"] = 4
    assert sorted(other_process) == ["b", "c", "d"]

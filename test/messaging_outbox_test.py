"""Tests for pulsar.messaging.outbox.

These tests pin the behavior that makes the outbox the cornerstone of the
"jobs are never lost" guarantee: enqueue must never raise, failures must stay
on disk, the drain thread must retry until publish succeeds, and surviving
on-disk entries must be replayed when a fresh outbox is constructed against
the same directory (the restart case).
"""
import errno
import logging
import os
import threading

import pytest

from pulsar.messaging.outbox import StatusUpdateOutbox
from .test_utils import (
    FullDisk,
    wait_for,
)


class _Recorder:
    def __init__(self, fail_until_attempt=0, raise_exc=None):
        self.calls = []
        self.fail_until_attempt = fail_until_attempt
        self.raise_exc = raise_exc or RuntimeError("simulated broker down")
        self._lock = threading.Lock()

    def __call__(self, payload):
        with self._lock:
            self.calls.append(payload)
            attempt = len(self.calls)
        if attempt <= self.fail_until_attempt:
            raise self.raise_exc

    @property
    def call_count(self):
        with self._lock:
            return len(self.calls)


def test_enqueue_persists_and_publishes_on_happy_path(tmp_path):
    recorder = _Recorder()
    outbox = StatusUpdateOutbox(str(tmp_path), recorder, drain_interval=0.1)
    outbox.start()
    try:
        outbox.enqueue({"job_id": "j1", "status": "complete"})
        wait_for(lambda: recorder.call_count, "one publish call", until=lambda n: n == 1)
        wait_for(lambda: outbox.pending_count(), "the outbox to drain", until=lambda n: n == 0)
    finally:
        outbox.stop()


def test_enqueue_does_not_raise_when_publish_fails(tmp_path):
    recorder = _Recorder(fail_until_attempt=10**6)
    outbox = StatusUpdateOutbox(str(tmp_path), recorder, drain_interval=0.05)
    outbox.start()
    try:
        outbox.enqueue({"job_id": "j1", "status": "complete"})
        wait_for(lambda: outbox.pending_count(), "one pending update", until=lambda n: n == 1)
        assert any(f.endswith(".json") for f in os.listdir(str(tmp_path)))
    finally:
        outbox.stop()


def test_drain_retries_until_publish_succeeds(tmp_path):
    recorder = _Recorder(fail_until_attempt=3)
    outbox = StatusUpdateOutbox(str(tmp_path), recorder, drain_interval=0.05)
    outbox.start()
    try:
        outbox.enqueue({"job_id": "j1", "status": "complete"})
        wait_for(lambda: outbox.pending_count(), "the outbox to drain", until=lambda n: n == 0, timeout=10)
        assert recorder.call_count >= 4
    finally:
        outbox.stop()


def test_restart_replays_pending_entries(tmp_path):
    recorder1 = _Recorder(fail_until_attempt=10**6)
    outbox1 = StatusUpdateOutbox(str(tmp_path), recorder1, drain_interval=0.05)
    outbox1.start()
    try:
        outbox1.enqueue({"job_id": "j1", "status": "complete"})
        outbox1.enqueue({"job_id": "j2", "status": "failed"})
        wait_for(lambda: outbox1.pending_count(), "two pending updates", until=lambda n: n == 2)
    finally:
        outbox1.stop()

    recorder2 = _Recorder()
    outbox2 = StatusUpdateOutbox(str(tmp_path), recorder2, drain_interval=0.05)
    outbox2.start()
    try:
        wait_for(lambda: outbox2.pending_count(), "the outbox to drain", until=lambda n: n == 0, timeout=10)
        assert recorder2.call_count == 2
        delivered_ids = {p["job_id"] for p in recorder2.calls}
        assert delivered_ids == {"j1", "j2"}
    finally:
        outbox2.stop()


def test_corrupt_entry_is_removed_and_does_not_block_drain(tmp_path):
    recorder = _Recorder()
    bad_path = os.path.join(str(tmp_path), "bad.json")
    with open(bad_path, "w") as fh:
        fh.write("not-valid-json{")
    outbox = StatusUpdateOutbox(str(tmp_path), recorder, drain_interval=0.05)
    outbox.start()
    try:
        outbox.enqueue({"job_id": "j1", "status": "complete"})
        wait_for(lambda: outbox.pending_count(), "the outbox to drain", until=lambda n: n == 0)
        assert recorder.call_count == 1
        assert not os.path.exists(bad_path)
    finally:
        outbox.stop()


def test_drain_once_returns_remaining_count(tmp_path):
    recorder = _Recorder(fail_until_attempt=10**6)
    outbox = StatusUpdateOutbox(str(tmp_path), recorder, drain_interval=3600)
    try:
        outbox.enqueue({"job_id": "j1", "status": "complete"})
        outbox.enqueue({"job_id": "j2", "status": "failed"})
        # Background thread is not started; call drain_once directly.
        remaining = outbox.drain_once()
        assert remaining == 2
        assert recorder.call_count == 2
    finally:
        outbox.stop()


def test_build_status_outbox_returns_none_without_persistence_directory():
    from pulsar.messaging.outbox import build_status_outbox

    class _StubManager:
        name = "test"
        persistence_directory = None

    result = build_status_outbox(_StubManager(), {}, publish_fn=lambda payload: None)
    assert result is None


def test_build_status_outbox_creates_outbox_under_persistence_dir(tmp_path):
    from pulsar.messaging.outbox import build_status_outbox

    class _StubManager:
        name = "test"
        persistence_directory = str(tmp_path)

    recorder = _Recorder()
    outbox = build_status_outbox(_StubManager(), {"status_outbox_drain_interval": 0.05}, publish_fn=recorder)
    assert outbox is not None
    try:
        expected_dir = os.path.join(str(tmp_path), "test-status-outbox")
        assert os.path.isdir(expected_dir)
        outbox.enqueue({"job_id": "j1", "status": "complete"})
        wait_for(lambda: recorder.call_count, "one publish call", until=lambda n: n == 1)
    finally:
        outbox.stop()


@pytest.mark.parametrize("payload", [
    {"job_id": "j1", "status": "complete", "stdout": "hello\nworld"},
    {"job_id": "j2", "status": "failed", "returncode": 1, "metadata_directory_contents": []},
    {"job_id": "j3", "status": "running", "system_properties": {"hostname": "x"}},
])
def test_payload_round_trips_through_disk(tmp_path, payload):
    seen = []
    outbox = StatusUpdateOutbox(str(tmp_path), seen.append, drain_interval=0.05)
    outbox.start()
    try:
        outbox.enqueue(payload)
        wait_for(lambda: len(seen), "one published payload", until=lambda n: n == 1)
        assert seen[0] == payload
    finally:
        outbox.stop()


def test_drain_is_fifo(tmp_path):
    """Successive enqueues must drain in enqueue order — never preprocessing
    after running, never running after complete."""
    seen = []
    outbox = StatusUpdateOutbox(str(tmp_path), seen.append, drain_interval=3600)
    statuses = ["preprocessing", "queued", "running", "complete"]
    for s in statuses:
        outbox.enqueue({"job_id": "j1", "status": s})
    outbox.drain_once()
    assert [p["status"] for p in seen] == statuses


def test_drain_is_fifo_across_restart(tmp_path):
    """Sequence numbers persist across processes: a restart that finds entries
    on disk drains them in the order they were originally enqueued before
    any new entries piled on by the new process."""
    o1 = StatusUpdateOutbox(str(tmp_path), lambda p: (_ for _ in ()).throw(RuntimeError()), drain_interval=3600)
    for s in ["preprocessing", "running"]:
        o1.enqueue({"job_id": "j1", "status": s})

    seen = []
    o2 = StatusUpdateOutbox(str(tmp_path), seen.append, drain_interval=3600)
    o2.enqueue({"job_id": "j1", "status": "complete"})
    o2.drain_once()
    assert [p["status"] for p in seen] == ["preprocessing", "running", "complete"]


@pytest.mark.parametrize("limit", ["files", "blocks"])
def test_update_that_cannot_be_persisted_is_retried_until_published(tmp_path, monkeypatch, limit):
    """Used to be published once, and dropped if that failed."""
    FullDisk(monkeypatch, tmp_path, limit=limit)
    recorder = _Recorder(fail_until_attempt=3)
    outbox = StatusUpdateOutbox(str(tmp_path), recorder, drain_interval=0.05)
    outbox.start()
    try:
        payload = {"job_id": "j1", "status": "failed"}
        outbox.enqueue(payload)
        wait_for(lambda: recorder.call_count, "the publish to be retried until it succeeds", until=lambda n: n == 4)
        wait_for(lambda: outbox.pending_count(), "the outbox to drain", until=lambda n: n == 0)
        assert recorder.calls == [payload] * 4
        assert os.listdir(str(tmp_path)) == []
    finally:
        outbox.stop()


def test_update_held_in_memory_is_persisted_once_the_disk_is_writable(tmp_path, monkeypatch):
    disk = FullDisk(monkeypatch, tmp_path)
    outbox = StatusUpdateOutbox(str(tmp_path), _Recorder(fail_until_attempt=10**6), drain_interval=3600)
    outbox.enqueue({"job_id": "j1", "status": "failed"})
    assert outbox.drain_once() == 1
    assert os.listdir(str(tmp_path)) == []

    disk.free()
    assert outbox.drain_once() == 1
    assert len(os.listdir(str(tmp_path))) == 1

    # As after a restart.
    seen = []
    restarted = StatusUpdateOutbox(str(tmp_path), seen.append, drain_interval=3600)
    assert restarted.drain_once() == 0
    assert seen == [{"job_id": "j1", "status": "failed"}]


def test_drain_is_fifo_across_disk_and_memory(tmp_path, monkeypatch):
    seen = []
    outbox = StatusUpdateOutbox(str(tmp_path), seen.append, drain_interval=3600)
    disk = FullDisk(monkeypatch, tmp_path)
    for full, job_status in [(False, "preprocessing"), (True, "queued"), (False, "running"), (True, "complete")]:
        disk.full = full
        outbox.enqueue({"job_id": "j1", "status": job_status})
    outbox.drain_once()
    assert [p["status"] for p in seen] == ["preprocessing", "queued", "running", "complete"]


def test_update_held_in_memory_is_published_when_the_directory_cannot_be_listed(tmp_path, monkeypatch):
    recorder = _Recorder(fail_until_attempt=1)
    outbox = StatusUpdateOutbox(str(tmp_path), recorder, drain_interval=3600)
    FullDisk(monkeypatch, tmp_path)
    outbox.enqueue({"job_id": "j1", "status": "failed"})
    assert outbox.drain_once() == 1

    def listdir(path):
        raise OSError(errno.EIO, os.strerror(errno.EIO), path)

    monkeypatch.setattr(os, "listdir", listdir)
    # Raised by the count of what is still pending, which the drain thread logs.
    with pytest.raises(OSError):
        outbox.drain_once()
    assert recorder.calls == [{"job_id": "j1", "status": "failed"}] * 2


def test_stop_reports_updates_lost_with_the_process(tmp_path, monkeypatch, caplog):
    FullDisk(monkeypatch, tmp_path)
    outbox = StatusUpdateOutbox(str(tmp_path), _Recorder(fail_until_attempt=10**6), drain_interval=3600)
    outbox.enqueue({"job_id": "j1", "status": "failed"})
    caplog.clear()
    outbox.stop()
    (message,) = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert "failed for job j1" in message


def test_update_enqueued_after_stop_is_published_over_quota(tmp_path, monkeypatch, caplog):
    """A job's staging thread can outlive the outbox, whose drain thread is gone by then."""
    FullDisk(monkeypatch, tmp_path)
    recorder = _Recorder(fail_until_attempt=1)
    outbox = StatusUpdateOutbox(str(tmp_path), recorder, drain_interval=3600)
    outbox.start()
    outbox.stop()
    outbox.enqueue({"job_id": "j1", "status": "failed"})
    assert "it is lost when Pulsar exits: failed for job j1" in caplog.text
    outbox.enqueue({"job_id": "j2", "status": "failed"})
    assert recorder.calls[-1] == {"job_id": "j2", "status": "failed"}
    assert "for job j2" not in caplog.text


def test_update_published_by_final_drain_is_not_written_by_a_slower_one(tmp_path, monkeypatch):
    """stop() does not wait for a publish that hangs. If that fails in the end, it must
    not leave an update on disk that the final drain has published already.
    """
    disk = FullDisk(monkeypatch, tmp_path)
    hanging = threading.Event()
    fail = threading.Event()
    published = []

    def publish(payload):
        if threading.current_thread() is not threading.main_thread():
            hanging.set()
            fail.wait(10)
            raise RuntimeError("broker down")
        published.append(payload)

    outbox = StatusUpdateOutbox(str(tmp_path), publish, drain_interval=3600)
    outbox.enqueue({"job_id": "j1", "status": "running"})
    outbox.start()
    assert hanging.wait(5)
    outbox.stop(timeout=0.01)
    assert published == [{"job_id": "j1", "status": "running"}]
    disk.free()
    fail.set()
    outbox._thread.join(5)
    assert os.listdir(str(tmp_path)) == []

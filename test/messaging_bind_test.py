"""Tests for the status updates the AMQP and relay bindings send to Galaxy.

These use the real stateful manager, outbox and acknowledgement stores, against kombu's
in-memory transport or a recording relay transport.
"""
from contextlib import contextmanager
from shutil import rmtree

import pytest

from pulsar import manager_endpoint_util
from pulsar.client.manager import MessageQueueClientManager
from pulsar.managers.queued import QueueManager
from pulsar.managers.stateful import StatefulManagerProxy
from pulsar.messaging import (
    bind_amqp,
    bind_relay,
    QueueState,
    RelayState,
)
from .amqp_test import drain
from .test_utils import (
    FullDisk,
    minimal_app_for_managers,
    quota_exceeded,
    RecordingRelayTransport,
    skip_unless_module,
    wait_for,
)

CONNECTION = "memory://test_messaging_bind"
SETUP_MESSAGE = {"job_id": "82146497", "setup": True, "command_line": "true"}


@contextmanager
def _manager_over_quota(name, tmp_path, monkeypatch, state, bind):
    """A manager bound by ``bind(manager)`` whose disk then fills up, so that setting up jobs fails."""
    app = minimal_app_for_managers()
    # Outlives the test, like the acknowledgement manager thread that reads it.
    app.persistence_directory = str(tmp_path / "persisted_data")
    manager = QueueManager(name, app, num_concurrent_jobs=1)

    def setup_job(job_id, *args, **kwds):
        raise quota_exceeded(job_id)

    monkeypatch.setattr(manager, "setup_job", setup_job)
    proxy = StatefulManagerProxy(manager)
    try:
        bind(proxy)
        FullDisk(monkeypatch, app.persistence_directory)
        yield proxy
    finally:
        state.deactivate()
        proxy.shutdown()
        rmtree(app.staging_directory)


@skip_unless_module("kombu")
@pytest.mark.timeout(30)
def test_amqp_binding_handles_setup_messages_over_quota(tmp_path, monkeypatch):
    """Two jobs stayed queued in Galaxy: the quota that failed their setup also kept
    their failed status out of the outbox and out of the acknowledgement store.
    """
    name = "bind_over_quota_amqp"
    state = QueueState()
    received = []
    galaxy = MessageQueueClientManager(
        CONNECTION, manager=name, amqp_acknowledge=True, persistence_directory=str(tmp_path / "galaxy"),
    )

    def bind(manager):
        conf = {
            "persistence_directory": manager.persistence_directory,
            "amqp_acknowledge": True,
            # Longer than the test: a held status is sent right away, not on the next retry.
            "status_outbox_drain_interval": 60,
        }
        bind_amqp.bind_manager_to_queue(manager, state, CONNECTION, conf)

    with galaxy.exchange.connection(CONNECTION) as connection:
        for queue in ("setup", "status_update"):
            drain(galaxy.exchange, connection, queue)
            drain(galaxy.exchange, connection, f"{queue}_ack")
        galaxy.ensure_has_status_update_callback(lambda body: received.append((body["job_id"], body["status"])))
        galaxy.ensure_has_ack_consumers()
        try:
            with _manager_over_quota(name, tmp_path, monkeypatch, state, bind):
                for job_id in ("82146497", "82148789"):
                    galaxy.exchange.publish("setup", {**SETUP_MESSAGE, "job_id": job_id})
                wait_for(
                    lambda: received, "both failed statuses", timeout=10,
                    until=lambda updates: updates == [("82146497", "failed"), ("82148789", "failed")],
                )
                wait_for(lambda: list(galaxy.exchange.publish_uuid_store), "setup acknowledgements", until=lambda uuids: not uuids)
        finally:
            galaxy.shutdown(ensure_cleanup=True)


@skip_unless_module("pulsar_relay_client")
@pytest.mark.timeout(30)
def test_relay_binding_publishes_failed_setup_over_quota(tmp_path, monkeypatch):
    """The relay has no acknowledgement store, but is unreachable here at first."""
    state = RelayState()
    transport = RecordingRelayTransport(raise_on_post=ConnectionError("relay down"))

    def bind(manager):
        conf = {"message_queue_consume": False, "status_outbox_drain_interval": 0.05}
        bind_relay.bind_manager_to_relay(manager, state, "http://relay", conf, relay_transport=transport)

    with _manager_over_quota("bind_over_quota_relay", tmp_path, monkeypatch, state, bind) as manager:
        with pytest.raises(OSError):
            manager_endpoint_util.submit_job(manager, dict(SETUP_MESSAGE))
        wait_for(lambda: transport.calls, "a failed attempt")
        transport.raise_on_post = None
        attempts = len(transport.calls)
        wait_for(lambda: len(transport.calls), "the publish to be retried", until=lambda n: n > attempts)
    topic, update = transport.calls[-1]
    assert topic == "job_status_update_bind_over_quota_relay"
    assert (update["job_id"], update["status"]) == ("82146497", "failed")

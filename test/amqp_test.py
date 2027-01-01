"""Tests for ``pulsar.client.amqp_exchange``."""

import functools
import logging
import os
import ssl
import threading
import time

import pytest

from pulsar.client import (
    amqp_exchange,
    amqp_exchange_factory,
)
from pulsar.client.manager import MessageQueueClientManager
from pulsar.client.util import MessageQueueUUIDStore
from .test_utils import (
    FullDisk,
    skip_unless_module,
)

try:
    from .fake_amqp_broker import (
        FakeAmqpBroker,
        write_self_signed_certificate,
    )
except ImportError:
    # Needs py-amqp, which comes with kombu: the tests using it are skipped without kombu.
    pass

TEST_CONNECTION = "memory://test_amqp"


@skip_unless_module("kombu")
@pytest.mark.timeout(15)
def test_amqp():
    """Test the client PulsarExchange abstraction with an in-memory connection."""
    manager1_exchange = amqp_exchange.PulsarExchange(TEST_CONNECTION, "manager_test")
    manager3_exchange = amqp_exchange.PulsarExchange(TEST_CONNECTION, "manager3_test")
    manager2_exchange = amqp_exchange.PulsarExchange(TEST_CONNECTION, "manager2_test")
    manager4_exchange = amqp_exchange.PulsarExchange(TEST_CONNECTION, "manager4_test", amqp_key_prefix="foobar_")
    thread1 = TestThread("manager_test", manager1_exchange)
    thread2 = TestThread("manager2_test", manager2_exchange)
    thread3 = TestThread("manager3_test", manager3_exchange)
    thread4 = TestThread("manager4_test", manager4_exchange)
    thread1.start()
    thread2.start()
    thread3.start()
    thread4.start()
    time.sleep(0.5)
    manager1_exchange.publish("manager_test", "cow1")
    manager2_exchange.publish("manager2_test", "cow2")
    manager3_exchange.publish("manager3_test", "cow3")
    manager4_exchange.publish("manager4_test", "cow4")
    time.sleep(0.1)
    thread1.wait_for_message("cow1")
    thread2.wait_for_message("cow2")
    thread3.wait_for_message("cow3")
    thread4.wait_for_message("cow4")


class TestThread(threading.Thread):

    def __init__(self, queue_name, exchange):
        super().__init__(target=self.run)
        self.queue_name = queue_name
        self.daemon = True
        self.exchange = exchange
        self.message = None

    def __nonzero__(self):
        return self.message is None

    __bool__ = __nonzero__  # Both needed Py2 v 3

    def run(self):
        def callback(body, message):
            self.message = body
            message.ack()

        self.exchange.consume(self.queue_name, callback=callback, check=self)

    def wait_for_message(self, expected_message):
        while self:
            time.sleep(0.05)
        if self.message != expected_message:
            msg = f"Expected [{expected_message}], got [{self.message}]."
            raise AssertionError(msg)

        self.join(2)


@skip_unless_module("kombu")
def test_durable_queue_and_exchange_default():
    """Default is durable. That matches kombu's own default (which Pulsar relied
    on before opt-in durability was added) and is required by RabbitMQ 4.x,
    which refuses transient non-exclusive queues outright. Operators can opt out
    on a legacy broker via ``amqp_durable: false``.
    """
    exchange = amqp_exchange.PulsarExchange(TEST_CONNECTION, "manager_durable_default")
    queue = exchange._PulsarExchange__queue("status_update")
    assert queue.durable is True
    assert queue.exchange.durable is True


@skip_unless_module("kombu")
def test_durable_can_be_disabled():
    """Explicit opt-out for legacy brokers that still allow transient queues."""
    exchange = amqp_exchange.PulsarExchange(TEST_CONNECTION, "manager_durable_off", durable=False)
    queue = exchange._PulsarExchange__queue("status_update")
    assert queue.durable is False
    assert queue.exchange.durable is False


@skip_unless_module("kombu")
def test_durable_publishes_use_persistent_delivery_mode():
    """Persistent delivery (delivery_mode=2) is required for messages to survive
    broker restart even when the queue itself is durable.
    """
    exchange = amqp_exchange.PulsarExchange(TEST_CONNECTION, "manager_dm", durable=True)
    publish_kwds = exchange._PulsarExchange__prepare_publish_kwds("test")
    assert publish_kwds.get("delivery_mode") == 2


@skip_unless_module("kombu")
def test_non_durable_publishes_do_not_force_persistent_mode():
    exchange = amqp_exchange.PulsarExchange(TEST_CONNECTION, "manager_dm_off", durable=False)
    publish_kwds = exchange._PulsarExchange__prepare_publish_kwds("test")
    assert "delivery_mode" not in publish_kwds


@skip_unless_module("kombu")
def test_factory_defaults_durable_true():
    exchange = amqp_exchange_factory.get_exchange(TEST_CONNECTION, "factory_durable_default", {})
    queue = exchange._PulsarExchange__queue("status_update")
    assert queue.durable is True


@skip_unless_module("kombu")
def test_factory_respects_amqp_durable_false():
    exchange = amqp_exchange_factory.get_exchange(
        TEST_CONNECTION, "factory_durable_off", {"amqp_durable": False},
    )
    queue = exchange._PulsarExchange__queue("status_update")
    assert queue.durable is False


@skip_unless_module("kombu")
def test_factory_respects_amqp_durable_true():
    exchange = amqp_exchange_factory.get_exchange(
        TEST_CONNECTION, "factory_durable_on", {"amqp_durable": True},
    )
    queue = exchange._PulsarExchange__queue("status_update")
    assert queue.durable is True


@skip_unless_module("kombu")
def test_factory_respects_amqp_durable_string_true():
    exchange = amqp_exchange_factory.get_exchange(
        TEST_CONNECTION, "factory_durable_on_str", {"amqp_durable": "true"},
    )
    queue = exchange._PulsarExchange__queue("status_update")
    assert queue.durable is True


class ConsumeOnce:
    """``check`` object letting ``consume()`` run exactly one iteration."""

    def __init__(self):
        self.checks = 0

    def __bool__(self):
        self.checks += 1
        return self.checks <= 1


def spy_on_consume(monkeypatch):
    """Record connection kwargs and heartbeat-thread starts across consume()."""
    connection_kwargs = []
    heartbeat_queues = []
    original_connection = amqp_exchange.PulsarExchange.connection

    def connection(self, connection_string, **kwargs):
        connection_kwargs.append(kwargs)
        return original_connection(self, connection_string, **kwargs)

    def start_heartbeat(self, queue_name, connection, errors):
        heartbeat_queues.append(queue_name)
        return None

    monkeypatch.setattr(amqp_exchange.PulsarExchange, "connection", connection)
    monkeypatch.setattr(
        amqp_exchange.PulsarExchange, "_PulsarExchange__start_heartbeat", start_heartbeat
    )
    return connection_kwargs, heartbeat_queues


@skip_unless_module("kombu")
def test_factory_defaults_heartbeat():
    exchange = amqp_exchange_factory.get_exchange(TEST_CONNECTION, "factory_hb_default", {})
    assert exchange._PulsarExchange__heartbeat == amqp_exchange.DEFAULT_HEARTBEAT


@skip_unless_module("kombu")
@pytest.mark.parametrize("value", [False, 0, "false", "0", "off", ""])
def test_factory_disables_heartbeat(value):
    """``false`` and ``0`` are the documented opt-outs; py-amqp treats a falsy
    client heartbeat as a hard disable and ignores the broker's proposal."""
    exchange = amqp_exchange_factory.get_exchange(
        TEST_CONNECTION, "factory_hb_off", {"amqp_heartbeat": value},
    )
    assert exchange._PulsarExchange__heartbeat == 0


@skip_unless_module("kombu")
@pytest.mark.parametrize("value,expected", [
    (60, 60),
    ("580", 580),
    (" 60 ", 60),
    (True, amqp_exchange.DEFAULT_HEARTBEAT),
])
def test_factory_coerces_heartbeat(value, expected):
    """Galaxy destination params and Pulsar's ini config hand over strings. A
    non-numeric heartbeat raises TypeError inside py-amqp's tune handshake, and
    TypeError is not in recoverable_exceptions - it kills the consumer thread.
    """
    exchange = amqp_exchange_factory.get_exchange(
        TEST_CONNECTION, "factory_hb_coerce", {"amqp_heartbeat": value},
    )
    heartbeat = exchange._PulsarExchange__heartbeat
    assert heartbeat == expected
    assert isinstance(heartbeat, int)


@skip_unless_module("kombu")
@pytest.mark.timeout(15)
def test_consume_passes_configured_heartbeat(monkeypatch):
    connection_kwargs, heartbeat_queues = spy_on_consume(monkeypatch)
    exchange = amqp_exchange.PulsarExchange(TEST_CONNECTION, "hb_consume", heartbeat=42)
    exchange.consume("setup", callback=None, check=ConsumeOnce())
    assert [kwargs["heartbeat"] for kwargs in connection_kwargs] == [42]
    assert heartbeat_queues == ["setup"]


@skip_unless_module("kombu")
@pytest.mark.timeout(15)
def test_consume_with_heartbeat_disabled_starts_no_thread(monkeypatch):
    connection_kwargs, heartbeat_queues = spy_on_consume(monkeypatch)
    exchange = amqp_exchange.PulsarExchange(TEST_CONNECTION, "hb_consume_off", heartbeat=0)
    exchange.consume("setup", callback=None, check=ConsumeOnce())
    assert [kwargs["heartbeat"] for kwargs in connection_kwargs] == [0]
    assert heartbeat_queues == []


@skip_unless_module("kombu")
@pytest.mark.timeout(15)
def test_heartbeat_does_not_leak_between_exchanges(monkeypatch):
    """consume() must not stash the heartbeat in its own default argument: that
    dict is shared process-wide, so an exchange with heartbeats disabled would
    negotiate one with the broker while starting no thread to send it, and the
    broker would drop the connection every couple of intervals forever.
    """
    connection_kwargs, _ = spy_on_consume(monkeypatch)
    default_exchange = amqp_exchange.PulsarExchange(TEST_CONNECTION, "hb_leak_default")
    default_exchange.consume("setup", callback=None, check=ConsumeOnce())
    disabled_exchange = amqp_exchange.PulsarExchange(TEST_CONNECTION, "hb_leak_off", heartbeat=0)
    disabled_exchange.consume("setup", callback=None, check=ConsumeOnce())
    assert [kwargs["heartbeat"] for kwargs in connection_kwargs] == [
        amqp_exchange.DEFAULT_HEARTBEAT, 0,
    ]


class StopConsuming:
    """``check`` object letting ``consume()`` run until ``stop()`` is called."""

    def __init__(self):
        self.stopped = threading.Event()

    def stop(self):
        self.stopped.set()

    def __bool__(self):
        return not self.stopped.is_set()


@skip_unless_module("kombu")
@pytest.mark.timeout(30)
@pytest.mark.parametrize("tls", [False, True], ids=["tcp", "tls"])
def test_consumer_reconnects_when_heartbeats_show_broker_lost(tmp_path, caplog, tls):
    """GALAXY-MAIN-6D: a consumer reconnects when its heartbeat thread finds the broker gone.

    The broker drops off without closing the connection, so reading from it raises nothing,
    and only the missing heartbeats show that it is lost. The heartbeat thread used to log
    that as an error and exit, leaving the consumer to drain the dead connection forever,
    and, over TLS, unable to stop, because closing it waited for the broker to answer.
    """
    ssl_context = None
    connect_ssl = None
    if tls:
        cert_path, key_path = write_self_signed_certificate(tmp_path)
        ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ssl_context.load_cert_chain(cert_path, key_path)
        connect_ssl = {"cert_reqs": ssl.CERT_NONE}
    broker = FakeAmqpBroker(lost_connections=1, ssl_context=ssl_context)
    exchange = amqp_exchange.PulsarExchange(
        broker.url, "heartbeat_lost", connect_ssl=connect_ssl, heartbeat=1,
    )
    check = StopConsuming()
    consumer = threading.Thread(target=exchange.consume, args=("status_update", None, check), daemon=True)
    consumer.start()
    try:
        # py-amqp gives up on the broker after two heartbeat intervals without data from it.
        assert broker.wait_for_consumers(2, timeout=15), "consumer did not reconnect"
    finally:
        check.stop()
        consumer.join(10)
        broker.stop()
    assert not consumer.is_alive(), "consumer did not stop"
    # The new connection is closed with Connection.Close (the lost one cannot record one).
    assert broker.connections_closed == [1]
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == []
    assert "Got ConnectionForced, will retry: Too many heartbeats missed" in caplog.messages


def test_publish_kwds_no_retry_by_default():
    """Without an explicit opt-in we leave kombu's defaults alone, so existing
    deployments don't get surprise retry behavior; the persistent outbox is
    the primary durability layer."""
    publish_kwds = amqp_exchange_factory.parse_amqp_publish_kwds({})
    assert "retry" not in publish_kwds
    assert "retry_policy" not in publish_kwds


def test_publish_kwds_retry_true_populates_default_policy():
    """When the operator opts into retries we fill in bounded defaults so a
    single hiccup doesn't drop a message before the outbox sees it."""
    publish_kwds = amqp_exchange_factory.parse_amqp_publish_kwds({"amqp_publish_retry": True})
    assert publish_kwds["retry"] is True
    assert publish_kwds["retry_policy"] == amqp_exchange_factory.DEFAULT_PUBLISH_RETRY_POLICY


def test_publish_kwds_explicit_retry_policy_wins_over_defaults():
    publish_kwds = amqp_exchange_factory.parse_amqp_publish_kwds({
        "amqp_publish_retry": True,
        "amqp_publish_retry_max_retries": 99,
        "amqp_publish_retry_interval_start": 7,
    })
    assert publish_kwds["retry"] is True
    assert publish_kwds["retry_policy"]["max_retries"] == 99
    assert publish_kwds["retry_policy"]["interval_start"] == 7
    # Non-overridden defaults are still filled in.
    assert publish_kwds["retry_policy"]["interval_max"] == amqp_exchange_factory.DEFAULT_PUBLISH_RETRY_POLICY["interval_max"]


class StoreSharedWithAnotherHandler(MessageQueueUUIDStore):
    """Publish store in which a second process acknowledges a UUID mid-scan.

    Galaxy job handlers share the publish store directory, and whichever handler
    consumes an acknowledgement removes its UUID. ``acknowledge(uuid, after)``
    arranges for a second store on the same directory to remove ``uuid`` right
    after this store has listed it, read its time or read its payload.
    """

    def __init__(self, persistence_directory):
        super().__init__(persistence_directory)
        self.other_handler_store = MessageQueueUUIDStore(persistence_directory)
        self.acknowledged_uuid = None
        self.acknowledged_after = None

    def acknowledge(self, uuid, after):
        self.acknowledged_uuid = uuid
        self.acknowledged_after = after

    def __other_handler_acknowledges(self, uuid, after):
        if uuid is not None and uuid == self.acknowledged_uuid and after == self.acknowledged_after:
            del self.other_handler_store[uuid]
            self.acknowledged_uuid = None

    def __iter__(self):
        listed = super().__iter__()
        self.__other_handler_acknowledges(self.acknowledged_uuid, "listing")
        return listed

    def get_time(self, key):
        mtime = super().get_time(key)
        self.__other_handler_acknowledges(key, "get_time")
        return mtime

    def __getitem__(self, key):
        payload = super().__getitem__(key)
        self.__other_handler_acknowledges(key, "payload_read")
        return payload


@skip_unless_module("kombu")
@pytest.mark.timeout(15)
@pytest.mark.parametrize("acknowledged_after", ["listing", "get_time", "payload_read"])
def test_republish_survives_acknowledgement_by_another_handler(tmp_path, acknowledged_after):
    """A UUID another handler acknowledges during the scan used to raise
    KeyError and end the acknowledgement manager thread, so that handler never
    republished an unacknowledged message again.
    """
    exchange = amqp_exchange.PulsarExchange(TEST_CONNECTION, f"ack_race_{acknowledged_after}")
    # Attached after construction so that no acknowledgement manager thread
    # scans the store concurrently with the call under test.
    store = StoreSharedWithAnotherHandler(str(tmp_path))
    exchange.publish_uuid_store = store
    with exchange.connection(exchange.url) as connection:
        setup_queue = exchange._PulsarExchange__queue("setup")(connection.default_channel)
        setup_queue.declare()
        exchange.publish("setup", {"job_id": "1"})
        exchange.publish("setup", {"job_id": "2"})
        acknowledged_uuid, unacknowledged_uuid = sorted(store)
        long_ago = time.time() - 10 * amqp_exchange.DEFAULT_REPUBLISH_TIME
        for uuid in (acknowledged_uuid, unacknowledged_uuid):
            os.utime(tmp_path / "acknowledge_uuids" / uuid, (long_ago, long_ago))
        store.acknowledge(acknowledged_uuid, after=acknowledged_after)
        failed = set()

        exchange.republish_unacknowledged(failed)

        assert list(store) == [unacknowledged_uuid]
        assert store.get_time(unacknowledged_uuid) > long_ago
        assert failed == set()
        republished = []
        message = setup_queue.get(no_ack=True)
        while message is not None:
            if message.payload.get(amqp_exchange.ACK_FORCE_NOACK_KEY):
                republished.append(message.payload[amqp_exchange.ACK_UUID_KEY])
            message = setup_queue.get(no_ack=True)
        if acknowledged_after == "payload_read":
            # Its payload was already loaded, so it goes out once more; the
            # consumer drops the duplicate.
            assert sorted(republished) == [acknowledged_uuid, unacknowledged_uuid]
        else:
            assert republished == [unacknowledged_uuid]


def wait_for(condition, timeout=5):
    deadline = time.time() + timeout
    while not condition():
        assert time.time() < deadline, "timed out"
        time.sleep(0.02)


def drain(exchange, connection, name):
    """Payloads of the messages waiting on queue ``name``, removing them."""
    queue = exchange._PulsarExchange__queue(name)(connection.default_channel)
    queue.declare()
    payloads = []
    message = queue.get(no_ack=True)
    while message is not None:
        payloads.append(message.payload)
        message = queue.get(no_ack=True)
    return payloads


def pulsar_and_galaxy(tmp_path, manager_name):
    """A Pulsar server exchange and the Galaxy client manager consuming its status updates."""
    pulsar_exchange = amqp_exchange.PulsarExchange(TEST_CONNECTION, manager_name, republish_time=0)
    # Attached after construction so that no acknowledgement manager thread
    # republishes behind the test's back.
    pulsar_exchange.publish_uuid_store = MessageQueueUUIDStore(str(tmp_path / "pulsar"))
    client_manager = MessageQueueClientManager(
        TEST_CONNECTION,
        manager=manager_name,
        amqp_acknowledge=True,
        persistence_directory=str(tmp_path / "galaxy"),
    )
    return pulsar_exchange, client_manager


@skip_unless_module("kombu")
@pytest.mark.timeout(15)
def test_status_update_failing_in_galaxy_is_published_again(tmp_path):
    """Galaxy used to acknowledge a status update before handling it, so Pulsar
    never sent one again that Galaxy failed to handle, for instance while its
    database was unreachable, and the job stayed running in Galaxy forever.
    """
    pulsar_exchange, client_manager = pulsar_and_galaxy(tmp_path, "status_redelivery")
    consume_store = client_manager.exchange.consume_uuid_store
    attempts = []

    def galaxy_callback(body):
        attempts.append(body["status"])
        if len(attempts) == 1:
            raise Exception("server closed the connection unexpectedly")

    with pulsar_exchange.connection(pulsar_exchange.url) as connection:
        drain(pulsar_exchange, connection, "status_update")
        drain(pulsar_exchange, connection, "status_update_ack")
        client_manager.ensure_has_status_update_callback(galaxy_callback)
        try:
            pulsar_exchange.publish("status_update", {"job_id": "1", "status": "complete"})
            (status_uuid,) = list(pulsar_exchange.publish_uuid_store)
            wait_for(lambda: len(attempts) == 1)
            # Recorded while the callback ran, forgotten when it failed.
            wait_for(lambda: list(consume_store) == [])

            pulsar_exchange.republish_unacknowledged(set())
            wait_for(lambda: len(attempts) == 2)
            wait_for(lambda: list(consume_store) == [status_uuid])
            acknowledgements = []
            wait_for(lambda: acknowledgements.extend(drain(pulsar_exchange, connection, "status_update_ack")) or acknowledgements)
            # Only the attempt that succeeded acknowledged the message.
            assert acknowledgements == [{amqp_exchange.ACK_UUID_RESPONSE_KEY: status_uuid}]

            # Acknowledgement lost, Pulsar publishes it once more: Galaxy
            # acknowledges it again without handling it again.
            pulsar_exchange.republish_unacknowledged(set())
            wait_for(lambda: acknowledgements.extend(drain(pulsar_exchange, connection, "status_update_ack")) or len(acknowledgements) == 2)
            assert acknowledgements[1] == {amqp_exchange.ACK_UUID_RESPONSE_KEY: status_uuid}
            assert attempts == ["complete", "complete"]
        finally:
            client_manager.shutdown(ensure_cleanup=True)


@skip_unless_module("kombu")
@pytest.mark.timeout(15)
def test_status_update_failing_in_galaxy_without_acknowledgements_keeps_consumer_alive():
    """Without acknowledgements nothing publishes a failed update again, but
    the consumer must go on handling the next ones.
    """
    pulsar_exchange = amqp_exchange.PulsarExchange(TEST_CONNECTION, "status_noack")
    client_manager = MessageQueueClientManager(TEST_CONNECTION, manager="status_noack")
    attempts = []

    def galaxy_callback(body):
        attempts.append(body["job_id"])
        if body["job_id"] == "1":
            raise Exception("server closed the connection unexpectedly")

    with pulsar_exchange.connection(pulsar_exchange.url) as connection:
        drain(pulsar_exchange, connection, "status_update")
        client_manager.ensure_has_status_update_callback(galaxy_callback)
        try:
            pulsar_exchange.publish("status_update", {"job_id": "1", "status": "complete"})
            pulsar_exchange.publish("status_update", {"job_id": "2", "status": "complete"})
            wait_for(lambda: attempts == ["1", "2"])
            assert client_manager.callback_thread.is_alive()
        finally:
            client_manager.shutdown(ensure_cleanup=True)


@skip_unless_module("kombu")
@pytest.mark.timeout(15)
def test_status_update_reaching_shut_down_client_manager_is_not_acknowledged(tmp_path):
    """The requeued message used to be acknowledged and its UUID recorded, so
    the next consumer skipped it as already handled.
    """
    pulsar_exchange, client_manager = pulsar_and_galaxy(tmp_path, "status_inactive")
    client_manager.shutdown()
    attempts = []
    handle_message = client_manager.exchange._PulsarExchange__handle_message
    with pulsar_exchange.connection(pulsar_exchange.url) as connection:
        drain(pulsar_exchange, connection, "status_update")
        drain(pulsar_exchange, connection, "status_update_ack")
        pulsar_exchange.publish("status_update", {"job_id": "1", "status": "complete"})
        status_queue = pulsar_exchange._PulsarExchange__queue("status_update")(connection.default_channel)
        message = status_queue.get()

        handle_message(functools.partial(client_manager.callback_wrapper, attempts.append), message.payload, message)

        assert attempts == []
        assert list(client_manager.exchange.consume_uuid_store) == []
        assert drain(pulsar_exchange, connection, "status_update_ack") == []
        # Requeued for the next consumer.
        assert [payload["job_id"] for payload in drain(pulsar_exchange, connection, "status_update")] == ["1"]


@skip_unless_module("kombu")
@pytest.mark.timeout(15)
@pytest.mark.parametrize("limit", ["files", "blocks"])
def test_publish_survives_unwritable_publish_store(tmp_path, monkeypatch, limit):
    """An over quota publish store used to keep the message from being sent at
    all. It must be sent, and still be published again until acknowledged.
    """
    exchange = amqp_exchange.PulsarExchange(TEST_CONNECTION, f"publish_store_{limit}", republish_time=0)
    store = exchange.publish_uuid_store = MessageQueueUUIDStore(str(tmp_path))
    FullDisk(monkeypatch, tmp_path, limit=limit)
    with exchange.connection(exchange.url) as connection:
        drain(exchange, connection, "status_update")
        drain(exchange, connection, "status_update_ack")
        exchange.publish("status_update", {"job_id": "1", "status": "failed"})
        (sent,) = drain(exchange, connection, "status_update")
        assert sent["status"] == "failed"
        ack_uuid = sent[amqp_exchange.ACK_UUID_KEY]

        exchange.republish_unacknowledged(set())
        (sent_again,) = drain(exchange, connection, "status_update")
        assert sent_again[amqp_exchange.ACK_UUID_KEY] == ack_uuid

        exchange.publish("status_update_ack", {amqp_exchange.ACK_UUID_RESPONSE_KEY: ack_uuid})
        consume_until(exchange, "status_update_ack", lambda: list(store) == [])
        exchange.republish_unacknowledged(set())
        assert drain(exchange, connection, "status_update") == []


@skip_unless_module("kombu")
def test_failed_publish_is_not_held_in_memory(tmp_path, monkeypatch):
    """The outbox publishes again what failed to publish, under a new UUID. Holding
    the failed attempts too would grow memory with every retry of a broker outage.
    """
    exchange = amqp_exchange.PulsarExchange(TEST_CONNECTION, "publish_store_broker_down")
    exchange.publish_uuid_store = MessageQueueUUIDStore(str(tmp_path))
    FullDisk(monkeypatch, tmp_path)

    def connection(*args, **kwds):
        raise ConnectionRefusedError("broker down")

    monkeypatch.setattr(exchange, "connection", connection)
    with pytest.raises(ConnectionRefusedError):
        exchange.publish("status_update", {"job_id": "1", "status": "failed"})
    assert list(exchange.publish_uuid_store) == []


def consume_until(exchange, name, condition, callback=None):
    """Consume queue ``name`` in a thread until ``condition()`` is true."""
    check = StopConsuming()
    consumer = threading.Thread(target=exchange.consume, args=(name, callback, check), daemon=True)
    consumer.start()
    try:
        wait_for(condition)
    finally:
        check.stop()
        consumer.join(10)


@skip_unless_module("kombu")
@pytest.mark.timeout(30)
@pytest.mark.parametrize("limit", ["files", "blocks"])
def test_consumer_goes_on_with_unwritable_consume_store(tmp_path, monkeypatch, limit):
    """An over quota consume store used to hold up the queue. Without a file to be had, the
    consumer reconnected for every delivery of the first message, and never got to the next.
    With an empty file left behind, it took the redelivered message for one already handled,
    and acknowledged it without handling it.
    """
    publisher = amqp_exchange.PulsarExchange(TEST_CONNECTION, f"consume_store_{limit}", republish_time=0)
    publisher.publish_uuid_store = MessageQueueUUIDStore(str(tmp_path / "publisher"))
    consumer = amqp_exchange.PulsarExchange(TEST_CONNECTION, f"consume_store_{limit}")
    consumer.consume_uuid_store = MessageQueueUUIDStore(str(tmp_path / "consumer"))
    FullDisk(monkeypatch, tmp_path / "consumer", limit=limit)
    handled = []

    def callback(body, message):
        handled.append(body["job_id"])
        message.ack()

    with publisher.connection(publisher.url) as connection:
        drain(publisher, connection, "setup")
        drain(publisher, connection, "setup_ack")
        for job_id in ("1", "2"):
            publisher.publish("setup", {"job_id": job_id})
        published = sorted(publisher.publish_uuid_store)
        acknowledged = []

        def acknowledged_count():
            acknowledged.extend(ack[amqp_exchange.ACK_UUID_RESPONSE_KEY] for ack in drain(publisher, connection, "setup_ack"))
            return len(acknowledged)

        consume_until(consumer, "setup", lambda: acknowledged_count() >= 2, callback)
        assert handled == ["1", "2"]
        assert sorted(acknowledged) == published

        # A message published again is acknowledged again, not handled again.
        publisher.republish_unacknowledged(set())
        consume_until(consumer, "setup", lambda: acknowledged_count() >= 4, callback)
        assert handled == ["1", "2"]


__all__ = ["test_amqp"]

import copy
import functools
import logging
import socket
import threading
import uuid
from time import (
    sleep,
    time,
)
from typing import Optional

from packaging.version import parse as parse_version

try:
    from kombu import __version__ as kombu_version
    from kombu.connection import Connection
    from kombu.entity import (
        Exchange,
        Queue,
    )
    from kombu.exceptions import OperationalError
    from kombu.messaging import Consumer
    from kombu.pools import producers
    KOMBU_AVAILABLE = True
except ImportError:
    KOMBU_AVAILABLE = False

try:
    from amqp.exceptions import (
        ConnectionForced,
        RecoverableChannelError,
        RecoverableConnectionError,
    )
    AMQP_AVAILABLE = True
except ImportError:
    AMQP_AVAILABLE = False

log = logging.getLogger(__name__)


KOMBU_UNAVAILABLE = "Attempting to bind to AMQP message queue, but kombu dependency unavailable"
AMQP_UNAVAILABLE = "Attempting to bind to AMQP message queue, but pyampq dependency unavailable"

DEFAULT_EXCHANGE_NAME = "pulsar"
DEFAULT_EXCHANGE_TYPE = "direct"
# Set timeout to periodically give up looking and check if polling should end.
DEFAULT_TIMEOUT = 0.2
DEFAULT_HEARTBEAT = 580

DEFAULT_RECONNECT_CONSUMER_WAIT = 1
DEFAULT_HEARTBEAT_WAIT = 1
DEFAULT_HEARTBEAT_JOIN_TIMEOUT = 10
# How long closing a connection whose broker stopped answering may wait for it.
LOST_CONNECTION_CLOSE_TIMEOUT = 1

ACK_QUEUE_SUFFIX = "_ack"
ACK_UUID_KEY = 'acknowledge_uuid'
ACK_QUEUE_KEY = 'acknowledge_queue'
ACK_SUBMIT_QUEUE_KEY = 'acknowledge_submit_queue'
ACK_UUID_RESPONSE_KEY = 'acknowledge_uuid_response'
ACK_FORCE_NOACK_KEY = 'force_noack'
DEFAULT_ACK_MANAGER_SLEEP = 15
DEFAULT_REPUBLISH_TIME = 30
MINIMUM_KOMBU_VERSION_PUBLISH_TIMEOUT = parse_version("5.2.0")


class PulsarExchange:
    """ Utility for publishing and consuming structured Pulsar queues using kombu.
    This is shared between the server and client - an exchange should be setup
    for each manager (or in the case of the client, each manager one wished to
    communicate with.)

    Each Pulsar manager is defined solely by name in the scheme, so only one Pulsar
    should target each AMQP endpoint or care should be taken that unique
    manager names are used across Pulsar servers targeting the same AMQP endpoint -
    and in particular only one such Pulsar should define an default manager with
    name _default_.
    """

    def __init__(
        self,
        url,
        manager_name,
        amqp_key_prefix=None,
        connect_ssl=None,
        timeout=DEFAULT_TIMEOUT,
        publish_kwds={},
        publish_uuid_store=None,
        consume_uuid_store=None,
        republish_time=DEFAULT_REPUBLISH_TIME,
        durable=True,
        heartbeat=DEFAULT_HEARTBEAT,
    ):
        """
        """
        if not KOMBU_AVAILABLE:
            raise Exception(KOMBU_UNAVAILABLE)
        if not AMQP_AVAILABLE:
            raise Exception(AMQP_UNAVAILABLE)
        # conditional imports and type checking prevent us from doing this at the module level.
        self.recoverable_exceptions = (
            ConnectionResetError,  # https://github.com/galaxyproject/pulsar/issues/328
            TimeoutError,
            socket.timeout,
            # Needed as long as py-ampq raises plain OSError:
            # https://github.com/celery/py-amqp/blob/a92dd037712b5b7b1622f4f9d83157d095c90910/amqp/transport.py#L584
            OSError,
            ConnectionForced,  # e.g. connection closed on rabbitmq sigterm
            RecoverableConnectionError,  # connection closed
            RecoverableChannelError,  # publish time out
            OperationalError,  # ConnectionRefusedError, e.g. when getting a new connection while rabbitmq is down
        )
        self.__kombu_version = parse_version(kombu_version)
        self.__url = url
        self.__manager_name = manager_name
        self.__amqp_key_prefix = amqp_key_prefix
        self.__connect_ssl = connect_ssl
        self.__durable = bool(durable)
        self.__exchange = Exchange(
            DEFAULT_EXCHANGE_NAME, DEFAULT_EXCHANGE_TYPE, durable=self.__durable,
        )
        self.__timeout = timeout
        self.__republish_time = republish_time
        # 0 disables heartbeats; py-amqp raises TypeError on a non-numeric value
        # and that is not a recoverable exception, so normalize here as well as
        # in the factory to protect direct construction.
        self.__heartbeat = int(heartbeat or 0)
        # Be sure to log message publishing failures.
        if publish_kwds.get("retry", False) and "retry_policy" not in publish_kwds:
            publish_kwds["retry_policy"] = {}
        self.__publish_kwds = publish_kwds
        self.publish_uuid_store = publish_uuid_store
        self.consume_uuid_store = consume_uuid_store
        self.publish_ack_lock = threading.Lock()
        # Ack manager should sleep before checking for
        # republishes, but if that changes, need to drain the
        # queue once before the ack manager starts doing its
        # thing
        self.ack_manager_thread = self.__start_ack_manager()

    @staticmethod
    def __publish_errback(exc, interval, publish_log_prefix=""):
        log.error("%sConnection error while publishing: %r", publish_log_prefix, exc, exc_info=exc)
        log.info("%sRetrying in %s seconds", publish_log_prefix, interval)

    @property
    def url(self):
        return self.__url

    @property
    def acks_enabled(self):
        return self.publish_uuid_store is not None

    def consume(self, queue_name, callback, check=True, connection_kwargs=None):
        # Copy rather than mutate: a shared default dict here would apply one
        # exchange's heartbeat to every later consumer in the process.
        connection_kwargs = dict(connection_kwargs or {})
        connection_kwargs.setdefault("heartbeat", self.__heartbeat)
        queue = self.__queue(queue_name)
        log.debug("Consuming queue '%s'", queue)
        callbacks = [functools.partial(self.__handle_message, callback)]
        while check:
            heartbeat_thread = None
            # The heartbeat thread adds the error that showed the broker gone.
            heartbeat_errors = []
            try:
                with self.connection(self.__url, **connection_kwargs) as connection:
                    with Consumer(connection, queues=[queue], callbacks=callbacks, accept=['json']):
                        if self.__heartbeat:
                            # Taken while connected: once the connection is lost, kombu's
                            # ``connection`` property opens a new one instead.
                            transport_connection = connection.connection
                            heartbeat_thread = self.__start_heartbeat(queue_name, connection, heartbeat_errors)
                        while check and connection.connected and not heartbeat_errors:
                            try:
                                connection.drain_events(timeout=self.__timeout)
                            except (socket.timeout, TimeoutError):
                                pass
                        if heartbeat_errors:
                            # Without this, a connection that died without the socket
                            # noticing (no FIN or RST from the broker) would be drained
                            # for good, and nothing more consumed from the queue. A failed
                            # heartbeat write also ends the loop, through ``connected``.
                            self.__discard_connection(connection, transport_connection)
                            raise heartbeat_errors[0]
            except self.recoverable_exceptions as exc:
                self.__handle_io_error(exc, heartbeat_thread)
            except BaseException:
                log.exception("Problem consuming queue, consumer quitting in problematic fashion!")
                raise
        log.info("Done consuming queue %s" % queue_name)

    def __handle_message(self, callback, body, message):
        """Pass a consumed message to ``callback``, acknowledging it to its publisher only if that succeeds.

        A message that requests acknowledgement stays in its publisher's store until the
        acknowledgement arrives, and the publisher republishes it until then. Acknowledging only
        after ``callback`` returns therefore makes a message whose callback raised, say because
        the consumer's database was unreachable, come back instead of being lost. ``callback``
        acknowledges the message to the broker itself, as before.
        """
        if ACK_UUID_RESPONSE_KEY in body:
            # The consumer of an ack queue has received an ack, remove it from the store
            ack_uuid = body[ACK_UUID_RESPONSE_KEY]
            log.debug('Got acknowledgement for UUID %s, will remove from store', ack_uuid)
            try:
                with self.publish_ack_lock:
                    del self.publish_uuid_store[ack_uuid]
            except KeyError:
                log.warning('Cannot remove UUID %s from store, already removed', ack_uuid)
            message.ack()
            return
        if ACK_UUID_KEY not in body:
            if callback is not None and not self.__call(callback, body, message):
                log.warning('Message on queue %s was not handled and will not be published '
                            'again, enable acknowledgements to retry such messages',
                            message.delivery_info.get('routing_key'))
            return
        ack_uuid = body[ACK_UUID_KEY]
        ack_queue = body[ACK_QUEUE_KEY]
        if self.consume_uuid_store is None:
            log.warning('Received an ack request (UUID: %s, response queue: '
                        '%s) but ack UUID persistence is not enabled, check '
                        'your config', ack_uuid, ack_queue)
        elif ack_uuid in self.consume_uuid_store:
            # This message has been handled before, or is being handled by a
            # consumer sharing the store: acknowledge it without passing it on.
            log.warning('Message with UUID %s on queue %s has already '
                        'been performed, skipping callback', ack_uuid, ack_queue)
            self.__acknowledge(ack_uuid, ack_queue)
            message.ack()
            return
        else:
            # Recorded before the callback runs, so that a republished copy
            # reaching another consumer meanwhile is not handled twice.
            self.consume_uuid_store[ack_uuid] = time()
        if callback is not None and not self.__call(callback, body, message):
            log.warning('Message with UUID %s on queue %s was not handled, not '
                        'acknowledging it so that it is published again', ack_uuid, ack_queue)
            if self.consume_uuid_store is not None:
                try:
                    del self.consume_uuid_store[ack_uuid]
                except KeyError:
                    pass
            return
        self.__acknowledge(ack_uuid, ack_queue)

    @staticmethod
    def __call(callback, body, message):
        """Run ``callback``, returning whether it succeeded; ack a failed message to the broker if it did not."""
        try:
            callback(body, message)
            return True
        except Exception as exc:
            # The callback logs its own traceback.
            log.warning('Failed to handle message: %r', exc)
            if not message.acknowledged:
                # Redelivering it right away would most likely fail again.
                message.ack()
            return False

    def __acknowledge(self, ack_uuid, ack_queue):
        log.debug('Acknowledging UUID %s on queue %s', ack_uuid, ack_queue)
        self.publish(ack_queue, {ACK_UUID_RESPONSE_KEY: ack_uuid})

    def __handle_io_error(self, exc: BaseException, heartbeat_thread: Optional[threading.Thread] = None):
        # In testing, errno is None
        log.warning('Got %s, will retry: %s', exc.__class__.__name__, exc)
        try:
            if heartbeat_thread:
                heartbeat_thread.join(DEFAULT_HEARTBEAT_JOIN_TIMEOUT)
        except Exception:
            log.exception("Failed to join heartbeat thread, this is bad?")
        try:
            sleep(DEFAULT_RECONNECT_CONSUMER_WAIT)
        except Exception:
            log.exception("Interrupted sleep while waiting to reconnect to message queue, may restart unless problems encountered.")

    @staticmethod
    def __discard_connection(connection, transport_connection):
        """Close a connection whose broker stopped answering, without waiting for the broker.

        Closing a TLS connection waits for the broker's close_notify on a socket that has no
        timeout, which a lost broker never sends.
        """
        sock = getattr(transport_connection, "sock", None)
        if sock is not None:
            sock.settimeout(LOST_CONNECTION_CLOSE_TIMEOUT)
        # Unlike release(), collect() does not send AMQP's Connection.Close and wait for CloseOk.
        connection.collect()

    def heartbeat(self, connection, errors):
        """Send heartbeats on ``connection``, and check that the broker's arrive, until it closes.

        If the broker is gone (no heartbeats from it, or sending one fails), add the
        error to ``errors`` and return: the consumer then reconnects, and logs the error.
        """
        log.debug('AMQP heartbeat thread alive')
        try:
            while connection.connected:
                connection.heartbeat_check()
                sleep(DEFAULT_HEARTBEAT_WAIT)
        except self.recoverable_exceptions as exc:
            log.debug('AMQP heartbeat found the connection lost: %r', exc)
            errors.append(exc)
        except BaseException:
            log.exception("Problem with heartbeat, leaving heartbeat method in problematic state!")
            raise
        log.debug('AMQP heartbeat thread exiting')

    def publish(self, name, payload):
        # Consider optionally disabling if throughput becomes main concern.
        transaction_uuid = uuid.uuid1()
        key = self.__queue_name(name)
        publish_log_prefix = self.__publish_log_prefex(transaction_uuid)
        log.debug("%sBegin publishing to key %s", publish_log_prefix, key)
        ack_uuid = None
        if (self.acks_enabled and not name.endswith(ACK_QUEUE_SUFFIX) and
                ACK_FORCE_NOACK_KEY not in payload):
            # Publishing a message on a normal queue and it's not a republish
            # (or explicitly forced do-not-ack), so add ack keys
            ack_uuid = str(transaction_uuid)
            ack_queue = name + ACK_QUEUE_SUFFIX
            payload[ACK_UUID_KEY] = ack_uuid
            payload[ACK_QUEUE_KEY] = ack_queue
            payload[ACK_SUBMIT_QUEUE_KEY] = name
            self.publish_uuid_store[ack_uuid] = payload
            log.debug('Requesting acknowledgement of UUID %s on queue %s', ack_uuid, ack_queue)
        try:
            self.__publish(key, payload, publish_log_prefix)
        except Exception:
            if ack_uuid is not None:
                # The caller knows that this failed, and the status outbox publishes the payload
                # again with a new UUID. Each attempt would otherwise add a copy in memory.
                self.publish_uuid_store.discard_held(ack_uuid)
            raise

    def __publish(self, key, payload, publish_log_prefix):
        with self.connection(self.__url) as connection, producers[connection].acquire(block=True) as producer:
            log.debug("%sHave producer for publishing to key %s", publish_log_prefix, key)
            publish_kwds = self.__prepare_publish_kwds(publish_log_prefix)
            producer.publish(
                payload,
                serializer='json',
                exchange=self.__exchange,
                declare=[self.__exchange],
                routing_key=key,
                **publish_kwds
            )
            log.debug("%sPublished to key %s", publish_log_prefix, key)

    def ack_manager(self):
        log.debug('Acknowledgement manager thread alive')
        failed = set()
        try:
            while True:
                sleep(DEFAULT_ACK_MANAGER_SLEEP)
                self.republish_unacknowledged(failed)
        except Exception:
            log.exception("Problem with acknowledgement manager, leaving ack_manager method in problematic state!")
            raise
        log.debug('Acknowledgement manager thread exiting')

    def republish_unacknowledged(self, failed):
        """Republish the messages whose acknowledgement is overdue.

        ``publish_ack_lock`` only serializes the threads of this process. The
        publish store is a directory shared by every process that publishes to
        and consumes the acknowledgement queues of this manager (e.g. all Galaxy
        job handlers), so any of them can remove a UUID while it is examined
        here. A UUID that is gone has been acknowledged and is skipped.
        """
        with self.publish_ack_lock:
            self.publish_uuid_store.persist_held()
            for unack_uuid in self.publish_uuid_store:
                try:
                    last_published = self.publish_uuid_store.get_time(unack_uuid)
                except KeyError:
                    self.__acknowledged_by_other_process(unack_uuid, failed)
                    continue
                if last_published < time() - self.__republish_time:
                    payload = self.__get_payload(unack_uuid, failed)
                    if payload is None:
                        continue
                    payload[ACK_FORCE_NOACK_KEY] = True
                    resubmit_queue = payload[ACK_SUBMIT_QUEUE_KEY]
                    log.debug('UUID %s has not been acknowledged, '
                              'republishing original message on queue %s',
                              unack_uuid, resubmit_queue)
                    try:
                        self.publish(resubmit_queue, payload)
                        try:
                            self.publish_uuid_store.set_time(unack_uuid)
                        except KeyError:
                            self.__acknowledged_by_other_process(unack_uuid, failed)
                    except self.recoverable_exceptions as e:
                        self.__handle_io_error(e)
                        continue

    def __get_payload(self, uuid, failed):
        """Retry reading a message from the publish_uuid_store once, delete on the second failure."""
        # Caller should have the publish_uuid_store lock
        try:
            return self.publish_uuid_store[uuid]
        except KeyError:
            self.__acknowledged_by_other_process(uuid, failed)
        except Exception as exc:
            msg = "Failed to load payload from publish store for UUID %s, %s: %s"
            if uuid in failed:
                log.error(msg, uuid, "discarding", str(exc))
                self.__discard_publish_uuid(uuid, failed)
            else:
                log.error(msg, uuid, "will try agan", str(exc))
                failed.add(uuid)
        return None

    def __acknowledged_by_other_process(self, uuid, failed):
        log.debug('UUID %s was acknowledged through another process sharing the publish store', uuid)
        failed.discard(uuid)

    def __discard_publish_uuid(self, uuid, failed):
        try:
            del self.publish_uuid_store[uuid]
            failed.discard(uuid)
        except Exception as exc:
            log.error("Failed to discard UUID %s from publish store: %s", uuid, str(exc))

    def __prepare_publish_kwds(self, publish_log_prefix):
        if "retry_policy" in self.__publish_kwds:
            publish_kwds = copy.deepcopy(self.__publish_kwds)

            def errback(exc, interval):
                return PulsarExchange.__publish_errback(exc, interval, publish_log_prefix)
            publish_kwds["retry_policy"]["errback"] = errback
        else:
            publish_kwds = dict(self.__publish_kwds)
        if self.__kombu_version < MINIMUM_KOMBU_VERSION_PUBLISH_TIMEOUT:
            log.warning(f"kombu version {kombu_version} does not support timeout argument to publish. Consider updating to 5.2.0 or newer")
            publish_kwds.pop("timeout", None)
        if self.__durable and "delivery_mode" not in publish_kwds:
            publish_kwds["delivery_mode"] = 2
        return publish_kwds

    def __publish_log_prefex(self, transaction_uuid=None):
        prefix = ""
        if transaction_uuid:
            prefix = "[publish:%s] " % str(transaction_uuid)
        return prefix

    def connection(self, connection_string, **kwargs):
        if "ssl" not in kwargs:
            kwargs["ssl"] = self.__connect_ssl
        return Connection(connection_string, **kwargs)

    def __queue(self, name):
        queue_name = self.__queue_name(name)
        queue = Queue(
            queue_name,
            self.__exchange,
            routing_key=queue_name,
            durable=self.__durable,
        )
        return queue

    def __queue_name(self, name):
        key_prefix = self.__key_prefix()
        queue_name = f'{key_prefix}_{name}'
        return queue_name

    def __key_prefix(self):
        if self.__amqp_key_prefix is not None:
            key_prefix = self.__amqp_key_prefix
        else:
            if self.__manager_name == "_default_":
                key_prefix = "pulsar_"
            else:
                key_prefix = "pulsar_%s_" % self.__manager_name
        return key_prefix

    def __start_heartbeat(self, queue_name, connection, errors):
        thread_name = "consume-heartbeat-%s" % (self.__queue_name(queue_name))
        thread = threading.Thread(name=thread_name, target=self.heartbeat, args=(connection, errors))
        thread.start()
        return thread

    def __start_ack_manager(self):
        if self.acks_enabled:
            thread_name = "acknowledgement-manager"
            thread = threading.Thread(name=thread_name, target=self.ack_manager)
            thread.daemon = True
            thread.start()
            return thread

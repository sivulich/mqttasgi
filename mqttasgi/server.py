import os
import asyncio
import logging
import signal
import sys
import threading
from collections import deque
from itertools import zip_longest
import paho.mqtt.client as mqtt
from .utils import get_application

_logger = logging.getLogger(__name__)

# paho-mqtt 2.0 introduced CallbackAPIVersion; detect which API is available
_PAHO_MQTT_V2 = hasattr(mqtt, 'CallbackAPIVersion')

# Seconds to wait for the broker to answer CONNECT before giving up on the attempt
_CONNACK_TIMEOUT = 10
# Upper bound, in seconds, of the reconnect and consumer restart delays
_MAX_BACKOFF = 30
# Seconds to wait on shutdown for pending packets to be written
_FLUSH_TIMEOUT = 2
# A consumer that crashes on this many messages within the window restarts with a delay
_MESSAGE_CRASH_LIMIT = 10
_MESSAGE_CRASH_WINDOW = 10


def _topic_filter(subscription):
    """Topic filter matched by a subscription, without any `$share/<group>/` prefix."""
    if subscription.startswith('$share/'):
        parts = subscription.split('/', 2)
        if len(parts) == 3:
            return parts[2]
    return subscription


def _filters_overlap(a, b):
    """Whether some topic matches both topic filters."""
    for x, y in zip_longest(a.split('/'), b.split('/')):
        if '#' in (x, y):
            return True
        if x != y and (None in (x, y) or '+' not in (x, y)):
            return False
    return True


def _session_present(flags):
    """Whether the broker kept our session. paho 1.x passes a dict, 2.x an object."""
    if isinstance(flags, dict):
        return bool(flags.get('session present'))
    return bool(getattr(flags, 'session_present', False))


class Server(object):
    def __init__(self, application, host, port, username=None, password=None,
                 client_id=2407, mqtt_type_pub=None, mqtt_type_usub=None, mqtt_type_sub=None,
                 mqtt_type_msg=None, connect_max_retries=3, logger=None, clean_session=True, cert=None, key=None, ca_cert=None,
                 use_ssl=False, transport ="tcp", max_pending_messages=1000):

        self.application_type = application
        self.application_data = {}
        self.base_scope = {
            'type': 'mqtt',
            'version': '2.4',
            'spec_version': '0.1'
        }
        if logger is None:
            self.log = _logger
        else:
            self.log = logger

        self.host = host
        self.port = port
        # paho-mqtt requires client_id to be a string; coerce any legacy integer values
        self.client_id = str(client_id) if client_id is not None else ""
        self.transport = transport
        client_kwargs = dict(
            client_id=self.client_id,
            transport=self.transport,
            userdata={"server": self, "host": self.host, "port": self.port},
            clean_session=clean_session,
        )
        if _PAHO_MQTT_V2:
            self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, **client_kwargs)
        else:
            self.client = mqtt.Client(**client_kwargs)

        self.client.enable_logger(self.log)
        self.username = username
        self.password = password
        # certificates
        self.cert = cert
        self.key = key
        self.ca_cert = ca_cert
        self.use_ssl = use_ssl
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_subscribe = self._on_subscribe
        self.connect_max_retries = connect_max_retries
        self.client.on_message = lambda client, userdata, message: \
            self._mqtt_receive(-1, message.topic, message.payload, message.qos)

        # The asyncio event loop drives the socket, see _watch_socket
        self.client.on_socket_open = self._on_socket_open
        self.client.on_socket_close = self._on_socket_close
        self.client.on_socket_register_write = self._on_socket_register_write
        self.client.on_socket_unregister_write = self._on_socket_unregister_write

        self.stop = False
        self.loop = None
        self._loop_thread = None
        self._watched_fd = None
        self._read_scheduled = False
        self._link_waiter = None
        self._client_lock = None
        self._link_up = False  # the broker accepted the connection
        self._cancelling = False  # shutdown is cancelling the remaining tasks
        self._exit_code = 0

        # Reading stops while a consumer has this many messages waiting, 0 to never stop
        self.max_pending_messages = max_pending_messages
        self._reading_paused = False
        self._paused_recently = False
        self._dropped = 0  # publishes lost since the last connection

        self.topics_subscription = {}
        # topic filter -> subscriptions using it ('a/b' and '$share/group/a/b' share one)
        self._filter_subscriptions = {}
        # topics unsubscribed while offline, a persistent session still holds them
        self._pending_unsubscribes = set()
        # topic -> message id of the SUBSCRIBE the broker hasn't confirmed, None if not sent
        self._unconfirmed_subscriptions = {}
        self._shared_subscriptions = set()
        self.topic_queues = {}

        self.mqtt_type_pub = mqtt_type_pub or "mqtt.pub"
        self.mqtt_type_sub = mqtt_type_sub or "mqtt.sub"
        self.mqtt_type_usub = mqtt_type_usub or "mqtt.usub"
        self.mqtt_type_msg = mqtt_type_msg or "mqtt.msg"

    def _on_connect(self, client, userdata, flags, *args):
        # paho 1.x: args = (rc,)
        # paho 2.x: args = (reason_code, properties)
        reason = args[0] if args else 0
        if getattr(reason, 'is_failure', reason != 0):
            self.log.error("[mqttasgi][connection][refused] - Broker {}:{} refused the connection: {}".format(
                self.host, self.port, reason if _PAHO_MQTT_V2 else mqtt.connack_string(reason)))
            self._notify_link(False)
            return

        self.log.info("[mqttasgi][connection][connected] - Connected to {}:{}".format(self.host, self.port))
        self._link_up = True
        self._restore_subscriptions(_session_present(flags))
        self._report_dropped()
        self._notify_link(True)
        self._update_reader()
        for app_id in self.application_data:
            try:
                self.application_data[app_id]['receive'].put_nowait({
                    'type': 'mqtt.connect',
                    'mqtt': {

                    }
                })
            except Exception as e:
                self.log.error("[mqttasgi][mqtt][connect] - Cant add to queue"
                               "of {}".format(app_id))
                self.log.exception(e)

    def _on_disconnect(self, client, userdata, *args):
        # paho 1.x: args = (rc,)
        # paho 2.x: args = (disconnect_flags, reason_code, properties)
        self.log.warning("[mqttasgi][connection][disconnected] - Disconnected from {}:{}".format(self.host, self.port))
        self._notify_link(False)

    def _on_subscribe(self, client, userdata, mid, *args):
        for topic, pending_mid in [*self._unconfirmed_subscriptions.items()]:
            if pending_mid == mid:
                del self._unconfirmed_subscriptions[topic]

    def _send_subscribe(self, topic, qos):
        _, mid = self.client.subscribe(topic, qos)
        self._unconfirmed_subscriptions[topic] = mid

    def _restore_subscriptions(self, session_present):
        """
        Bring the broker in line with our subscriptions. It forgets them when the session is
        lost. When it isn't, only the ones it never confirmed are sent, because subscribing
        again makes the broker repeat the retained messages.
        """
        for topic in self._pending_unsubscribes:
            if not self.topics_subscription.get(topic, {}).get('apps'):
                self.client.unsubscribe(topic)
        self._pending_unsubscribes.clear()
        for topic, status in self.topics_subscription.items():
            if status['apps'] and (not session_present or topic in self._unconfirmed_subscriptions):
                self._send_subscribe(topic, status['qos'])

    # Socket handling. paho reports which socket events it needs and the event loop
    # calls it back when they happen, so nothing here blocks or polls.

    def _on_socket_open(self, client, userdata, sock):
        # _connect_once connects in a thread and watches the socket itself. paho may also
        # reconnect from within a callback, to downgrade the protocol for old brokers.
        if threading.get_ident() == self._loop_thread:
            self._watch_socket(sock)

    def _on_socket_close(self, client, userdata, sock):
        self._unwatch_socket()

    def _on_socket_register_write(self, client, userdata, sock):
        if self._watched_fd is not None:
            self.loop.add_writer(self._watched_fd, self._on_socket_writable)

    def _on_socket_unregister_write(self, client, userdata, sock):
        if self._watched_fd is not None:
            self.loop.remove_writer(self._watched_fd)

    def _watch_socket(self, sock):
        self._unwatch_socket()
        self._watched_fd = sock.fileno()
        self._update_reader()
        if self.client.want_write():
            self.loop.add_writer(self._watched_fd, self._on_socket_writable)

    def _unwatch_socket(self):
        if self._watched_fd is not None:
            self.loop.remove_reader(self._watched_fd)
            self.loop.remove_writer(self._watched_fd)
            self._watched_fd = None
        self._link_up = False

    def _can_read(self):
        # Not while shutting down: paho would acknowledge messages that nobody handles.
        # While connecting the answer of the broker has to be read, even if paused.
        return not self.stop and not (self._reading_paused and self._link_up)

    def _update_reader(self):
        if self._watched_fd is not None:
            if self._can_read():
                self.loop.add_reader(self._watched_fd, self._on_socket_readable)
            else:
                self.loop.remove_reader(self._watched_fd)

    def _pause_reading_if_behind(self, app_id):
        """Leave the messages in the broker when a consumer can't keep up."""
        pending = self.application_data[app_id]['receive'].qsize()
        if self.max_pending_messages and pending >= self.max_pending_messages and not self._reading_paused:
            self.log.warning("[mqttasgi][mqtt][receive] - Application {} has {} messages waiting, "
                             "reading is paused until it catches up".format(app_id, pending))
            self._reading_paused = self._paused_recently = True
            self._update_reader()

    def _resume_reading_if_ready(self):
        if self._reading_paused and all(data['receive'].qsize() <= self.max_pending_messages // 2
                                        for data in self.application_data.values()):
            self.log.info("[mqttasgi][mqtt][receive] - Reading resumed")
            self._reading_paused = False
            self._update_reader()
            if self._watched_fd is not None and not self._read_scheduled:
                # TLS may already hold data, which the selector would not report
                self._read_scheduled = True
                self.loop.call_soon(self._on_socket_readable)

    def _on_socket_readable(self):
        self._read_scheduled = False
        if self._watched_fd is None or not self._can_read():
            return
        try:
            self.client.loop_read()
        except Exception as e:
            self._abort(e)
            return
        # TLS may hold decrypted data that the selector knows nothing about
        sock = self.client.socket()
        if sock is not None and hasattr(sock, 'pending') and sock.pending() > 0 and not self._read_scheduled:
            self._read_scheduled = True
            self.loop.call_soon(self._on_socket_readable)

    def _on_socket_writable(self):
        try:
            self.client.loop_write()
        except Exception as e:
            self._abort(e)

    def _abort(self, exception):
        self.log.error("[mqttasgi][connection] - Unexpected error, shutting down", exc_info=exception)
        self._unwatch_socket()
        self._exit_code = 1
        self.loop.create_task(self.shutdown('Exception in receive loop'))

    def _notify_link(self, connected):
        if self._link_waiter is not None and not self._link_waiter.done():
            self._link_waiter.set_result(connected)

    async def _wait_link(self, timeout):
        """Wait for the connection to be accepted (True) or lost (False), None on timeout."""
        waiter = self._link_waiter = self.loop.create_future()
        await asyncio.wait([waiter], timeout=timeout)
        self._link_waiter = None
        return waiter.result() if waiter.done() else None

    def _get_client_lock(self):
        # Created on first use: before Python 3.10 a lock binds to the loop it is created in
        if self._client_lock is None:
            self._client_lock = asyncio.Lock()
        return self._client_lock

    async def _connect_once(self):
        """Make one connection attempt, return whether the broker accepted it."""
        try:
            # connect() blocks on DNS, TCP and TLS, so it runs in a thread. The lock keeps
            # consumers from using the client meanwhile.
            async with self._get_client_lock():
                self._unwatch_socket()
                await self.loop.run_in_executor(None, self.client.connect, self.host, self.port)
                self._watch_socket(self.client.socket())
        except Exception as e:
            self.log.error("[mqttasgi][connect] - Connection to %s:%s failed: %s", self.host, self.port, e)
            self.log.debug("[mqttasgi][connect] - Connection error", exc_info=True)
            return False
        accepted = await self._wait_link(_CONNACK_TIMEOUT)
        if accepted is None:
            self.log.error("[mqttasgi][connect] - No answer from %s:%s", self.host, self.port)
            self._unwatch_socket()
        return bool(accepted)

    async def _reconnect(self):
        """Retry until connected, return False once connect_max_retries is exhausted."""
        tries = 0
        while not self.stop and (tries < self.connect_max_retries or self.connect_max_retries == 0):
            await asyncio.sleep(min(tries, _MAX_BACKOFF))
            self.log.info("[mqttasgi][connection][reconnect] - Attempting {} reconnect".format(tries))
            if await self._connect_once():
                self.log.warning("[mqttasgi][connection][reconnect] - Reconnected after {} attempts".format(tries))
                return True
            tries += 1
        return False

    def _mqtt_receive(self, subscription, topic, payload, qos):
        if subscription == -1:
            self.log.warning("[mqttasgi][mqtt][receive] - Received message that no app is subscribed"
                           " to topic:{} adding to queue".format(topic))
            if topic not in self.topic_queues:
                self.topic_queues[topic] = []

            self.topic_queues[topic] += [{
                        'topic': topic,
                        'payload': payload,
                        'qos': qos
                    }]
            return

        apps = set()
        for topic_subscription in self._filter_subscriptions[_topic_filter(subscription)]:
            apps |= self.topics_subscription[topic_subscription]['apps']

        for app_id in apps:
            if self.application_data[app_id].get('finished'):
                continue
            try:
                self.application_data[app_id]['receive'].put_nowait({
                    'type': 'mqtt.msg',
                    'mqtt': {
                        'topic': topic,
                        'payload': payload,
                        'qos': qos
                    }
                })
            except Exception as e:
                self.log.error("[mqttasgi][mqtt][receive] - Cant add to queue"
                               "of {}".format(app_id))
                self.log.exception(e)
            else:
                self._pause_reading_if_behind(app_id)
        self.log.debug("[mqttasgi][mqtt][receive] - Added message to queue app_ids:{} topic:{}".format(apps, topic))

    def _configure_client(self):
        if self.username:
            self.client.username_pw_set(username=self.username, password=self.password)

        # Any TLS option enables TLS. Without a CA the system ones are used.
        if self.use_ssl or self.cert or self.key or self.ca_cert:
            if self.key and not self.cert:
                raise ValueError("A TLS key requires a TLS certificate")
            self.client.tls_set(
                ca_certs=self.ca_cert or None,
                certfile=self.cert or None,
                keyfile=self.key or None,
            )

    async def mqtt_receive_loop(self):
        try:
            self._configure_client()
            connected = await self._connect_once() or await self._reconnect()
            self.log.info("MQTT loop start")
            connected_at = self.loop.time()
            while connected and not self.stop:
                # Keepalive. Reads and writes are driven by the socket callbacks.
                if self._paused_recently:
                    # The answer to our ping may be stuck behind messages we haven't read. paho
                    # would take that as a dead connection, so make it forget about the ping.
                    self.client._ping_t = 0
                    self._paused_recently = self._reading_paused
                self.client.loop_misc()
                if self.client.socket() is not None:
                    await self._wait_link(1)
                    continue
                if self.loop.time() - connected_at < 1:
                    # Accepted and dropped right away, e.g. by another client using our id
                    await asyncio.sleep(1)
                connected = await self._reconnect()
                connected_at = self.loop.time()
        except Exception as e:
            self.log.exception(e)
            self._exit_code = 1
            await self.shutdown('Exception in receive loop')
            return
        if not self.stop:
            self.log.error("[mqttasgi][connection] - Failed to connect after {} retries".format(
                self.connect_max_retries))
            self._exit_code = 1
            await self.shutdown('CONNECTION_ERROR')

    async def mqtt_publish(self, app_id, msg):
        mqqt_publication = msg['mqtt']
        self.log.debug("[mqttasgi][app][publish] - Application {} publishing at {}:{}"
                     .format(app_id, mqqt_publication['topic'], mqqt_publication.get('qos', 1)))
        qos = mqqt_publication.get('qos', 1)
        if qos == 0 and not self._link_up:
            # Nothing keeps a QoS 0 message until the connection is back
            self._drop_publish(app_id, mqqt_publication['topic'], 'there is no connection')
            return
        info = self.client.publish(
            mqqt_publication['topic'],
            mqqt_publication['payload'],
            qos=qos,
            retain=mqqt_publication.get('retain', False))
        if info.rc == mqtt.MQTT_ERR_QUEUE_SIZE:
            self._drop_publish(app_id, mqqt_publication['topic'], 'too many messages are waiting to be sent')

    def _drop_publish(self, app_id, topic, reason):
        self._dropped += 1
        if self._dropped == 1 or self._dropped % 1000 == 0:
            self.log.error("[mqttasgi][app][publish] - Message of application {} to {} was lost, {} "
                           "({} lost since the last connection)".format(app_id, topic, reason, self._dropped))

    def _report_dropped(self):
        if self._dropped:
            self.log.error("[mqttasgi][app][publish] - {} messages were lost before reconnecting".format(self._dropped))
            self._dropped = 0

    async def mqtt_subscribe(self, app_id, msg):
        mqqt_subscritpion = msg['mqtt']
        topic = mqqt_subscritpion['topic']
        qos = mqqt_subscritpion['qos']
        if topic not in self.topics_subscription:
            self.topics_subscription[topic] = {'qos': -1, 'apps': set()}
        status = self.topics_subscription[topic]
        qos_diff = qos - status['qos']

        if topic in self.application_data[app_id]['subscriptions'] and \
                qos == self.application_data[app_id]['subscriptions'][topic]:

            self.log.warning(
                "[mqttasgi][app][subscribe] - Subscription of {} to {}:{} already exists".format(app_id, topic,
                                                                                                      qos))
        self.application_data[app_id]['subscriptions'][topic] = qos

        if qos_diff > 0 and len(status['apps']) > 0:
            self.log.debug(
                "[mqttasgi][app][subscribe] - Subscription to {} must be updated to QOS: {}".format(topic, qos))
            self.client.unsubscribe(topic)
            self._send_subscribe(topic, qos)
            status['qos'] = qos
        elif len(status['apps']) == 0:
            self.log.debug("[mqttasgi][app][subscribe] - Subscription to {}:{}".format(topic, qos))
            topic_filter = _topic_filter(topic)
            self._filter_subscriptions.setdefault(topic_filter, set()).add(topic)
            self.client.message_callback_add(topic_filter, lambda client, userdata,
                                                           message: self._mqtt_receive(topic, message.topic,
                                                                                       message.payload,
                                                                                       message.qos))
            self._warn_shared_overlap(topic)
            self._send_subscribe(topic, qos)
            status['qos'] = qos
        else:
            self.log.debug(
                "[mqttasgi][app][subscribe] - Subscription to {}:{} has {} listeners".format(topic, status['qos'],
                                                                                                  len(status['apps']) + 1))
        status['apps'].add(app_id)
        self.topics_subscription[topic] = status
        flushed_topics = []
        for msg_topic in self.topic_queues:
            if mqtt.topic_matches_sub(_topic_filter(topic), msg_topic):
                self.log.info(
                    "[mqttasgi][app][subscribe] - Flushing {} with {} messages"
                        .format(msg_topic, len(self.topic_queues[msg_topic])))
                while len(self.topic_queues[msg_topic]) > 0:
                    msg = self.topic_queues[msg_topic].pop(0)
                    try:
                        self.application_data[app_id]['receive'].put_nowait({
                            'type': 'mqtt.msg',
                            'mqtt': msg
                        })
                    except Exception as e:
                        self.log.error("[mqttasgi][mqtt][receive] - Cant add to queue"
                                       "of {}".format(app_id))
                        self.log.exception(e)
                flushed_topics += [msg_topic]

        for msg_topic in flushed_topics:
            del self.topic_queues[msg_topic]
        if flushed_topics:
            self._pause_reading_if_behind(app_id)

    def _warn_shared_overlap(self, topic):
        """
        MQTT 3.1.1 doesn't tell which subscription a message is for. If a shared one overlaps
        with another, its consumer gets the messages of both.
        """
        shared = topic.startswith('$share/')
        for other in (self.topics_subscription if shared else self._shared_subscriptions):
            if other != topic and self.topics_subscription[other]['apps'] and \
                    _filters_overlap(_topic_filter(topic), _topic_filter(other)):
                self.log.warning(
                    "[mqttasgi][app][subscribe] - Subscriptions {} and {} overlap, so messages of the shared "
                    "group are not balanced. Use separate mqttasgi instances for them".format(topic, other))
        if shared:
            self._shared_subscriptions.add(topic)

    async def mqtt_unsubscribe(self, app_id, msg, soft=False):
        mqqt_unsubscritpion = msg['mqtt']
        topic = mqqt_unsubscritpion['topic']
        if topic not in self.topics_subscription:
            self.log.error("[mqttasgi][app][unsubscribe] - Tried to unsubscribe from non existing topic {}".format(topic))
            return
        status = self.topics_subscription[topic]

        if app_id not in self.topics_subscription[topic]['apps']:
            self.log.error(
                "[mqttasgi][app][unsubscribe] - App {} tried to unsubscribe from a topic it's not subsribed to {}"
                    .format(app_id, topic))
            return

        if topic in self.application_data[app_id]['subscriptions']:
            del self.application_data[app_id]['subscriptions'][topic]


        if len(status['apps']) == 1:
            if not soft:
                result, _ = self.client.unsubscribe(topic)
                if result != mqtt.MQTT_ERR_SUCCESS:
                    self._pending_unsubscribes.add(topic)
            self._unconfirmed_subscriptions.pop(topic, None)
            self._shared_subscriptions.discard(topic)
            topic_filter = _topic_filter(topic)
            self._filter_subscriptions[topic_filter].discard(topic)
            if not self._filter_subscriptions[topic_filter]:
                del self._filter_subscriptions[topic_filter]
                self.client.message_callback_remove(topic_filter)
            self.topics_subscription[topic] = {'qos': 0, 'apps': set()}
            self.log.debug("[mqttasgi][app][unsubscribe] - {} Unsubscribed from {}".format('Soft' if soft else '',
                                                                                           topic))
        elif len(status['apps']) > 1:
            self.log.debug(
                "[mqttasgi][app][unsubscribe] - Subscription to {}:{} has {} listeners"
                    .format(topic, status['qos'], len(status['apps']) - 1))

            self.topics_subscription[topic]['apps'].remove(app_id)

    async def mqttasgi_worker_spawn(self, app_id, msg):
        if app_id != 0:
            self.log.error("[mqttasgi][app][worker.spawn] - Application {} tried to create a worker, not allowed!"
                           .format(app_id))
            return
        new_app_id = msg['command']['app_id']
        new_consumer_path = msg['command']['consumer_path']
        new_consumer_params = msg['command']['consumer_params']
        self.create_application(new_app_id, consumer_path=new_consumer_path,
                                      consumer_parameters=new_consumer_params)

        self.application_data[new_app_id]['receive'].put_nowait({
            'type': 'mqtt.connect',
            'mqtt': {

            }
        })
        pass

    async def mqttasgi_worker_kill(self, app_id, msg):
        if app_id != 0:
            self.log.error("[mqttasgi][app][worker.kill] - Application {} tried to kill a worker, not allowed!"
                           .format(app_id))
            return
        new_app_id = msg['command']['app_id']
        await self.delete_application(new_app_id)
        pass

    async def _application_send(self, app_id, msg):
        action_map = {
            self.mqtt_type_pub: self.mqtt_publish,
            self.mqtt_type_sub: self.mqtt_subscribe,
            self.mqtt_type_usub: self.mqtt_unsubscribe,
            'mqttasgi.worker.spawn': self.mqttasgi_worker_spawn,
            'mqttasgi.worker.kill': self.mqttasgi_worker_kill,
        }
        try:
            if app_id not in self.application_data:
                self.log.warning("[mqttasgi][app][send] - Application {} does not exist!"
                               .format(app_id))
            elif msg['type'] in (self.mqtt_type_pub, self.mqtt_type_sub, self.mqtt_type_usub):
                async with self._get_client_lock():
                    await action_map[msg['type']](app_id, msg)
                    # Send now if possible, the consumer may keep the event loop busy after this
                    if self._watched_fd is not None:
                        self._on_socket_writable()
            else:
                await action_map[msg['type']](app_id, msg)
        except Exception as e:
            self.log.error("[mqttasgi][app][send] - Exception "
                           "of {}".format(app_id))
            self.log.exception(e)

    async def shutdown(self, signum):
        """Cleanup tasks tied to the service's shutdown."""
        self.log.warning(f"MQTTASGI Received signal {signum}, terminating")
        self.stop=True
        self._update_reader()
        for app_id in self.application_data:
            self._close_application(self.application_data[app_id])
        self.log.warning("MQTTASGI Waiting for all applications to close")
        await asyncio.gather(*[self.application_data[app_id]["task"] for app_id in self.application_data],
                             return_exceptions=True)
        # The socket closes once DISCONNECT, and everything queued before it, is written
        if self._watched_fd is not None:
            self.client.disconnect()
            deadline = self.loop.time() + _FLUSH_TIMEOUT
            while self.client.socket() is not None and self.loop.time() < deadline:
                await asyncio.sleep(0.01)
        tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        self.log.info(f"Cancelling {len(tasks)} outstanding tasks")
        self._cancelling = True
        [task.cancel() for task in tasks]
        await asyncio.gather(*tasks, return_exceptions=True)
        self.log.info("Shutdown complete")
        self.loop.stop()

    def create_application(self, app_id, instance_type='worker', consumer_path=None, consumer_parameters=None):
        scope = {}
        if consumer_parameters is not None:
            scope = {**consumer_parameters}
        scope = {**scope, **self.base_scope, 'app_id': app_id, 'instance_type': instance_type}
        if app_id in self.application_data:
            self.log.error('[mqttasgi][app][worker.spawn] - Tried to create a fork with same ID,'
                         ' ignoring! Verify your code!')
            return
        if consumer_path is None:
            application = self.application_type
        else:
            application = get_application(consumer_path)
        data = {
            'receive': asyncio.Queue(),
            'closing': asyncio.Event(),
            'subscriptions': {},
            'returned': deque(),  # taken by a crashed instance, but not handled
            'finished': False,  # stopped by itself, gets no more messages
            'started': False,  # an instance asked for its first event
            'connect_seen': False,
            'handling': None,  # type of the event being handled, None while idle
        }
        self.application_data[app_id] = data
        data['task'] = self.loop.create_task(self._run_application(app_id, application, scope, data))

    def _close_application(self, data):
        data['closing'].set()
        data['receive'].put_nowait({'type': 'mqtt.disconnect', 'mqtt': {}})

    async def _run_instance(self, app_id, application, scope, data):
        """Run one instance of a consumer, until it finishes or crashes."""
        active = True
        # A new instance has to go through connect() even if the broker connected earlier
        replay_connect = data['connect_seen']
        data['handling'] = None

        async def receive():
            nonlocal replay_connect
            data['started'] = True
            data['handling'] = None
            if replay_connect:
                replay_connect = False
                message = {'type': 'mqtt.connect', 'mqtt': {}}
            elif data['returned']:
                message = data['returned'].popleft()
            else:
                message = await data['receive'].get()
                self._resume_reading_if_ready()
            data['handling'] = message['type']
            if message['type'] == 'mqtt.connect':
                data['connect_seen'] = True
            return message

        def unread(message):
            """Give back an event that was received but not handled, see MqttConsumer."""
            data['handling'] = None
            if message['type'] != 'mqtt.connect':
                data['returned'].append(message)

        async def send(message):
            # Tasks left behind by a finished instance must not act for the next one
            if active:
                await self._application_send(app_id, message)
            else:
                self.log.debug("[mqttasgi][app][send] - Ignored {} from a finished instance of application {}"
                               .format(message['type'], app_id))

        receive.unread = unread
        try:
            await application({**scope}, receive=receive, send=send)
        finally:
            active = False

    async def _run_application(self, app_id, application, scope, data):
        """
        Run a consumer until it is closed. If it crashes the error is logged and a new
        instance takes over the remaining messages, after going through connect() again.
        """
        delay = 0
        message_crashes = deque(maxlen=_MESSAGE_CRASH_LIMIT)
        while True:
            started_at = self.loop.time()
            try:
                await self._run_instance(app_id, application, scope, data)
                if not data['closing'].is_set():
                    # It stopped by itself. Nobody reads its queue anymore, so stop filling it
                    self.log.warning("[mqttasgi][app][finished] - Application {} finished".format(app_id))
                    data['finished'] = True
                    data['receive'] = asyncio.Queue()
                    self._resume_reading_if_ready()
                return
            except (Exception, asyncio.CancelledError):
                # Something the consumer awaited may have been cancelled, not this task
                if self._cancelling:
                    raise
                self.log.exception("[mqttasgi][app][crash] - Application {} crashed".format(app_id))

            if data['closing'].is_set():
                return
            now = self.loop.time()
            if app_id == 0 and not data['started']:
                # It never asked for an event, so this isn't a working application
                self._exit_code = 1
                self.loop.create_task(self.shutdown('APPLICATION_ERROR'))
                return
            if data['handling'] == 'mqtt.msg':
                # That message is gone, so restart right away. Unless it keeps happening: the
                # consumer may cause these messages itself, by publishing in connect().
                message_crashes.append(now)
                often = len(message_crashes) == _MESSAGE_CRASH_LIMIT and \
                    now - message_crashes[0] < _MESSAGE_CRASH_WINDOW
                delay = 1 if often else 0
            elif now - started_at > _MAX_BACKOFF:
                delay = 1
            else:
                delay = min(max(1, delay * 2), _MAX_BACKOFF)
            self.log.warning("[mqttasgi][app][crash] - Restarting application {} in {}s".format(app_id, delay))
            if delay:
                try:
                    await asyncio.wait_for(data['closing'].wait(), delay)
                    return
                except asyncio.TimeoutError:
                    pass

    async def delete_application(self, app_id):
        if app_id not in self.application_data:
            self.log.error('[mqttasgi][app][worker.kill] - Tried to kill an instance that doesnt exist, ignoring! '
                         'Verify your code!')
            return

        self._close_application(self.application_data[app_id])
        # Apps can decide whether to unsubscribe or not, to mantain a queue of messages in the broker
        for topic in [*self.application_data[app_id]['subscriptions']]:
            await self.mqtt_unsubscribe(app_id, {'mqtt': {'topic': topic}}, soft=True)

        del self.application_data[app_id]
        self._resume_reading_if_ready()
        if len(self.application_data.keys()) == 0:
            self.log.error(
                "[mqttasgi][unsubscribe][kill] - All applications where killed, exiting!"
            )
            await self.shutdown("no-apps")

    def handle_exception(self, loop, context):
        # context["message"] will always be there; but context["exception"] may not
        msg = context.get("exception", context["message"])
        self.log.info(f"Caught exception: {msg}")

    def run(self):
        """Run until shut down. Returns the exit code of the process, 1 if the server gave up."""
        self.stop = False
        self._cancelling = False
        self._exit_code = 0
        if sys.platform == 'win32':
            # The default loop on Windows can't watch sockets
            loop = asyncio.SelectorEventLoop()
        else:
            loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self.loop = loop
        self._loop_thread = threading.get_ident()

        try:
            for signame in ('SIGINT', 'SIGTERM'):
                loop.add_signal_handler(
                    getattr(signal, signame),
                    lambda signame=signame: asyncio.create_task(self.shutdown(signame)),
                )
        except (NotImplementedError, RuntimeError):
            # NotImplementedError: running on Windows
            # RuntimeError: running in a non-main thread (e.g. during testing)
            pass
        # loop.set_exception_handler(self.handle_exception)
        self.log.info("MQTTASGI initialized. The complete MQTT ASGI protocol server.")
        self.log.info("MQTTASGI Event loops running forever, press Ctrl+C to interrupt.")
        self.log.info("pid %s: send SIGINT or SIGTERM to exit." % os.getpid())

        self.create_application(0, instance_type='master')

        loop.create_task(self.mqtt_receive_loop())

        try:
            loop.run_forever()
        finally:
            loop.run_until_complete(loop.shutdown_asyncgens())
            if self._watched_fd is not None:
                # Not a clean shutdown, e.g. KeyboardInterrupt on Windows
                self.client.disconnect()
                self.client.loop_write()
                self._unwatch_socket()
            loop.close()
        return self._exit_code

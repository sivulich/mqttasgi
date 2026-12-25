import os
import asyncio
import logging
import signal
import sys
import threading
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


def _topic_filter(subscription):
    """Topic filter matched by a subscription, without any `$share/<group>/` prefix."""
    if subscription.startswith('$share/'):
        parts = subscription.split('/', 2)
        if len(parts) == 3:
            return parts[2]
    return subscription


class Server(object):
    def __init__(self, application, host, port, username=None, password=None,
                 client_id=2407, mqtt_type_pub=None, mqtt_type_usub=None, mqtt_type_sub=None,
                 mqtt_type_msg=None, connect_max_retries=3, logger=None, clean_session=True, cert=None, key=None, ca_cert=None,
                 use_ssl=False, transport ="tcp"):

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

        self.topics_subscription = {}
        # topic filter -> subscriptions using it ('a/b' and '$share/group/a/b' share one)
        self._filter_subscriptions = {}
        # topics unsubscribed while offline, a persistent session still holds them
        self._pending_unsubscribes = set()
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
        self._restore_subscriptions()
        self._notify_link(True)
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

    def _restore_subscriptions(self):
        """Bring the broker in line with our subscriptions, it forgets them when the session is lost."""
        for topic in self._pending_unsubscribes:
            if not self.topics_subscription.get(topic, {}).get('apps'):
                self.client.unsubscribe(topic)
        self._pending_unsubscribes.clear()
        for topic, status in self.topics_subscription.items():
            if status['apps']:
                self.client.subscribe(topic, status['qos'])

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
        self.loop.add_reader(self._watched_fd, self._on_socket_readable)
        if self.client.want_write():
            self.loop.add_writer(self._watched_fd, self._on_socket_writable)

    def _unwatch_socket(self):
        if self._watched_fd is not None:
            self.loop.remove_reader(self._watched_fd)
            self.loop.remove_writer(self._watched_fd)
            self._watched_fd = None

    def _on_socket_readable(self):
        self._read_scheduled = False
        if self._watched_fd is None:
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
            await self.shutdown('Exception in receive loop')
            return
        if not self.stop:
            self.log.error("[mqttasgi][connection] - Failed to connect after {} retries".format(
                self.connect_max_retries))
            await self.shutdown('CONNECTION_ERROR')

    async def mqtt_publish(self, app_id, msg):
        mqqt_publication = msg['mqtt']
        self.log.debug("[mqttasgi][app][publish] - Application {} publishing at {}:{}"
                     .format(app_id, mqqt_publication['topic'], mqqt_publication.get('qos', 1)))
        self.client.publish(
            mqqt_publication['topic'],
            mqqt_publication['payload'],
            qos=mqqt_publication.get('qos', 1),
            retain=mqqt_publication.get('retain', False))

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
            self.client.subscribe(topic, qos)
            status['qos'] = qos
        elif len(status['apps']) == 0:
            self.log.debug("[mqttasgi][app][subscribe] - Subscription to {}:{}".format(topic, qos))
            topic_filter = _topic_filter(topic)
            self._filter_subscriptions.setdefault(topic_filter, set()).add(topic)
            self.client.message_callback_add(topic_filter, lambda client, userdata,
                                                           message: self._mqtt_receive(topic, message.topic,
                                                                                       message.payload,
                                                                                       message.qos))
            self.client.subscribe(topic, qos)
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
        }
        self.application_data[app_id] = data
        data['task'] = self.loop.create_task(self._run_application(app_id, application, scope, data))

    def _close_application(self, data):
        data['closing'].set()
        data['receive'].put_nowait({'type': 'mqtt.disconnect', 'mqtt': {}})

    async def _run_application(self, app_id, application, scope, data):
        """
        Run a consumer until it is closed. If it crashes the error is logged and a new
        instance takes over the remaining messages, after going through connect() again.
        """
        connect_seen = False
        delay = 0
        while True:
            replay_connect = connect_seen
            handling = None  # type of the event being handled, None while idle

            async def receive():
                nonlocal connect_seen, replay_connect, handling
                handling = None
                if replay_connect:
                    replay_connect = False
                    message = {'type': 'mqtt.connect', 'mqtt': {}}
                else:
                    message = await data['receive'].get()
                handling = message['type']
                connect_seen = connect_seen or handling == 'mqtt.connect'
                return message

            started_at = self.loop.time()
            try:
                await application({**scope}, receive=receive,
                                  send=lambda message: self._application_send(app_id, message))
                return
            except Exception:
                self.log.exception("[mqttasgi][app][crash] - Application {} crashed".format(app_id))

            if data['closing'].is_set():
                return
            if handling == 'mqtt.msg':
                # That message is gone, so restarting right away can't loop on it
                delay = 0
            elif self.loop.time() - started_at > _MAX_BACKOFF:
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
        self.stop = False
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


"""
Regression tests for connection handling, delivery and consumer crashes.

Most of them run the Server against a private mosquitto broker that the test can
stop, restart and reconfigure. They are skipped when mosquitto is not installed.
"""

import asyncio
import itertools
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections import deque

import paho.mqtt.client as mqtt
import pytest
from asgiref.sync import async_to_sync
from channels.exceptions import StopConsumer
from channels.layers import get_channel_layer

from mqttasgi.consumers import MqttConsumer
from mqttasgi.server import Server, _PAHO_MQTT_V2, _filters_overlap, _topic_filter


def wait_for(condition, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


class Broker:
    def __init__(self, path):
        self.config = path / 'mosquitto.conf'
        self.process = None
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            self.port = s.getsockname()[1]

    def start(self, *options):
        lines = [f'listener {self.port} 127.0.0.1', *(options or ['allow_anonymous true'])]
        self.config.write_text('\n'.join(lines) + '\n')
        self.process = subprocess.Popen(['mosquitto', '-c', str(self.config)],
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if not wait_for(self._accepts_connections, 3):
            self.stop()
            pytest.skip('mosquitto failed to start')

    def _accepts_connections(self):
        try:
            socket.create_connection(('127.0.0.1', self.port), timeout=0.2).close()
            return True
        except OSError:
            return False

    def stop(self):
        if self.process is not None:
            self.process.terminate()
            self.process.wait()
            self.process = None


@pytest.fixture
def broker(tmp_path):
    if shutil.which('mosquitto') is None:
        pytest.skip('mosquitto not installed')
    broker = Broker(tmp_path)
    yield broker
    broker.stop()


@pytest.fixture
def serve(broker):
    """Run a consumer in a Server thread, and shut it down when the test ends."""
    running = []

    def start(consumer, host='127.0.0.1', **kwargs):
        server = Server(consumer.as_asgi(), host, broker.port, client_id='server', **kwargs)
        thread = threading.Thread(target=lambda: setattr(server, 'exit_code', server.run()), daemon=True)
        thread.start()
        running.append((server, thread))
        return server, thread

    yield start
    for server, thread in running:
        stop(server, thread)


def stop(server, thread):
    if thread.is_alive() and server.loop is not None:
        asyncio.run_coroutine_threadsafe(server.shutdown('test'), server.loop)
    thread.join(10)
    assert not thread.is_alive(), 'server did not shut down'


@pytest.fixture
def client(broker):
    """Factory of started paho clients."""
    clients = []

    def connect(ca_cert=None):
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2) if _PAHO_MQTT_V2 else mqtt.Client()
        if ca_cert:
            c.tls_set(ca_certs=ca_cert)
        c.connect('localhost' if ca_cert else '127.0.0.1', broker.port)
        c.loop_start()
        clients.append(c)
        return c

    yield connect
    for c in clients:
        c.disconnect()
        c.loop_stop()


def make_consumer(topic='a/b', qos=1):
    """Consumer class that records what happens to it."""

    class Recorder(MqttConsumer):
        connects = []
        received = []

        async def connect(self):
            await self.subscribe(topic, qos)
            self.connects.append(time.monotonic())

        async def receive(self, mqtt_message):
            self.received.append(mqtt_message['payload'])

    return Recorder


def publish(client, payload, topic='a/b'):
    client.publish(topic, payload, qos=1).wait_for_publish(5)


def drop_connection(server):
    server.loop.call_soon_threadsafe(lambda: server.client.socket().shutdown(socket.SHUT_RDWR))


# Broker restart

def test_subscriptions_survive_a_broker_restart(broker, serve, client):
    broker.start()
    consumer = make_consumer()
    serve(consumer, connect_max_retries=0)
    assert wait_for(lambda: consumer.connects)

    broker.stop()
    broker.start()

    assert wait_for(lambda: len(consumer.connects) == 2)
    publish(client(), b'after')
    assert wait_for(lambda: consumer.received == [b'after'])


def test_unsubscribe_while_offline_reaches_a_persistent_session():
    server = Server(None, 'localhost', 1883, clean_session=False)
    server.application_data[0] = {'subscriptions': {}, 'receive': asyncio.Queue()}
    sent = []
    server.client.unsubscribe = lambda topic: sent.append(topic) or (mqtt.MQTT_ERR_NO_CONN, None)

    async def subscribe_and_unsubscribe():
        await server.mqtt_subscribe(0, {'mqtt': {'topic': 'a/b', 'qos': 1}})
        await server.mqtt_unsubscribe(0, {'mqtt': {'topic': 'a/b'}})

    asyncio.run(subscribe_and_unsubscribe())
    server._on_connect(server.client, {}, {}, 0)
    assert sent == ['a/b', 'a/b']


def test_event_loop_keeps_running_while_broker_is_down(broker, serve):
    ticks = []

    class Ticker(make_consumer()):
        async def connect(self):
            await super().connect()
            if not ticks:
                ticks.append(time.monotonic())
                self.ticker = asyncio.ensure_future(self.tick())

        async def tick(self):
            while True:
                ticks.append(time.monotonic())
                await asyncio.sleep(0.02)

    broker.start()
    serve(Ticker, connect_max_retries=0)
    assert wait_for(lambda: Ticker.connects)

    broker.stop()
    time.sleep(2.5)  # long enough for the second and third attempts to back off
    broker.start()
    assert wait_for(lambda: len(Ticker.connects) == 2)
    assert max(b - a for a, b in zip(ticks, ticks[1:])) < 0.5


def test_gives_up_after_max_retries(broker, serve):
    consumer = make_consumer()
    _, thread = serve(consumer, connect_max_retries=2)  # broker never started
    thread.join(8)
    assert not thread.is_alive()
    assert consumer.connects == []


def test_retained_messages_are_not_repeated_if_the_session_survives(broker, serve, client):
    broker.start()
    client().publish('a/b', b'retained', qos=1, retain=True).wait_for_publish(5)
    consumer = make_consumer()
    server, _ = serve(consumer, clean_session=False)
    assert wait_for(lambda: consumer.received == [b'retained'])

    time.sleep(1)  # the server waits before reconnecting if the connection was short
    drop_connection(server)
    assert wait_for(lambda: len(consumer.connects) == 2)
    publish(client(), b'after')
    assert wait_for(lambda: b'after' in consumer.received)
    assert consumer.received == [b'retained', b'after']


def test_unconfirmed_subscriptions_are_sent_again_if_the_session_survives():
    server = Server(None, 'localhost', 1883, clean_session=False)
    server.application_data[0] = {'subscriptions': {}, 'receive': asyncio.Queue()}
    sent, mids = [], itertools.count(1)
    server.client.subscribe = lambda topic, qos: sent.append(topic) or (mqtt.MQTT_ERR_SUCCESS, next(mids))

    async def subscribe():
        for topic in ('confirmed', 'unconfirmed'):
            await server.mqtt_subscribe(0, {'mqtt': {'topic': topic, 'qos': 1}})

    asyncio.run(subscribe())
    server._on_subscribe(server.client, {}, 1, [1])
    sent.clear()
    server._on_connect(server.client, {}, {'session present': 1}, 0)
    assert sent == ['unconfirmed']
    sent.clear()
    server._on_connect(server.client, {}, {'session present': 0}, 0)
    assert sent == ['confirmed', 'unconfirmed']


# Refused connection

def test_refused_connection_is_not_reported_as_connected(broker, serve):
    broker.start('allow_anonymous false')
    consumer = make_consumer()
    server, thread = serve(consumer, connect_max_retries=2)
    thread.join(8)
    assert not thread.is_alive(), 'a refused connection must count as a failed attempt'
    assert server.exit_code == 1
    assert consumer.connects == []


def test_cli_exits_with_an_error_when_it_gives_up(broker, tmp_path):
    (tmp_path / 'cli_app.py').write_text('async def application(scope, receive, send):\n    await receive()\n')
    result = subprocess.run([sys.executable, '-c', 'from mqttasgi.cli import main; main()', '-H', '127.0.0.1',
                             '-p', str(broker.port), '-r', '1', 'cli_app:application'],
                            cwd=tmp_path, env={**os.environ, 'PYTHONPATH': os.getcwd()}, capture_output=True, timeout=20)
    assert result.returncode == 1, result.stderr


def test_wrong_application_stops_the_server(broker, serve, caplog):
    class Wrong:
        @staticmethod
        def as_asgi():
            return lambda environ, start_response: []  # WSGI

    broker.start()
    server, thread = serve(Wrong)
    thread.join(5)
    assert not thread.is_alive()
    assert server.exit_code == 1
    assert 'TypeError' in caplog.text


# Publishing

def test_publish_is_sent_before_blocking_work(broker, serve, client):
    class Busy(make_consumer()):
        async def receive(self, mqtt_message):
            await self.publish('status', 'busy', qos=0)
            time.sleep(1.5)

    broker.start()
    arrived = []
    listener = client()
    listener.on_message = lambda c, userdata, message: arrived.append(time.monotonic())
    listener.subscribe('status')
    serve(Busy)
    assert wait_for(lambda: Busy.connects)
    started_at = time.monotonic()
    publish(listener, b'go')
    assert wait_for(lambda: arrived)
    assert arrived[0] - started_at < 1


def test_lost_publishes_are_logged(caplog):
    server = Server(None, 'localhost', 1883)
    server.application_data[0] = {'subscriptions': {}}

    async def send(count, qos):
        for i in range(count):
            await server._application_send(0, {'type': 'mqtt.pub', 'mqtt': {
                'topic': f'qos{qos}', 'payload': 'x', 'qos': qos}})

    asyncio.run(send(3, 0))
    assert 'to qos0 was lost, there is no connection' in caplog.text
    server._on_connect(server.client, {}, {}, 0)
    assert '3 messages were lost before reconnecting' in caplog.text

    server._unwatch_socket()
    asyncio.run(send(65535 + 5, 1))  # paho has 65535 message ids
    assert 'to qos1 was lost, too many messages are waiting' in caplog.text
    assert server._dropped == 5


def test_publish_from_a_thread_loses_nothing(broker, serve, client):
    class Threaded(make_consumer()):
        async def connect(self):
            await super().connect()
            self.thread = threading.Thread(target=self.work)
            self.thread.start()

        def work(self):
            for i in range(1000):
                async_to_sync(self.publish)('out', str(i), 1)

        async def receive(self, mqtt_message):
            await self.publish('echo', mqtt_message['payload'], 1)

        async def disconnect(self):
            self.thread.join()  # blocks the server's loop, the thread must not need it

    broker.start('allow_anonymous true', 'max_queued_messages 0')
    arrived = []
    listener = client()
    listener.on_message = lambda c, userdata, message: arrived.append(int(message.payload))
    listener.subscribe('out', 1)
    serve(Threaded)
    for i in range(1000):
        listener.publish('a/b', 'x', qos=1)
    assert wait_for(lambda: len(arrived) >= 1000)
    assert arrived == list(range(1000))


def test_blocking_on_a_publishing_thread_does_not_deadlock(broker, serve, client):
    class Joining(make_consumer()):
        async def receive(self, mqtt_message):
            thread = threading.Thread(target=lambda: async_to_sync(self.publish)('out', 'x', 1))
            thread.start()
            thread.join(3)
            self.received.append(thread.is_alive())

    broker.start()
    serve(Joining)
    assert wait_for(lambda: Joining.connects)
    publish(client(), b'go')
    assert wait_for(lambda: Joining.received == [False])


# Throughput

def test_burst_is_not_throttled(broker, serve, client):
    broker.start()
    consumer = make_consumer(qos=0)
    serve(consumer)
    assert wait_for(lambda: consumer.connects)

    publisher = client()
    started_at = time.monotonic()
    for i in range(1000):
        publisher.publish('a/b', str(i))
    assert wait_for(lambda: len(consumer.received) == 1000, 15)
    assert time.monotonic() - started_at < 4  # one message per 10ms takes over 10s


def test_slow_consumer_leaves_messages_in_the_broker(broker, serve, client, caplog):
    release = threading.Event()

    class Slow(make_consumer()):
        async def receive(self, mqtt_message):
            while not release.is_set():
                await asyncio.sleep(0.01)
            await super().receive(mqtt_message)

    broker.start()
    server, _ = serve(Slow, max_pending_messages=20)
    assert wait_for(lambda: Slow.connects)
    publisher = client()
    for i in range(500):
        publisher.publish('a/b', str(i), qos=1)
    assert wait_for(lambda: server._reading_paused)
    time.sleep(0.5)
    assert server.application_data[0]['receive'].qsize() == 20
    assert 'reading is paused' in caplog.text

    release.set()
    assert wait_for(lambda: len(Slow.received) == 500)
    assert Slow.received == [str(i).encode() for i in range(500)]


def test_consumer_that_stops_itself_does_not_block_the_others(broker, serve, client):
    class Worker(make_consumer()):
        pass

    class Quitter(make_consumer()):
        async def receive(self, mqtt_message):
            raise StopConsumer

    broker.start()
    server, _ = serve(Quitter, max_pending_messages=5)
    assert wait_for(lambda: Quitter.connects)

    async def add_worker():
        server.application_type = Worker.as_asgi()
        server.create_application(1)
        server.application_data[1]['receive'].put_nowait({'type': 'mqtt.connect', 'mqtt': {}})

    asyncio.run_coroutine_threadsafe(add_worker(), server.loop).result(5)
    assert wait_for(lambda: Worker.connects)
    publisher = client()
    for i in range(50):
        publisher.publish('a/b', str(i), qos=1)
    assert wait_for(lambda: len(Worker.received) == 50)


def test_slow_consumer_does_not_pause_reading_by_default(broker, serve, client, caplog, monkeypatch):
    monkeypatch.setattr('mqttasgi.server._LONG_QUEUE', 100)
    release = threading.Event()

    class Slow(make_consumer()):
        async def receive(self, mqtt_message):
            while not release.is_set():
                await asyncio.sleep(0.01)
            await super().receive(mqtt_message)

    # The broker would drop messages if the server left them there
    broker.start('allow_anonymous true', 'max_queued_messages 100')
    server, _ = serve(Slow)
    assert wait_for(lambda: Slow.connects)
    publisher = client()
    for i in range(1500):
        publisher.publish('a/b', str(i), qos=1)
        if i % 50 == 0:
            time.sleep(0.02)
    assert wait_for(lambda: server.application_data[0]['receive'].qsize() == 1499)
    assert 1 <= caplog.text.count("can't keep up") <= 5
    release.set()
    assert wait_for(lambda: len(Slow.received) == 1500)


@pytest.mark.parametrize('limit, expected', [(None, 0), (-1, 0), (0, 0), (5, 5)])
def test_pending_limit(limit, expected):
    assert Server(None, 'localhost', 1883, max_pending_messages=limit).max_pending_messages == expected


@pytest.mark.parametrize('fails_in', ['connect', 'receive'])
def test_crashing_consumer_does_not_block_the_others(broker, serve, client, fails_in):
    class Healthy(make_consumer('good')):
        pass

    class Broken(make_consumer('bad')):
        async def connect(self):
            await super().connect()
            if fails_in == 'connect':
                raise ValueError('boom')

        async def receive(self, mqtt_message):
            raise ValueError('boom')

    broker.start('allow_anonymous true', 'max_queued_messages 0')
    server, _ = serve(Healthy, max_pending_messages=20)
    assert wait_for(lambda: Healthy.connects)

    async def add_worker():
        server.application_type = Broken.as_asgi()
        server.create_application(1)
        server.application_data[1]['receive'].put_nowait({'type': 'mqtt.connect', 'mqtt': {}})

    asyncio.run_coroutine_threadsafe(add_worker(), server.loop).result(5)
    assert wait_for(lambda: Broken.connects)
    publisher = client()
    for i in range(200):
        publisher.publish('bad', 'x', qos=1)
    for i in range(20):
        publisher.publish('good', str(i), qos=1)
    assert wait_for(lambda: len(Healthy.received) == 20)


def test_reconnects_while_reading_is_paused(broker, serve, client, caplog):
    release = threading.Event()

    class Slow(make_consumer()):
        async def receive(self, mqtt_message):
            while not release.is_set():
                await asyncio.sleep(0.01)
            await super().receive(mqtt_message)

    broker.start()
    server, _ = serve(Slow, max_pending_messages=5, clean_session=False)
    assert wait_for(lambda: Slow.connects)
    publisher = client()
    for i in range(50):
        publisher.publish('a/b', str(i), qos=1)
    assert wait_for(lambda: server._reading_paused)
    time.sleep(1)
    drop_connection(server)
    # The lost connection is noticed when something is sent
    asyncio.run_coroutine_threadsafe(server._application_send(
        0, {'type': 'mqtt.pub', 'mqtt': {'topic': 'x', 'payload': 'x', 'qos': 1}}), server.loop)
    reconnected = wait_for(lambda: 'Reconnected after' in caplog.text)
    release.set()
    assert reconnected
    assert wait_for(lambda: {str(i).encode() for i in range(50)} <= set(Slow.received))


# Shared subscriptions

@pytest.mark.parametrize('subscription, expected', [
    ('a/b', 'a/b'),
    ('$share/group/a/+', 'a/+'),
    ('$share/group//a', '/a'),
    ('$share/group', '$share/group'),
    ('$SYS/#', '$SYS/#'),
])
def test_topic_filter(subscription, expected):
    assert _topic_filter(subscription) == expected


def test_shared_subscription_reaches_the_consumer(broker, serve, client):
    broker.start()
    consumer = make_consumer('$share/group/a/+')
    server, _ = serve(consumer)
    assert wait_for(lambda: consumer.connects)
    publish(client(), b'shared')
    assert wait_for(lambda: consumer.received == [b'shared'])
    assert server.topic_queues == {}


def test_shared_and_plain_subscriptions_to_the_same_filter_coexist():
    server = Server(None, 'localhost', 1883)
    for app_id in (0, 1):
        server.application_data[app_id] = {'subscriptions': {}, 'receive': asyncio.Queue()}
    plain, shared = {'mqtt': {'topic': 'a/b', 'qos': 1}}, {'mqtt': {'topic': '$share/g/a/b', 'qos': 1}}

    def received(app_id):
        return server.application_data[app_id]['receive'].qsize()

    async def scenario():
        await server.mqtt_subscribe(0, plain)
        await server.mqtt_subscribe(1, shared)
        server._mqtt_receive('a/b', 'a/b', b'x', 1)
        assert (received(0), received(1)) == (1, 1)
        await server.mqtt_unsubscribe(1, shared)
        server._mqtt_receive('a/b', 'a/b', b'x', 1)
        assert (received(0), received(1)) == (2, 1)

    asyncio.run(scenario())


@pytest.mark.parametrize('a, b, expected', [
    ('a/b', 'a/b', True),
    ('a/b', 'a/c', False),
    ('a/b', 'a', False),
    ('a/+', '+/b', True),
    ('a/+', 'a', False),
    ('a/#', 'a', True),
    ('a/#', 'a/b/c', True),
    ('a/#', 'b/#', False),
    ('#', 'a/b', True),
])
def test_filters_overlap(a, b, expected):
    assert _filters_overlap(a, b) is expected
    assert _filters_overlap(b, a) is expected


@pytest.mark.parametrize('topics, warns', [
    (['jobs/#', '$share/g/jobs/x'], True),
    (['$share/g/jobs/x', 'jobs/#'], True),
    (['$share/g/jobs/x', '$share/h/jobs/x'], True),
    (['$share/g/jobs/x', 'other/#'], False),
    (['jobs/#', 'jobs/x'], False),
])
def test_overlapping_shared_subscription_warns(topics, warns, caplog):
    server = Server(None, 'localhost', 1883)
    server.application_data[0] = {'subscriptions': {}, 'receive': asyncio.Queue()}

    async def subscribe():
        for topic in topics:
            await server.mqtt_subscribe(0, {'mqtt': {'topic': topic, 'qos': 1}})

    asyncio.run(subscribe())
    assert ('not balanced' in caplog.text) is warns


# Consumer crashes

def test_consumer_is_restarted_after_a_crash(broker, serve, client, caplog):
    class Fragile(make_consumer()):
        async def receive(self, mqtt_message):
            if mqtt_message['payload'] == b'bad':
                raise ValueError('boom')
            await super().receive(mqtt_message)

    broker.start()
    serve(Fragile)
    assert wait_for(lambda: Fragile.connects)
    publisher = client()
    for payload in (b'1', b'bad', b'2', b'bad', b'3'):
        publish(publisher, payload)

    assert wait_for(lambda: Fragile.received == [b'1', b'2', b'3'])
    assert len(Fragile.connects) == 3
    assert 'ValueError: boom' in caplog.text


def test_crash_in_connect_is_retried_with_a_delay(broker, serve, client):
    attempts = []

    class Failing(make_consumer()):
        async def connect(self):
            attempts.append(time.monotonic())
            if len(attempts) < 3:
                raise ValueError('not yet')
            await super().connect()

    broker.start()
    serve(Failing)
    assert wait_for(lambda: Failing.connects)
    assert attempts[1] - attempts[0] >= 0.9
    assert attempts[2] - attempts[1] >= 1.9
    publish(client(), b'ok')
    assert wait_for(lambda: Failing.received == [b'ok'])


def test_repeated_crashes_are_slowed_down(broker, serve):
    class Loop(make_consumer('dev/#')):
        async def connect(self):
            await super().connect()
            await self.publish('dev/status', 'online')

        async def receive(self, mqtt_message):
            raise ValueError('not json')

    broker.start()
    serve(Loop)
    assert wait_for(lambda: len(Loop.connects) >= 10)
    time.sleep(1.5)
    assert len(Loop.connects) <= 13


def test_crash_cleans_up_the_old_instance(broker, serve, client):
    beats, disconnects = [], []

    class Heartbeat(make_consumer()):
        async def connect(self):
            await super().connect()
            self.leaked = asyncio.ensure_future(self.beat('leaked'))
            self.cancelled = asyncio.ensure_future(self.beat('cancelled'))

        async def beat(self, kind):
            while True:
                await self.publish('beat', f'{id(self)} {kind}', qos=0)
                await asyncio.sleep(0.05)

        async def receive(self, mqtt_message):
            raise ValueError('boom')

        async def disconnect(self):
            disconnects.append(self)
            self.cancelled.cancel()
            await self.unsubscribe('a/b')  # must not affect the next instance

    broker.start()
    listener = client()
    listener.on_message = lambda c, userdata, message: beats.append(message.payload)
    listener.subscribe('beat')
    serve(Heartbeat)
    for crash in range(1, 4):
        assert wait_for(lambda: len(Heartbeat.connects) == crash)
        publish(listener, b'x')
    assert wait_for(lambda: len(Heartbeat.connects) == 4)
    assert len(disconnects) == 3 and all(d.cancelled.cancelled() for d in disconnects)
    time.sleep(0.2)
    beats.clear()
    assert wait_for(lambda: len(beats) >= 10)
    assert len(set(beats)) == 2  # only the two tasks of the running instance


def test_cancelled_error_is_a_crash(broker, serve, client):
    class Cancelled(make_consumer()):
        async def receive(self, mqtt_message):
            if mqtt_message['payload'] == b'bad':
                task = asyncio.ensure_future(asyncio.sleep(5))
                task.cancel()
                await task
            await super().receive(mqtt_message)

    broker.start()
    serve(Cancelled)
    assert wait_for(lambda: Cancelled.connects)
    publisher = client()
    for payload in (b'1', b'bad', b'2'):
        publish(publisher, payload)
    assert wait_for(lambda: Cancelled.received == [b'1', b'2'])


def test_crash_in_a_channel_layer_handler_loses_no_message(broker, serve, client):
    names = []

    class Layered(make_consumer()):
        async def connect(self):
            names.append(self.channel_name)
            await super().connect()

        async def custom_event(self, event):
            await asyncio.sleep(0.3)
            raise ValueError('boom')

    broker.start()
    server, _ = serve(Layered)
    assert wait_for(lambda: Layered.connects)
    asyncio.run_coroutine_threadsafe(
        get_channel_layer().send(names[0], {'type': 'custom.event'}), server.loop).result(5)
    publisher = client()
    for i in range(5):
        publish(publisher, str(i))
    assert wait_for(lambda: len(Layered.received) == 5)
    assert Layered.received == [b'0', b'1', b'2', b'3', b'4']
    assert len(names) == 2


def test_restarted_consumer_gets_retained_messages_again(broker, serve, client):
    class Configured(MqttConsumer):
        received = []

        async def connect(self):
            await self.subscribe('config', 1)
            await self.subscribe('data', 1)

        async def receive(self, mqtt_message):
            assert 'retained' not in mqtt_message
            if mqtt_message['topic'] == 'config':
                self.config = mqtt_message['payload']
            elif mqtt_message['payload'] == b'bad':
                raise ValueError('boom')
            else:
                self.received.append((self.config, mqtt_message['payload']))

    broker.start()
    publisher = client()
    publisher.publish('config', b'v1', qos=1, retain=True).wait_for_publish(5)
    serve(Configured)
    time.sleep(1)
    for payload in (b'1', b'bad', b'2', b'3'):
        publish(publisher, payload, 'data')
        time.sleep(0.2)
    assert wait_for(lambda: len(Configured.received) == 3)
    assert Configured.received == [(b'v1', b'1'), (b'v1', b'2'), (b'v1', b'3')]


@pytest.mark.parametrize('max_pending', [0, 5])
def test_restarted_consumer_gets_retained_messages_before_the_waiting_ones(broker, serve, client, max_pending):
    release = threading.Event()

    class Configured(MqttConsumer):
        connects, received, missing = [], [], []

        async def connect(self):
            self.config = {}
            await self.subscribe('config/#', 1)
            await self.subscribe('data', 1)
            self.connects.append(1)

        async def receive(self, mqtt_message):
            if mqtt_message['topic'].startswith('config/'):
                self.config[mqtt_message['topic']] = mqtt_message['payload']
                return
            while not release.is_set():
                await asyncio.sleep(0.01)
            if len(self.config) != 100:
                self.missing.append(len(self.config))
            if mqtt_message['payload'] == b'bad':
                raise ValueError('boom')
            self.received.append(mqtt_message['payload'])

    broker.start()
    publisher = client()
    for i in range(100):
        publisher.publish(f'config/{i}', b'v', qos=1, retain=True)
    publish(publisher, b'', 'done')
    server, _ = serve(Configured, max_pending_messages=max_pending)
    time.sleep(1)
    for payload in (b'bad', *(str(i).encode() for i in range(30))):
        publisher.publish('data', payload, qos=1)
    time.sleep(0.5)
    release.set()
    assert wait_for(lambda: len(Configured.received) == 30)
    assert Configured.missing == []
    assert len(Configured.connects) == 2


def test_bad_retained_message_does_not_crash_a_consumer_forever(broker, serve, client, caplog):
    class Picky(make_consumer('dev/#')):
        async def receive(self, mqtt_message):
            await super().receive(mqtt_message)
            if mqtt_message['payload'] == b'bad':
                raise ValueError('boom')

    broker.start()
    publisher = client()
    publisher.publish('dev/bad', b'bad', qos=1, retain=True).wait_for_publish(5)
    serve(Picky)
    assert wait_for(lambda: 'skipping it' in caplog.text)
    publish(publisher, b'ok', 'dev/ok')
    assert wait_for(lambda: b'ok' in Picky.received)
    assert Picky.received == [b'bad'] * 3 + [b'ok']


def test_renewing_a_subscription_does_not_pile_up_retained_messages():
    server = Server(None, 'localhost', 1883)
    queue = asyncio.Queue()
    server.application_data[0] = {'subscriptions': {}, 'receive': queue, 'renew': set(),
                                  'renewing': set(), 'retained': deque()}

    async def scenario():
        await server.mqtt_subscribe(0, {'mqtt': {'topic': 'a/+', 'qos': 1}})
        for payload, retain in ((b'1', True), (b'2', False), (b'3', True), (b'4', False)):
            server._mqtt_receive('a/+', 'a/b', payload, 1, retain)
        server.application_data[0]['renew'] = {'a/+'}
        await server.mqtt_subscribe(0, {'mqtt': {'topic': 'a/+', 'qos': 1}})
        return [queue.get_nowait()['mqtt']['payload'] for _ in range(queue.qsize())]

    assert asyncio.run(scenario()) == [b'2', b'4']


def test_stuck_cleanup_does_not_hide_the_crash(broker, serve, client, caplog, monkeypatch):
    monkeypatch.setattr('mqttasgi.consumers._CLEANUP_TIMEOUT', 1)

    class Stuck(make_consumer()):
        async def receive(self, mqtt_message):
            if mqtt_message['payload'] == b'bad':
                raise ValueError('the real error')
            await super().receive(mqtt_message)

        async def disconnect(self):
            if len(self.connects) == 1:
                await asyncio.Event().wait()

    broker.start()
    serve(Stuck)
    assert wait_for(lambda: Stuck.connects)
    publisher = client()
    publish(publisher, b'bad')
    assert wait_for(lambda: 'the real error' in caplog.text, 0.7), 'logged before cleaning up'
    publish(publisher, b'ok')
    assert wait_for(lambda: Stuck.received == [b'ok'])
    assert 'giving up on it' in caplog.text
    assert caplog.text.count('Application 0 crashed') == 1


# Killed workers

def test_messages_of_a_killed_worker_are_limited(caplog, monkeypatch):
    monkeypatch.setattr('mqttasgi.server._MAX_UNCLAIMED', 10)
    server = Server(None, 'localhost', 1883)
    queue = asyncio.Queue()
    server.application_data[0] = {'subscriptions': {}, 'receive': queue}
    subscription = {'mqtt': {'topic': 'data/+', 'qos': 1}}

    async def scenario():
        await server.mqtt_subscribe(0, subscription)
        await server.mqtt_unsubscribe(0, subscription, soft=True)
        for i in range(25):
            server._mqtt_receive(-1, 'data/x', str(i), 1)
        assert len(server.topic_queues['data/x']) == 10
        assert 'of a killed worker was lost' in caplog.text
        server._mqtt_receive(-1, 'other', 'x', 1)  # for a consumer that hasn't subscribed yet
        assert len(server.topic_queues['other']) == 1

        await server.mqtt_subscribe(0, subscription)
        assert [queue.get_nowait()['mqtt']['payload'] for _ in range(10)] == [str(i) for i in range(10)]
        await server.mqtt_unsubscribe(0, subscription, soft=True)
        server._mqtt_receive(-1, 'data/x', 'new', 1)
        assert len(server.topic_queues['data/x']) == 1

    asyncio.run(scenario())


# Shutdown

def test_messages_arriving_during_shutdown_stay_in_the_broker(broker, serve, client):
    closing = threading.Event()

    class SlowGoodbye(make_consumer()):
        async def disconnect(self):
            closing.set()
            await asyncio.sleep(0.5)

    broker.start()
    server, thread = serve(SlowGoodbye, clean_session=False)
    assert wait_for(lambda: SlowGoodbye.connects)
    publisher = client()
    asyncio.run_coroutine_threadsafe(server.shutdown('test'), server.loop)
    assert closing.wait(5)
    for i in range(5):
        publish(publisher, str(i))
    thread.join(8)
    assert server.exit_code == 0

    serve(SlowGoodbye, clean_session=False)
    assert wait_for(lambda: len(SlowGoodbye.received) == 5)


@pytest.mark.parametrize('bad', [{3}, set(range(10)), {9}])
def test_crash_during_shutdown_does_not_lose_the_other_messages(broker, serve, client, bad):
    release = threading.Event()

    class Fragile(make_consumer()):
        async def receive(self, mqtt_message):
            while not release.is_set():
                await asyncio.sleep(0.01)
            if int(mqtt_message['payload']) in bad:
                raise ValueError('boom')
            self.received.append(int(mqtt_message['payload']))

    broker.start()
    server, thread = serve(Fragile)
    assert wait_for(lambda: Fragile.connects)
    publisher = client()
    for i in range(10):
        publish(publisher, str(i))
    assert wait_for(lambda: server.application_data[0]['receive'].qsize() == 9)
    asyncio.run_coroutine_threadsafe(server.shutdown('test'), server.loop)
    assert wait_for(lambda: server.stop)
    release.set()
    thread.join(5)
    assert not thread.is_alive()
    assert Fragile.received == [i for i in range(10) if i not in bad]


def test_shutdown_gives_up_on_a_consumer_that_cannot_connect(broker, serve, client, caplog):
    class Broken(make_consumer()):
        async def connect(self):
            await super().connect()
            raise ValueError('boom')

    broker.start()
    server, thread = serve(Broken)
    assert wait_for(lambda: Broken.connects)
    publisher = client()
    for i in range(5):
        publish(publisher, str(i))
    stop(server, thread)
    assert '5 messages were lost' in caplog.text


def test_shutdown_completes_when_disconnect_crashes(broker, serve):
    class Failing(make_consumer()):
        async def disconnect(self):
            raise ValueError('boom')

    broker.start()
    server, thread = serve(Failing)
    assert wait_for(lambda: Failing.connects)
    stop(server, thread)


def test_messages_published_on_disconnect_are_sent(broker, serve, client):
    class Goodbye(make_consumer()):
        async def disconnect(self):
            for i in range(10):
                await self.publish('bye', str(i), qos=0)

    broker.start()
    received = []
    listener = client()
    listener.on_message = lambda c, userdata, message: received.append(message.payload)
    listener.subscribe('bye')
    server, thread = serve(Goodbye)
    assert wait_for(lambda: Goodbye.connects)
    stop(server, thread)
    assert wait_for(lambda: received == [str(i).encode() for i in range(10)])


# TLS

@pytest.fixture
def certificate(tmp_path):
    if shutil.which('openssl') is None:
        pytest.skip('openssl not installed')
    cert, key = str(tmp_path / 'cert.pem'), str(tmp_path / 'key.pem')
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                    '-subj', '/CN=localhost', '-addext', 'subjectAltName=DNS:localhost',
                    '-keyout', key, '-out', cert], check=True, capture_output=True)
    return cert, key


def tls_arguments(**kwargs):
    """Arguments the server passes to tls_set, None if it leaves TLS off."""
    server = Server(None, 'localhost', 8883, **kwargs)
    calls = []
    server.client.tls_set = lambda **tls: calls.append(tls)
    server._configure_client()
    return calls[0] if calls else None


def test_any_tls_option_enables_tls():
    assert tls_arguments() is None
    assert tls_arguments(ca_cert='', cert='', key='') is None
    assert tls_arguments(use_ssl=True) == {'ca_certs': None, 'certfile': None, 'keyfile': None}
    assert tls_arguments(ca_cert='ca') == {'ca_certs': 'ca', 'certfile': None, 'keyfile': None}
    assert tls_arguments(use_ssl=True, ca_cert='ca')['ca_certs'] == 'ca'
    assert tls_arguments(cert='c', key='k') == {'ca_certs': None, 'certfile': 'c', 'keyfile': 'k'}
    with pytest.raises(ValueError):
        tls_arguments(key='k')


def test_ca_cert_alone_connects_over_tls(broker, serve, client, certificate):
    cert, key = certificate
    broker.start('allow_anonymous true', f'certfile {cert}', f'keyfile {key}')
    consumer = make_consumer()
    serve(consumer, host='localhost', ca_cert=cert)
    assert wait_for(lambda: consumer.connects)
    # Enough to leave decrypted messages buffered in the TLS layer
    publisher = client(ca_cert=cert)
    for i in range(300):
        publisher.publish('a/b', str(i), qos=1)
    assert wait_for(lambda: len(consumer.received) == 300)


def test_invalid_tls_files_stop_the_server(broker, serve):
    _, thread = serve(make_consumer(), ca_cert='/does/not/exist.pem', connect_max_retries=0)
    thread.join(5)
    assert not thread.is_alive()

"""
Regression tests for connection handling, delivery and consumer crashes.

Most of them run the Server against a private mosquitto broker that the test can
stop, restart and reconfigure. They are skipped when mosquitto is not installed.
"""

import asyncio
import shutil
import socket
import subprocess
import threading
import time

import paho.mqtt.client as mqtt
import pytest

from mqttasgi.consumers import MqttConsumer
from mqttasgi.server import Server, _PAHO_MQTT_V2, _topic_filter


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
        thread = threading.Thread(target=server.run, daemon=True)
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


# Refused connection

def test_refused_connection_is_not_reported_as_connected(broker, serve):
    broker.start('allow_anonymous false')
    consumer = make_consumer()
    _, thread = serve(consumer, connect_max_retries=2)
    thread.join(8)
    assert not thread.is_alive(), 'a refused connection must count as a failed attempt'
    assert consumer.connects == []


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

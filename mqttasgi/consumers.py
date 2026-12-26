from channels.consumer import AsyncConsumer, SyncConsumer
from asgiref.sync import async_to_sync
from urllib.parse import parse_qs
import zlib
import json
from channels.exceptions import StopConsumer
from channels.db import database_sync_to_async
import asyncio
import logging
import signal

logger = logging.getLogger(__name__)

# Seconds that disconnect() may take to clean up after a crash
_CLEANUP_TIMEOUT = 5


class MqttConsumer(AsyncConsumer):

    _taken = None  # event received but not dispatched yet
    _disconnecting = False

    def __init__(self):
        self.subscribed_topics = set()

    async def __call__(self, scope, receive, send):
        async def tracked_receive():
            self._taken = await receive()
            return self._taken

        try:
            return await super().__call__(scope, tracked_receive, send)
        except (Exception, asyncio.CancelledError):
            crashed = getattr(receive, 'crashed', None)
            if crashed is not None:
                crashed()
            await self._clean_up_crash(getattr(receive, 'unread', None))
            raise

    async def dispatch(self, message):
        if message is self._taken:
            self._taken = None
        await super().dispatch(message)

    async def _clean_up_crash(self, unread):
        # Channels waits for the next event while it handles another one, so there may be one
        # that nobody handled. The server gives it to the instance that replaces this one.
        if self._taken is not None and unread is not None:
            unread(self._taken)
            self._taken = None
        if self._disconnecting:
            return
        # Let the consumer release what it created in connect(). Its replacement keeps the
        # subscriptions, so whatever it sends from now on is ignored.
        self.base_send = self._ignore_send
        cleanup = asyncio.ensure_future(self.disconnect())
        try:
            await asyncio.wait([cleanup], timeout=_CLEANUP_TIMEOUT)
        finally:
            if not cleanup.done():
                cleanup.cancel()
        if not cleanup.done():
            logger.error('[mqttasgi][consumer][crash] - disconnect() took over %ss after a crash, giving up on it',
                         _CLEANUP_TIMEOUT)
        elif not cleanup.cancelled() and cleanup.exception() is not None:
            logger.error('[mqttasgi][consumer][crash] - disconnect() failed after a crash',
                         exc_info=cleanup.exception())

    async def _ignore_send(self, message):
        pass

    async def connect(self):
        pass

    async def receive(self, mqtt_message):
        pass

    async def disconnect(self):
        pass

    async def publish(self, topic, payload, qos=1, retain=False):
        await self.send({
            'type': 'mqtt.pub',
            'mqtt': {
                'topic': topic,
                'payload': payload,
                'qos': qos,
                'retain': retain,
            }
        })

    async def subscribe(self, topic, qos):
        if topic not in self.subscribed_topics:
            self.subscribed_topics.add(topic)

        await self.send({
            'type': 'mqtt.sub',
            'mqtt': {
                'topic': topic,
                'qos': qos
            }
        })

    async def unsubscribe(self, topic):
        if topic in self.subscribed_topics:
            self.subscribed_topics.remove(topic)
        await self.send({
            'type': 'mqtt.usub',
            'mqtt': {
                'topic': topic
            }
        })


    async def mqtt_connect(self, event):
        await self.connect()

    async def mqtt_disconnect(self, event):
        self._disconnecting = True
        await self.disconnect()
        raise StopConsumer

    async def mqtt_msg(self, event):
        mqtt_message = event['mqtt']
        await self.receive(mqtt_message)

    async def spawn_worker(self, app_id, consumer_path, consumer_params):
        mqttasgi_command = {
            'type': 'mqttasgi.worker.spawn',
            'command': {
                'app_id': app_id,
                'consumer_path': consumer_path,
                'consumer_params': consumer_params
            }
        }
        await self.send(mqttasgi_command)

    async def kill_worker(self, app_id):
        mqttasgi_command = {
            'type': 'mqttasgi.worker.kill',
            'command': {
                'app_id': app_id
            }
        }
        await self.send(mqttasgi_command)


class TestMqttConsumer(MqttConsumer):
    async def connect(self):
        logger.debug('[mqttasgi][consumer][connect] - Connected!')
        if self.scope['instance_type'] == 'master':
            await self.subscribe('spawn', 2)
            await self.subscribe('kill', 2)
        else:
            await self.subscribe(f'{self.scope["app_id"]}', 2)
            await self.subscribe('workers', 2)
            print(self.scope)
        self.count = 0
        pass

    async def receive(self, mqtt_message):
        if self.scope['instance_type'] == 'master':
            logger.debug(f'[mqttasgi][consumer][receive] - Received {mqtt_message["topic"]}:{mqtt_message["payload"]}')
            if mqtt_message['topic'] == 'spawn':
                await self.spawn_worker(mqtt_message['payload'].decode('utf-8'), 'mqttasgi.consumers:TestMqttConsumer', {'test': 'test'})
            elif mqtt_message['topic'] == 'kill':
                await self.kill_worker(mqtt_message['payload'].decode('utf-8'))
        else:
            logger.debug(f'[mqttasgi][consumer][receive] - Received {mqtt_message["topic"]}:{mqtt_message["payload"]}')
        pass

    async def disconnect(self):
        logger.debug('[mqttasgi][consumer][disconnect] - Disconnected!')
        pass

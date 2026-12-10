# Copyright 2016-2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import asyncio
import json
import logging
from collections import defaultdict
from collections.abc import Callable, Iterable
from functools import lru_cache
from itertools import chain, cycle, repeat
from multiprocessing import Value
from secrets import token_hex
from typing import Any, NamedTuple

import aioamqp
from aioamqp import AmqpProtocol
from aioamqp.channel import Channel
from aioamqp.envelope import Envelope
from aioamqp.exceptions import AmqpClosedConnection, ChannelClosed
from aioamqp.properties import Properties
from wazo_auth_client.types import TokenDict
from websockets.legacy.protocol import broadcast
from xivo.auth_verifier import AccessCheck

from .auth import MasterTenantProxy
from .exception import (
    AuthenticationError,
    BusConnectionError,
    BusConnectionLostError,
    EventPermissionError,
    InvalidEvent,
    InvalidTokenError,
)

logger = logging.getLogger(__name__)

Encoder = Callable[['BusMessage'], str]
Broadcast = Callable[[Iterable[Any], str], None]


def _user_header(user_uuid: str) -> str:
    return f'user_uuid:{user_uuid}'


_TENANT_BROADCAST = {_user_header('*'): True}
_TENANT_BIND_ATTEMPTS = 3


def _tenant_exchange_name(tenant_uuid: str) -> str:
    return BusConsumer._generate_name(f'tenant-{tenant_uuid}')


async def _declare_tenant_exchange(
    channel: Channel, upstream: str, tenant_uuid: str, origin_uuid: str
) -> str:
    exchange = _tenant_exchange_name(tenant_uuid)
    await channel.exchange(exchange, 'headers', durable=False, auto_delete=True)
    await channel.exchange_bind(
        exchange,
        upstream,
        '',
        arguments={'origin_uuid': origin_uuid, 'tenant_uuid': tenant_uuid},
    )
    return exchange


def _user_binding(user_uuid: str) -> dict[str, bool]:
    # users don't need origin_uuid because the tenant exchange takes care of it,
    # and tenant-wide events reach them through the connection's tenant events
    return {_user_header(user_uuid): True}


async def _declare_exclusive_queue(channel: Channel, name: str, prefetch: int) -> str:
    await channel.basic_qos(prefetch_count=prefetch, connection_global=False)
    response = await channel.queue(
        name, durable=False, auto_delete=True, exclusive=True
    )
    queue: str | None = response['queue']
    if queue is None:
        raise BusConnectionError
    return queue


async def _consume(channel: Channel, callback: Callable[..., Any], queue: str) -> str:
    response = await channel.basic_consume(callback, queue, exclusive=True)
    consumer_tag: str | None = response['consumer_tag']
    if consumer_tag is None:
        raise BusConnectionError
    return consumer_tag


async def _close_quietly(channel: Channel) -> None:
    if not channel.is_open:
        return
    try:
        await channel.close()
    except (AmqpClosedConnection, ChannelClosed) as exc:
        logger.debug('error while closing channel: %s', exc)


class _UserHelper:
    def __init__(self, token: TokenDict):
        self._token = token

    @property
    def acl(self) -> list[str]:
        return self._token['acl']

    def is_admin(self) -> bool:
        purpose = self._token['metadata'].get('purpose', None)
        is_tenant_admin = bool(self._token['metadata'].get('admin', False))
        return (
            self.is_master_tenant()
            or is_tenant_admin
            or purpose in ('external_api', 'internal')
        )

    def is_master_tenant(self) -> bool:
        return self.tenant_uuid == MasterTenantProxy.get_master_tenant()

    @classmethod
    def from_token(cls, token: TokenDict) -> _UserHelper:
        if 'metadata' not in token:
            raise InvalidTokenError('Malformed token received, missing token details')
        return cls(token)

    @property
    def session_uuid(self) -> str:
        return self._token['session_uuid']

    @property
    def tenant_uuid(self) -> str:
        return self._token['metadata']['tenant_uuid']

    @property
    def token_id(self) -> str:
        return self._token['token']

    @property
    def token_utc_expires_at(self) -> str:
        return self._token['utc_expires_at']

    @property
    def uuid(self) -> str:
        return self._token['metadata']['uuid']


class _TenantEvents:
    def __init__(
        self, connection: _BusConnection, config: dict[str, Any], broadcast: Broadcast
    ):
        self._connection = connection
        self._broadcast = broadcast
        self._exchange_name: str = config['bus']['exchange_name']
        self._origin_uuid: str = config['uuid']
        self._prefetch: int = config['bus']['consumer_prefetch']
        self._subscribers: dict[str, set[BusConsumer]] = {}
        self._lock = asyncio.Lock()
        self._channel: Channel | None = None
        self._queue: str = ''
        self._watcher: asyncio.Task[None] | None = None
        self._closer: asyncio.Task[None] | None = None

    async def subscribe(self, tenant_uuid: str, consumer: BusConsumer) -> str:
        # a bound tenant needs no round trip: don't queue behind another tenant's bind
        subscribers = self._subscribers.get(tenant_uuid)
        if subscribers and self._channel is not None and self._channel.is_open:
            subscribers.add(consumer)
            return _tenant_exchange_name(tenant_uuid)

        async with self._lock:
            if self._channel is not None and not self._channel.is_open:
                await self._lose(self._channel)
            if self._channel is None:
                await self._open()
            if tenant_uuid not in self._subscribers:
                await self._bind(tenant_uuid)
                self._subscribers[tenant_uuid] = set()
            self._subscribers[tenant_uuid].add(consumer)
        return _tenant_exchange_name(tenant_uuid)

    async def unsubscribe(self, tenant_uuid: str, consumer: BusConsumer) -> None:
        subscribers = self._subscribers.get(tenant_uuid)
        if not subscribers or consumer not in subscribers:
            return
        # the tenant stays bound for the others: no round trip, no lock
        if len(subscribers) > 1:
            subscribers.remove(consumer)
            return

        async with self._lock:
            subscribers = self._subscribers.get(tenant_uuid)
            if not subscribers or consumer not in subscribers:
                return
            subscribers.remove(consumer)
            if subscribers:
                return
            del self._subscribers[tenant_uuid]
            await self._unbind(tenant_uuid)

    async def _open(self) -> None:
        channel = await self._connection.get_channel(wait=False)
        queue = BusConsumer._generate_name('tenants', token_hex(3))
        try:
            await _declare_exclusive_queue(channel, queue, self._prefetch)
            await _consume(channel, self._on_message, queue)
        except (AmqpClosedConnection, ChannelClosed) as exc:
            await _close_quietly(channel)
            raise BusConnectionError(f'unable to open the tenant events queue: {exc}')
        channel.add_cancellation_callback(self._on_cancelled)
        self._channel, self._queue = channel, queue
        # asyncio only keeps weak references to tasks
        self._watcher = asyncio.create_task(self._watch(channel))

    async def _on_cancelled(self, channel: Channel, consumer_tag: str) -> None:
        logger.info('tenant events consumer `%s` cancelled by the bus', consumer_tag)
        # the reader runs this callback: awaiting the close here would never end
        self._closer = asyncio.create_task(_close_quietly(channel))

    async def _watch(self, channel: Channel) -> None:
        await channel.close_event.wait()
        async with self._lock:
            await self._lose(channel)

    async def _lose(self, channel: Channel) -> None:
        if self._channel is not channel:
            return
        self._channel = None
        orphans = [c for subscribers in self._subscribers.values() for c in subscribers]
        self._subscribers.clear()
        logger.info('tenant events channel closed, ending %d sessions', len(orphans))
        await asyncio.gather(*(consumer.connection_lost() for consumer in orphans))

    async def _bind(self, tenant_uuid: str) -> None:
        for _ in range(_TENANT_BIND_ATTEMPTS):
            # a failed operation closes its channel, which must not be the shared one
            channel = await self._connection.get_channel(wait=False)
            try:
                exchange = await _declare_tenant_exchange(
                    channel, self._exchange_name, tenant_uuid, self._origin_uuid
                )
                await channel.queue_bind(
                    self._queue, exchange, '', arguments=_TENANT_BROADCAST
                )
            except ChannelClosed as exc:
                # the auto-deleted tenant exchange can vanish before it is bound
                logger.info('binding tenant `%s` failed: %s', tenant_uuid, exc)
            else:
                return
            finally:
                await _close_quietly(channel)
        raise BusConnectionError(f'unable to bind tenant `{tenant_uuid}`')

    async def _unbind(self, tenant_uuid: str) -> None:
        try:
            channel = await self._connection.get_channel(wait=False)
        except BusConnectionError:
            return
        try:
            await channel.queue_unbind(
                self._queue,
                _tenant_exchange_name(tenant_uuid),
                '',
                arguments=_TENANT_BROADCAST,
            )
        except (AmqpClosedConnection, ChannelClosed) as exc:
            logger.info('unbinding tenant `%s` failed: %s', tenant_uuid, exc)
        finally:
            await _close_quietly(channel)

    async def _on_message(
        self,
        channel: Channel,
        content: bytes,
        envelope: Envelope,
        properties: Properties,
    ) -> None:
        try:
            self._dispatch(content, properties)
        finally:
            await channel.basic_client_ack(envelope.delivery_tag, multiple=True)

    def _dispatch(self, content: bytes, properties: Properties) -> None:
        tenant_uuid = (properties.headers or {}).get('tenant_uuid')
        if not isinstance(tenant_uuid, str) or tenant_uuid not in self._subscribers:
            return
        try:
            event = _parse_event(content, properties)
        except InvalidEvent as exc:
            logger.error('error during message decoding (reason: %s)', exc)
            return
        except EventPermissionError as exc:
            logger.debug('discarding event (reason: %s)', exc)
            return
        websockets: defaultdict[Encoder, list[Any]] = defaultdict(list)
        for consumer in self._subscribers[tenant_uuid]:
            # an event addressed to the user also reached its own queue
            if consumer.is_addressed(event) or not consumer.accepts(event):
                continue
            target = consumer.broadcast_target()
            if target is None:
                consumer.deliver(event)
                continue
            websocket, encode = target
            websockets[encode].append(websocket)
        for encode, group in websockets.items():
            self._broadcast(group, encode(event))


class _BusConnection:
    _id_counter = Value('i', 1)

    def __init__(
        self, url: str, config: dict[str, Any], broadcast: Broadcast = broadcast
    ):
        self._id: int = self._get_unique_id()
        self._url: str = url
        self._closing = asyncio.Event()
        self._connected = asyncio.Event()
        self._consumers: list[BusConsumer] = []
        self._protocol: AmqpProtocol = None  # type: ignore[assignment]
        self._transport: asyncio.Transport = None  # type: ignore[assignment]
        self._task: asyncio.Task = None  # type: ignore[assignment]
        self.tenant_events = _TenantEvents(self, config, broadcast)

    @classmethod
    def _get_unique_id(cls) -> int:
        id_ = cls._id_counter.value  # type: ignore[attr-defined]
        cls._id_counter.value += 1  # type: ignore[attr-defined]
        return id_

    @property
    def is_closing(self):
        return self._closing.is_set()

    @property
    def is_connected(self):
        return self._connected.is_set()

    async def run(self):
        while True:
            if not await self.connect():
                return

            # Wait for the connection to terminate
            await self._protocol.wait_closed()
            self._transport.close()
            self._connected.clear()

            # Notify consumers of disconnection
            await self._notify_closed()

            # if terminated, exit
            if self.is_closing:
                logger.info('[connection %d] connection to bus closed', self._id)
                return

            logger.info(
                '[connection %d] unexpectedly lost connection to bus, attempting to reconnect...',
                self._id,
            )

    async def connect(self):
        timeouts = chain((1, 2, 4, 8, 16), repeat(32))
        while True:
            try:
                transport, protocol = await aioamqp.from_url(self._url, heartbeat=10)
            except (AmqpClosedConnection, OSError):
                timeout = next(timeouts)
                logger.debug(
                    '[connection %d] unable to connect, retrying in %d seconds',
                    self._id,
                    timeout,
                )
                try:
                    await asyncio.wait_for(self._closing.wait(), timeout)
                except TimeoutError:
                    continue
                logger.info('[connection %d] cancelling connection...', self._id)
                self._closing.set()
                return False
            else:
                self._transport, self._protocol = transport, protocol
                self._connected.set()
                logger.info('[connection %d] connected to bus', self._id)
                return True

    async def disconnect(self):
        self._closing.set()
        if self.is_connected:
            await self._protocol.close()
            self._transport.close()

    async def get_channel(self, *, wait: bool = True) -> Channel:
        if not self.is_connected and not wait:
            raise BusConnectionError(
                f'[connection {self._id}] connection isn\'t established yet'
            )

        try:
            await self._wait_for_connection()
            return await self._protocol.channel()
        except (AmqpClosedConnection, BusConnectionError, ChannelClosed):
            raise BusConnectionError(
                f'[connection {self._id}] failed to create a new channel'
            )

    def spawn_consumer(self, config: dict, token: TokenDict) -> BusConsumer:
        consumer = BusConsumer(self, config, token)
        self._consumers.append(consumer)
        return consumer

    def remove_consumer(self, consumer: BusConsumer) -> None:
        if consumer not in self._consumers:
            raise ValueError('consumer does not belong to this connection')
        self._consumers.remove(consumer)

    async def _notify_closed(self):
        tasks = [consumer.connection_lost() for consumer in self._consumers]
        await asyncio.gather(*tasks)

    async def _wait_for_connection(self):
        futs = [
            asyncio.create_task(self._closing.wait()),
            asyncio.create_task(self._connected.wait()),
        ]
        try:
            await asyncio.wait(futs, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for fut in futs:
                fut.cancel()
        if self.is_closing:
            raise BusConnectionError(f'[connection {self._id}] connection is closing')


class _BusConnectionPool:
    def __init__(self, url: str, pool_size: int, config: dict[str, Any]):
        self._loop = asyncio.get_event_loop()
        self._connections = [_BusConnection(url, config) for _ in range(pool_size)]
        self._tasks: set = set()
        self._iterator = cycle(self._connections)

    def __len__(self):
        return len(self._connections)

    async def start(self):
        self._tasks = {
            self._loop.create_task(connection.run()) for connection in self._connections
        }
        logger.info('bus connection pool initialized with %d connections', len(self))

    async def stop(self):
        await asyncio.gather(
            *{
                asyncio.create_task(connection.disconnect())
                for connection in self._connections
            }
        )

        # wait for connections to close gracefully or force after 5 sec
        _, pending = await asyncio.wait(self._tasks, timeout=5.0)

        if pending:
            logger.info('some connections did not exit gracefully, forcing...')
            for task in pending:
                task.cancel()

        logger.info('bus connection pool closed (%s connections)', len(self))

    def get_connection(self):
        return next(self._iterator)


class BusConsumer:
    def __init__(self, connection: _BusConnection, config: dict, token: TokenDict):
        self._use_token(token)
        self._amqp_queue: str | None = None
        self._bound_exchange: str | None = None
        self._channel: Channel = None
        self._connection: _BusConnection = connection
        self._consumer_tag: str | None = None
        self._exchange_name: str = config['bus']['exchange_name']
        self._prefetch: int = config['bus']['consumer_prefetch']
        self._origin_uuid: str = config['uuid']
        self._queue: asyncio.Queue = asyncio.Queue()
        self._lost: bool = False
        self._tenant_uuid: str | None = (
            None if self._user.is_admin() else self._user.tenant_uuid
        )
        self._event_names: set[str] = set()
        self._user_header: str | None = None
        self._websocket: tuple[Any, Encoder] | None = None

    async def __aenter__(self) -> BusConsumer:
        await self._start_consuming()
        return self

    async def __aexit__(self, *args: object) -> None:
        await self._release()

    def __aiter__(self) -> BusConsumer:
        return self

    async def __anext__(self) -> BusMessage:
        payload = await self._queue.get()
        if isinstance(payload, Exception):
            raise payload
        return payload

    @property
    def _filters_events(self) -> bool:
        return self._tenant_uuid is not None

    def _decode_content(self, content: bytes, properties: Properties) -> BusMessage:
        event = _parse_event(content, properties)
        if not self._has_access(event.acl):
            raise EventPermissionError(
                f'user `{self._user.uuid}` doesn\'t have '
                f'the required ACL for event `{event.name}` (missing: {event.acl})'
            )
        return event

    def _admin_binding(self, event_name: str) -> dict[str, Any]:
        binding = {'origin_uuid': self._origin_uuid}
        if event_name != '*':
            binding['name'] = event_name
        return binding

    def _is_subscribed(self, event_name: str | None) -> bool:
        return (
            not self._filters_events
            or '*' in self._event_names
            or event_name in self._event_names
        )

    def accepts(self, event: BusMessage) -> bool:
        return self._is_subscribed(_name_header(event.headers)) and self._has_access(
            event.acl
        )

    def is_addressed(self, event: BusMessage) -> bool:
        return (
            self._user_header is not None
            and event.headers.get(self._user_header) is True
        )

    @property
    def websocket(self) -> tuple[Any, Encoder] | None:
        return self._websocket

    def attach_websocket(self, websocket: Any, encode: Encoder) -> None:
        self._websocket = (websocket, encode)

    def broadcast_target(self) -> tuple[Any, Encoder] | None:
        # a broadcast skips the session queue and its drain: it must neither
        # overtake queued events nor pile up behind a slow client
        if self._websocket is None or not self._queue.empty():
            return None
        transport = self._websocket[0].transport
        _, high_water = transport.get_write_buffer_limits()
        if transport.get_write_buffer_size() >= high_water:
            return None
        return self._websocket

    def deliver(self, event: BusMessage) -> None:
        self._queue.put_nowait(event)

    async def _on_message(
        self,
        channel: Channel,
        content: bytes,
        envelope: Envelope,
        properties: Properties,
    ) -> None:
        try:
            self._handle_message(content, properties)
        finally:
            await channel.basic_client_ack(envelope.delivery_tag, multiple=True)

    def _handle_message(self, content: bytes, properties: Properties) -> None:
        if not self._is_subscribed(_name_header(properties.headers or {})):
            return
        try:
            event = self._decode_content(content, properties)
        except InvalidEvent as exc:
            logger.error('error during message decoding (reason: %s)', exc)
        except EventPermissionError as exc:
            logger.debug('discarding event (reason: %s)', exc)
        else:
            self.deliver(event)

    async def _start_consuming(self) -> None:
        try:
            await self._open()
        except BaseException as exc:
            await self._release()
            if isinstance(exc, (AmqpClosedConnection, ChannelClosed)):
                raise BusConnectionError(f'unable to start consuming: {exc}')
            raise

        if self._user.is_master_tenant():
            logger.debug('user `%s` connected as global admin', self._user.uuid)
        elif self._user.is_admin():
            logger.debug('user `%s` connected as tenant\'s admin', self._user.uuid)
        else:
            logger.debug('user `%s` connected as user', self._user.uuid)

    async def _open(self) -> None:
        channel = self._channel = await self._connection.get_channel(wait=False)

        if self._tenant_uuid is not None:
            exchange = await self._connection.tenant_events.subscribe(
                self._tenant_uuid, self
            )
        elif self._user.is_master_tenant():
            exchange = self._exchange_name
        else:
            exchange = await _declare_tenant_exchange(
                channel, self._exchange_name, self._user.tenant_uuid, self._origin_uuid
            )
        self._bound_exchange = exchange

        queue = self._generate_name(f'user-{self._user.uuid}', token_hex(3))
        self._amqp_queue = await _declare_exclusive_queue(
            channel, queue, self._prefetch
        )
        self._consumer_tag = await _consume(channel, self._on_message, self._amqp_queue)

    async def _release(self) -> None:
        self._websocket = None
        try:
            # free this channel before the tenant unbinding opens one
            try:
                await self._close_channel()
            finally:
                if self._tenant_uuid is not None:
                    await self._connection.tenant_events.unsubscribe(
                        self._tenant_uuid, self
                    )
        finally:
            self._connection.remove_consumer(self)

    async def _close_channel(self) -> None:
        if self._channel is None or not self._channel.is_open:
            return
        try:
            if self._consumer_tag is not None:
                await self._channel.basic_cancel(self._consumer_tag)
        except (AmqpClosedConnection, ChannelClosed) as exc:
            logger.debug('error while cancelling consumer: %s', exc)
        await _close_quietly(self._channel)

    async def bind(self, event_name: str) -> None:
        if not self._filters_events:
            await self._queue_bind(self._admin_binding(event_name))
            return

        if self._user_header is None:
            user_uuid = self._user.uuid
            await self._queue_bind(_user_binding(user_uuid))
            self._user_header = _user_header(user_uuid)
        self._event_names.add(event_name)

    async def connection_lost(self) -> None:
        if self._lost:
            return
        self._lost = True
        self._queue.put_nowait(BusConnectionLostError())

    async def unbind(self, event_name: str) -> None:
        if not self._filters_events:
            await self._queue_unbind(self._admin_binding(event_name))
            return

        self._event_names.discard(event_name)

    async def _queue_bind(self, arguments: dict[str, Any]) -> None:
        await self._channel.queue_bind(
            self._amqp_queue, self._bound_exchange, '', arguments=arguments
        )

    async def _queue_unbind(self, arguments: dict[str, Any]) -> None:
        await self._channel.queue_unbind(
            self._amqp_queue, self._bound_exchange, '', arguments=arguments
        )

    def get_token(self) -> dict[str, str]:
        return {
            'token': self._user.token_id,
            'utc_expires_at': self._user.token_utc_expires_at,
        }

    def set_token(self, token: TokenDict) -> None:
        # admin sessions bind every user's events: a demoted token must reconnect
        if not self._filters_events and not _UserHelper.from_token(token).is_admin():
            raise AuthenticationError('token renewed without admin rights')
        self._use_token(token)

    def _use_token(self, token: TokenDict) -> None:
        self._user = user = _UserHelper.from_token(token)
        access = AccessCheck(user.uuid, user.session_uuid, user.acl)
        self._has_access: Callable[[str | None], bool] = lru_cache(maxsize=256)(
            access.matches_required_access
        )

    @staticmethod
    def _generate_name(*parts: str) -> str:
        return '.'.join(['wazo-websocketd', *parts])


class BusMessage(NamedTuple):
    name: str
    headers: dict
    acl: str | None
    content: dict
    raw: str


def _name_header(headers: dict[str, Any]) -> str | None:
    name = headers.get('name')
    return name if isinstance(name, str) else None


def _parse_event(content: bytes, properties: Properties) -> BusMessage:
    headers = properties.headers
    try:
        decoded = content.decode('utf-8')
        message = json.loads(decoded)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise InvalidEvent('unable to decode message')

    if not isinstance(message, dict):
        raise InvalidEvent('invalid message format (not a dict)')

    event_name = headers.get('name') or message.get('name')
    if not event_name:
        raise InvalidEvent('event is missing `name` field')
    if not isinstance(event_name, str):
        raise InvalidEvent(
            f'event name is not a string (type: {type(event_name).__name__})'
        )

    if 'required_acl' not in headers:
        raise EventPermissionError(f'event `{event_name}` doesn\'t contain ACLs`')
    acl = headers.get('required_acl')

    if isinstance(acl, bytes):
        acl = acl.decode('utf-8')
    if acl and not isinstance(acl, str):
        raise InvalidEvent(f'event ACL is not a string (type: {type(acl).__name__})')

    return BusMessage(event_name, headers, acl, message, decoded)


class BusService:
    def __init__(self, config: dict):
        poolsize: int = config.get('worker_connections', 1)
        url: str = 'amqp://{username}:{password}@{host}:{port}//'.format(
            **config['bus']
        )

        self._config = config
        self._connection_pool = _BusConnectionPool(url, poolsize, config)

    async def __aenter__(self):
        await self._connection_pool.start()
        return self

    async def __aexit__(self, *args):
        await self._connection_pool.stop()

    async def create_consumer(self, token: TokenDict) -> BusConsumer:
        connection = self._connection_pool.get_connection()
        return connection.spawn_consumer(self._config, token)

    async def initialize_exchanges(self):
        async def create_exchange(config: dict, channel: Channel):
            name: str = config['bus']['exchange_name']
            type_: str = config['bus']['exchange_type']
            await channel.exchange(name, type_, durable=True)
            logger.info('exchange `%s` initialized', name)

        # Migration <22.13
        # Upgrading from a previous version will keep `wazo-websocketd` exchange
        # since it is durable, but is no longer needed, so let's delete it if unused
        async def remove_deprecated(config: dict, channel: Channel):
            if config['bus']['exchange_name'] != 'wazo-websocketd':
                await channel.exchange_delete('wazo-websocketd', if_unused=True)
                logger.info('migration: removed legacy `wazo-websocketd` exchange...')

        logger.info('configuring RabbitMQ for wazo-websocketd...')
        connection = self._connection_pool.get_connection()
        try:
            channel = await connection.get_channel(wait=True)
        except BusConnectionError:
            return

        await create_exchange(self._config, channel)
        await remove_deprecated(self._config, channel)
        await channel.close()

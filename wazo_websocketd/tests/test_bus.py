# Copyright 2016-2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterable
from datetime import datetime
from typing import Any
from unittest.mock import Mock, sentinel
from uuid import uuid4

import pytest
from aioamqp.exceptions import AmqpClosedConnection, ChannelClosed
from aioamqp.properties import Properties
from wazo_auth_client.types import TokenDict

from ..bus import BusConsumer, BusMessage, Encoder, _BusConnection
from ..config import _DEFAULT_CONFIG
from ..exception import (
    AuthenticationError,
    BusConnectionError,
    BusConnectionLostError,
    EventPermissionError,
    InvalidEvent,
)
from .fake_amqp import FakeBroker

ORIGIN_UUID = 'origin-uuid'
CONFIG: dict[str, Any] = dict(_DEFAULT_CONFIG, uuid=ORIGIN_UUID)


def _token(**metadata: Any) -> TokenDict:
    now = f'{datetime.now()}'
    return {
        'token': f'{uuid4()}',
        'session_uuid': f'{uuid4()}',
        'acl': ['some.acl'],
        'metadata': {
            'uuid': f'{uuid4()}',
            'tenant_uuid': f'{uuid4()}',
            'auth_id': f'{uuid4()}',
            'pbx_user_uuid': f'{uuid4()}',
            'xivo_uuid': f'{uuid4()}',
            **metadata,
        },
        'utc_expires_at': now,
        'expires_at': now,
        'issued_at': now,
        'utc_issued_at': now,
        'user_agent': 'some-user-agent',
        'remote_addr': '127.0.0.1',
        'xivo_uuid': f'{uuid4()}',
        'auth_id': f'{uuid4()}',
    }


def _consumer(origin_uuid: Any = None, **metadata: Any) -> BusConsumer:
    config = dict(_DEFAULT_CONFIG, uuid=origin_uuid or Mock())
    return BusConsumer(Mock(), config, _token(**metadata))


def _properties(**headers: Any) -> Properties:
    return Mock(headers=headers)


@pytest.fixture
def broker() -> FakeBroker:
    return FakeBroker()


WRITE_LIMIT = 2**16


class FakeTransport:
    def __init__(self) -> None:
        self.buffered = 0

    def get_write_buffer_size(self) -> int:
        return self.buffered

    def get_write_buffer_limits(self) -> tuple[int, int]:
        return WRITE_LIMIT // 4, WRITE_LIMIT


class FakeWebSocket:
    def __init__(self) -> None:
        self.received: list[str] = []
        self.transport = FakeTransport()


class Broadcasts:
    def __init__(self) -> None:
        self.calls: list[tuple[list[FakeWebSocket], str]] = []

    def __call__(self, websockets: Iterable[FakeWebSocket], message: str) -> None:
        targets = list(websockets)
        self.calls.append((targets, message))
        for websocket in targets:
            websocket.received.append(message)


@pytest.fixture
def broadcasts() -> Broadcasts:
    return Broadcasts()


@pytest.fixture
def connection(broker: FakeBroker, broadcasts: Broadcasts) -> _BusConnection:
    connection = _BusConnection('amqp://fake', CONFIG, broadcast=broadcasts)
    connection._protocol = broker
    connection._connected.set()
    return connection


class TestBusDecoding:
    def setup_method(self):
        self.consumer = _consumer()

    def test_a_decoded_event_carries_its_name_acl_and_payload(self):
        properties = _properties(name='foo', required_acl='some.acl')

        event = self.consumer._decode_content(b'{}', properties)

        assert event.name == 'foo'
        assert event.acl == 'some.acl'
        assert event.content == {}
        assert event.raw == '{}'

    def test_an_event_without_a_required_acl_is_decoded_with_none(self):
        properties = _properties(name='foo', required_acl=None)

        event = self.consumer._decode_content(b'{}', properties)

        assert event == BusMessage('foo', properties.headers, None, {}, '{}')

    def test_an_event_missing_its_required_acl_header_is_refused(self):
        with pytest.raises(EventPermissionError):
            self.consumer._decode_content(b'{}', _properties(name='foo'))

    @pytest.mark.parametrize(
        ('content', 'headers'),
        [
            pytest.param(b'{}', {'required_acl': 'some.acl'}, id='missing name'),
            pytest.param(
                b'{}',
                {'name': None, 'required_acl': 'some.acl'},
                id='name is not a string',
            ),
            pytest.param(
                b'{"name": ["foo"]}',
                {'required_acl': 'some.acl'},
                id='name in body is not a string',
            ),
            pytest.param(
                b'{}',
                {'name': ['foo'], 'required_acl': 'some.acl'},
                id='name in headers is not a string',
            ),
            pytest.param(
                b'{}', {'name': 'foo', 'required_acl': 2}, id='acl is not a string'
            ),
            pytest.param(
                b'{"name": "\xe8"}',
                {'name': 'foo', 'required_acl': 'some.acl'},
                id='undecodable bytes',
            ),
            pytest.param(
                b'{invalid',
                {'name': 'foo', 'required_acl': 'some.acl'},
                id='invalid json',
            ),
            pytest.param(
                b'2',
                {'name': 'foo', 'required_acl': 'some.acl'},
                id='root is not an object',
            ),
        ],
    )
    def test_a_malformed_event_is_refused(self, content, headers):
        with pytest.raises(InvalidEvent):
            self.consumer._decode_content(content, _properties(**headers))

    def test_an_acl_of_the_wrong_type_is_named_in_the_refusal(self):
        properties = _properties(name='foo', required_acl=2)

        with pytest.raises(InvalidEvent) as refusal:
            self.consumer._decode_content(b'{}', properties)

        assert str(refusal.value) == 'event ACL is not a string (type: int)'


class TestBusDispatching:
    def setup_method(self):
        self.consumer = _consumer()

    async def test_a_lost_connection_is_raised_to_whoever_is_consuming(self):
        await self.consumer.connection_lost()

        with pytest.raises(BusConnectionLostError):
            async for _ in self.consumer:
                pass

    async def test_a_lost_connection_is_reported_once(self):
        await self.consumer.connection_lost()
        await self.consumer.connection_lost()

        assert _received(self.consumer) == ['BusConnectionLostError']

    async def test_a_queued_event_is_handed_to_the_consumer(self):
        event = BusMessage(
            'foo', sentinel.headers, 'some.acl', sentinel.payload, sentinel.content
        )

        await self.consumer._queue.put(event)

        async for message in self.consumer:
            assert message == event
            break


class TestBusBindings:
    @pytest.mark.parametrize(
        'metadata',
        [
            pytest.param({'purpose': 'user', 'admin': True}, id='tenant admin'),
            pytest.param({'purpose': 'internal'}, id='internal'),
            pytest.param({'purpose': 'external_api'}, id='external api'),
        ],
    )
    def test_a_privileged_token_binds_to_everything_from_this_origin(self, metadata):
        origin_uuid = Mock()
        consumer = _consumer(origin_uuid=origin_uuid, **metadata)

        assert consumer._admin_binding('some_event') == {
            'name': 'some_event',
            'origin_uuid': origin_uuid,
        }
        assert consumer._admin_binding('*') == {'origin_uuid': origin_uuid}


class TestBusConnection:
    async def test_getting_a_channel_leaves_no_task_behind(self, connection):
        tasks = asyncio.all_tasks()

        await connection.get_channel()
        await _settle()

        assert asyncio.all_tasks() == tasks


class TestBusConsumerLifecycle:
    async def test_a_started_consumer_consumes_its_own_queue(self, broker, connection):
        consumer = connection.spawn_consumer(CONFIG, _token())

        async with consumer:
            assert broker.queues_like('wazo-websocketd.user-')

        assert not broker.queues_like('wazo-websocketd.user-')
        assert consumer not in connection._consumers

    @pytest.mark.parametrize('admin', [False, True], ids=['user', 'admin'])
    @pytest.mark.parametrize('operation', ['queue', 'basic_consume'])
    async def test_a_consumer_failing_to_start_is_released(
        self, broker, connection, operation, admin
    ):
        broker.fail(operation)
        consumer = connection.spawn_consumer(CONFIG, _token(admin=admin))

        with pytest.raises(BusConnectionError):
            async with consumer:
                pass

        assert consumer not in connection._consumers
        assert not any(channel.is_open for channel in broker.channels)


class TestUserSession:
    @pytest.fixture
    async def user(self, connection: _BusConnection) -> AsyncIterator[BusConsumer]:
        async with _user(connection) as consumer:
            yield consumer

    async def test_binds_its_queue_once_whatever_it_subscribes_to(self, broker, user):
        await user.bind('foo')
        await user.bind('bar')
        await user.bind('*')

        [queue] = broker.queues_like('wazo-websocketd.user-')
        assert broker.bindings(queue) == [{f'user_uuid:{_uuid(user)}': True}]

    async def test_receives_only_subscribed_events(self, broker, user):
        await user.bind('foo')

        await _publish(broker, user, 'foo')
        await _publish(broker, user, 'bar')
        await _publish(broker, user, 'foo', to='*')
        await _publish(broker, user, 'bar', to='*')

        assert _received(user) == ['foo', 'foo']

    async def test_ignores_events_without_a_name_header(self, broker, user):
        await user.bind('foo')

        await _publish(broker, user, 'foo', named=False)
        await _publish(broker, user, 'foo', to='*', named=False)

        assert _received(user) == []

    async def test_receives_events_without_a_name_header_when_subscribed_to_all(
        self, broker, user
    ):
        await user.bind('*')

        await _publish(broker, user, 'foo', named=False)
        await _publish(broker, user, 'foo', to='*', named=False)

        assert _received(user) == ['foo', 'foo']

    async def test_receives_every_event_when_subscribed_to_all(self, broker, user):
        await user.bind('*')

        await _publish(broker, user, 'foo')
        await _publish(broker, user, 'bar', to='*')

        assert _received(user) == ['foo', 'bar']

    async def test_stops_receiving_unsubscribed_events(self, broker, user):
        await user.bind('foo')
        await user.bind('bar')
        await user.unbind('foo')

        await _publish(broker, user, 'foo')
        await _publish(broker, user, 'bar')

        assert _received(user) == ['bar']

    async def test_does_not_receive_events_for_other_users(self, broker, user):
        await user.bind('*')

        await _publish(broker, user, 'foo', to=str(uuid4()))

        assert _received(user) == []

    async def test_applies_the_acl_of_its_renewed_token(self, broker, user):
        await user.bind('foo')
        await _publish(broker, user, 'foo', to='*')
        token = _token(purpose='user', uuid=_uuid(user), tenant_uuid=_tenant(user))
        token['acl'] = ['other.acl']
        user.set_token(token)

        await _publish(broker, user, 'foo', to='*')
        await _publish(broker, user, 'foo')

        assert _received(user) == ['foo']

    async def test_subscribes_to_nothing_when_its_binding_fails(self, broker, user):
        broker.fail('queue_bind')

        with pytest.raises(ChannelClosed):
            await user.bind('foo')

        assert not user.accepts(BusMessage('foo', {}, 'some.acl', {}, '{}'))

    async def test_receives_once_an_event_for_its_bound_user_after_a_token_switch(
        self, broker, user
    ):
        await user.bind('foo')
        bound_uuid = _uuid(user)
        user.set_token(_token(purpose='user', tenant_uuid=_tenant(user)))

        await _publish(broker, user, 'foo', to=(bound_uuid, '*'))

        assert _received(user) == ['foo']

    async def test_keeps_filtering_when_its_token_is_renewed_as_admin(
        self, broker, user
    ):
        await user.bind('foo')
        user.set_token(_token(uuid=_uuid(user), tenant_uuid=_tenant(user), admin=True))

        await _publish(broker, user, 'bar')

        assert _received(user) == []


TENANTS_QUEUE = 'wazo-websocketd.tenants.'


class TestTenantEvents:
    async def test_sessions_of_a_tenant_share_one_binding(self, broker, connection):
        tenant = str(uuid4())
        async with _user(connection, tenant), _user(connection, tenant):
            [queue] = broker.queues_like(TENANTS_QUEUE)
            assert broker.bindings(queue) == [{'user_uuid:*': True}]

    async def test_a_tenant_event_reaches_each_subscribed_session_once(
        self, broker, connection
    ):
        tenant = str(uuid4())
        async with _user(connection, tenant) as alice, _user(connection, tenant) as bob:
            await alice.bind('foo')
            await bob.bind('*')

            await _publish(broker, alice, 'foo', to='*')

            assert _received(alice) == ['foo']
            assert _received(bob) == ['foo']

    async def test_a_tenant_event_is_encoded_once_per_format(
        self, broker, connection, broadcasts
    ):
        tenant = str(uuid4())
        alice = _user(connection, tenant)
        bob = _user(connection, tenant)
        carol = _user(connection, tenant, encode=_shouted_name)
        async with alice, bob, carol:
            for session in (alice, bob, carol):
                await session.bind('foo')

            await _publish(broker, alice, 'foo', to='*')

        assert sorted(
            (len(websockets), message) for websockets, message in broadcasts.calls
        ) == [(1, 'FOO'), (2, 'foo')]

    async def test_a_session_not_started_receives_tenant_events_through_its_queue(
        self, broker, connection
    ):
        async with _user(connection, started=False) as alice:
            await alice.bind('foo')

            await _publish(broker, alice, 'foo', to='*')

            assert _queued(alice) == ['foo']

    async def test_a_tenant_event_follows_the_events_queued_before_it(
        self, broker, connection
    ):
        async with _user(connection) as alice:
            await alice.bind('*')

            await _publish(broker, alice, 'foo')
            await _publish(broker, alice, 'bar', to='*')

            assert _queued(alice) == ['foo', 'bar']
            assert _written(alice) == []

    async def test_a_congested_session_receives_tenant_events_through_its_queue(
        self, broker, connection
    ):
        tenant = str(uuid4())
        async with _user(connection, tenant) as alice, _user(connection, tenant) as bob:
            await alice.bind('foo')
            await bob.bind('foo')
            _websocket(alice).transport.buffered = WRITE_LIMIT

            await _publish(broker, alice, 'foo', to='*')

            assert _queued(alice) == ['foo']
            assert _written(alice) == []
            assert _written(bob) == ['foo']

    async def test_a_leaving_session_receives_no_more_tenant_events(
        self, broker, connection
    ):
        alice = await _user(connection).__aenter__()
        await alice.bind('foo')
        websocket = _websocket(alice)
        gate = broker.hold('queue_bind')
        bob_starting = asyncio.create_task(_user(connection).__aenter__())
        await _settle()
        alice_leaving = asyncio.create_task(alice.__aexit__(None, None, None))
        await _settle()

        await _publish(broker, alice, 'foo', to='*')

        gate.set()
        await alice_leaving
        await (await bob_starting).__aexit__(None, None, None)
        assert websocket.received == []

    async def test_a_session_cancelled_while_leaving_receives_no_more_tenant_events(
        self, broker, connection
    ):
        tenant = str(uuid4())
        async with _user(connection, tenant) as bob:
            await bob.bind('foo')
            alice = await _user(connection, tenant).__aenter__()
            await alice.bind('foo')
            gate = broker.hold('basic_cancel')
            alice_leaving = asyncio.create_task(alice.__aexit__(None, None, None))
            await _settle()
            alice_leaving.cancel()
            with pytest.raises(asyncio.CancelledError):
                await alice_leaving
            gate.set()

            await _publish(broker, bob, 'foo', to='*')

            assert _received(alice) == []

    async def test_an_event_for_a_user_and_its_tenant_reaches_it_once(
        self, broker, connection
    ):
        tenant = str(uuid4())
        async with _user(connection, tenant) as alice, _user(connection, tenant) as bob:
            await alice.bind('foo')
            await bob.bind('foo')

            await _publish(broker, alice, 'foo', to=(_uuid(alice), '*'))

            assert _received(alice) == ['foo']
            assert _received(bob) == ['foo']

    async def test_a_tenant_event_is_filtered_per_session(self, broker, connection):
        tenant = str(uuid4())
        alice = _user(connection, tenant)
        bob = _user(connection, tenant)
        carol = _user(connection, tenant, acl=['other.acl'])
        async with alice, bob, carol:
            await alice.bind('foo')
            await bob.bind('bar')
            await carol.bind('foo')

            await _publish(broker, alice, 'foo', to='*')

            assert _received(alice) == ['foo']
            assert _received(bob) == []
            assert _received(carol) == []

    async def test_a_malformed_tenant_event_leaves_the_next_ones_flowing(
        self, broker, connection
    ):
        async with _user(connection) as alice:
            await alice.bind('foo')

            await _publish(broker, alice, 'foo', to='*', acl=2)
            await _publish(broker, alice, 'foo', to='*')

            assert _received(alice) == ['foo']

    async def test_a_tenant_event_does_not_reach_other_tenants(
        self, broker, connection
    ):
        async with _user(connection) as alice, _user(connection) as bob:
            await alice.bind('foo')
            await bob.bind('foo')

            await _publish(broker, alice, 'foo', to='*')

            assert _received(alice) == ['foo']
            assert _received(bob) == []

    async def test_the_binding_lasts_until_the_last_session_leaves(
        self, broker, connection
    ):
        tenant = str(uuid4())
        alice = _user(connection, tenant)
        async with _user(connection, tenant):
            async with alice:
                pass
            [queue] = broker.queues_like(TENANTS_QUEUE)
            assert broker.bindings(queue) == [{'user_uuid:*': True}]

        assert broker.bindings(queue) == []

    async def test_a_bound_tenant_does_not_wait_for_another_tenant_binding(
        self, broker, connection
    ):
        async with _user(connection) as alice:
            gate = broker.hold('queue_bind')
            bob = _user(connection)
            bob_starting = asyncio.create_task(bob.__aenter__())
            await _settle()

            carol = _user(connection, _tenant(alice))
            carol_starting = asyncio.create_task(carol.__aenter__())
            await _settle()
            carol_started = carol_starting.done()

            gate.set()
            for starting in (bob_starting, carol_starting):
                await (await starting).__aexit__(None, None, None)
            assert carol_started

    async def test_a_session_leaving_a_bound_tenant_does_not_wait_for_a_binding(
        self, broker, connection
    ):
        tenant = str(uuid4())
        async with _user(connection, tenant):
            alice = await _user(connection, tenant).__aenter__()
            gate = broker.hold('queue_bind')
            bob_starting = asyncio.create_task(_user(connection).__aenter__())
            await _settle()

            alice_leaving = asyncio.create_task(alice.__aexit__(None, None, None))
            await _settle()
            alice_left = alice_leaving.done()

            gate.set()
            await alice_leaving
            await (await bob_starting).__aexit__(None, None, None)
            assert alice_left

    async def test_a_tenant_can_subscribe_again_after_its_sessions_left(
        self, broker, connection
    ):
        tenant = str(uuid4())
        async with _user(connection, tenant):
            pass

        async with _user(connection, tenant) as alice:
            await alice.bind('foo')
            await _publish(broker, alice, 'foo', to='*')

            assert _received(alice) == ['foo']

    async def test_losing_the_shared_channel_ends_tenant_sessions(
        self, broker, connection
    ):
        async with _user(connection) as alice, _admin(connection) as admin:
            [queue] = broker.queues_like(TENANTS_QUEUE)
            broker.consuming_channel(queue).kill()
            await _settle()

            assert _received(alice) == ['BusConnectionLostError']
            assert _received(admin) == []

        async with _user(connection) as bob:
            await bob.bind('foo')
            await _publish(broker, bob, 'foo', to='*')

            assert _received(bob) == ['foo']

    async def test_a_cancelled_shared_consumer_ends_tenant_sessions(
        self, broker, connection
    ):
        async with _user(connection) as alice:
            [queue] = broker.queues_like(TENANTS_QUEUE)
            await broker.cancel_consumer(queue)
            await _settle()

            assert _received(alice) == ['BusConnectionLostError']

        async with _user(connection) as bob:
            await bob.bind('foo')
            await _publish(broker, bob, 'foo', to='*')

            assert _received(bob) == ['foo']

    async def test_a_session_replaces_a_shared_channel_closed_unnoticed(
        self, broker, connection
    ):
        async with _user(connection) as alice:
            [queue] = broker.queues_like(TENANTS_QUEUE)
            broker.consuming_channel(queue).kill()

            async with _user(connection, _tenant(alice)) as bob:
                await bob.bind('foo')
                await _publish(broker, bob, 'foo', to='*')

                assert _received(alice) == ['BusConnectionLostError']
                assert _received(bob) == ['foo']

    async def test_a_lost_bus_connection_is_not_retried_by_the_binding(
        self, broker, connection
    ):
        broker.fail('exchange', error=AmqpClosedConnection)

        with pytest.raises(BusConnectionError):
            async with _user(connection):
                pass

    async def test_a_session_leaving_during_a_bus_outage_is_released(self, connection):
        alice = await _user(connection).__aenter__()
        connection._connected.clear()

        await alice.__aexit__(None, None, None)

        assert alice not in connection._consumers

    async def test_a_transient_binding_failure_is_retried(self, broker, connection):
        broker.fail('queue_bind')

        async with _user(connection) as alice:
            await alice.bind('foo')
            await _publish(broker, alice, 'foo', to='*')

            assert _received(alice) == ['foo']

    async def test_a_session_whose_tenant_cannot_be_bound_is_refused(
        self, broker, connection
    ):
        async with _user(connection) as alice:
            await alice.bind('foo')
            broker.fail('exchange', times=10)
            bob = _user(connection)

            with pytest.raises(BusConnectionError):
                async with bob:
                    pass

            assert bob not in connection._consumers
            await _publish(broker, alice, 'foo', to='*')
            assert _received(alice) == ['foo']

    @pytest.mark.parametrize('operation', ['queue', 'basic_consume'])
    async def test_a_session_failing_after_subscribing_releases_its_tenant(
        self, broker, connection, operation
    ):
        tenant = str(uuid4())
        async with _user(connection, tenant):
            broker.fail(operation)
            with pytest.raises(BusConnectionError):
                async with _user(connection, tenant):
                    pass
            [queue] = broker.queues_like(TENANTS_QUEUE)

        assert broker.bindings(queue) == []

    async def test_a_failed_unbinding_leaves_other_tenants_untouched(
        self, broker, connection
    ):
        async with _user(connection) as alice:
            await alice.bind('foo')
            broker.fail('queue_unbind')
            async with _user(connection):
                pass

            await _publish(broker, alice, 'foo', to='*')
            assert _received(alice) == ['foo']

    async def test_admin_sessions_do_not_use_the_shared_queue(self, broker, connection):
        async with _admin(connection):
            assert broker.queues_like(TENANTS_QUEUE) == []


class TestAdminSession:
    async def test_receives_subscribed_events_of_every_user(self, broker, connection):
        async with _admin(connection) as admin:
            await admin.bind('foo')
            await admin.bind('bar')
            await admin.unbind('foo')

            await _publish(broker, admin, 'foo', to=str(uuid4()))
            await _publish(broker, admin, 'bar', to=str(uuid4()))
            await _publish(broker, admin, 'baz', to='*')

            assert _received(admin) == ['bar']

    async def test_refuses_a_renewed_token_without_admin_rights(self, connection):
        async with _admin(connection) as admin:
            with pytest.raises(AuthenticationError):
                admin.set_token(_token(purpose='user', tenant_uuid=_tenant(admin)))


def _user(
    connection: _BusConnection,
    tenant_uuid: str | None = None,
    acl: list[str] | None = None,
    *,
    started: bool = True,
    encode: Encoder | None = None,
) -> BusConsumer:
    token = _token(purpose='user', tenant_uuid=tenant_uuid or str(uuid4()))
    token['acl'] = acl or ['some.acl']
    consumer = connection.spawn_consumer(CONFIG, token)
    if started:
        consumer.attach_websocket(FakeWebSocket(), encode or _name)
    return consumer


def _name(event: BusMessage) -> str:
    return event.name


def _shouted_name(event: BusMessage) -> str:
    return event.name.upper()


def _admin(connection: _BusConnection) -> BusConsumer:
    return connection.spawn_consumer(CONFIG, _token(purpose='user', admin=True))


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


def _websocket(consumer: BusConsumer) -> FakeWebSocket:
    assert consumer.websocket is not None
    websocket: FakeWebSocket = consumer.websocket[0]
    return websocket


def _uuid(consumer: BusConsumer) -> str:
    return consumer._user.uuid


def _tenant(consumer: BusConsumer) -> str:
    return consumer._user.tenant_uuid


async def _publish(
    broker: FakeBroker,
    consumer: BusConsumer,
    name: str,
    *,
    to: str | tuple[str, ...] | None = None,
    acl: object = 'some.acl',
    named: bool = True,
) -> None:
    recipients = (to,) if isinstance(to, str) else to or (_uuid(consumer),)
    await broker.publish(
        CONFIG['bus']['exchange_name'],
        {'name': name, 'required_acl': acl},
        named=named,
        origin_uuid=ORIGIN_UUID,
        tenant_uuid=_tenant(consumer),
        **{f'user_uuid:{recipient}': True for recipient in recipients},
    )


def _received(consumer: BusConsumer) -> list[str]:
    return _queued(consumer) + _written(consumer)


def _queued(consumer: BusConsumer) -> list[str]:
    events = []
    while not consumer._queue.empty():
        item = consumer._queue.get_nowait()
        events.append(
            item.name if isinstance(item, BusMessage) else type(item).__name__
        )
    return events


def _written(consumer: BusConsumer) -> list[str]:
    if consumer.websocket is None:
        return []
    websocket, _ = consumer.websocket
    events = list(websocket.received)
    websocket.received.clear()
    return events

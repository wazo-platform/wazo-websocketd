# Copyright 2016-2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import asyncio
from datetime import datetime
from unittest.mock import Mock, sentinel
from uuid import uuid4

import pytest
from xivo.auth_verifier import AccessCheck

from ..bus import BusConsumer, BusMessage, _BusConnection
from ..config import _DEFAULT_CONFIG
from ..exception import (
    BusConnectionError,
    BusConnectionLostError,
    EventPermissionError,
    InvalidEvent,
)
from .fake_amqp import FakeBroker

ORIGIN_UUID = 'origin-uuid'
CONFIG = dict(_DEFAULT_CONFIG, uuid=ORIGIN_UUID)


def _token(**metadata):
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


def _consumer(origin_uuid=None, **metadata):
    config = dict(_DEFAULT_CONFIG, uuid=origin_uuid or Mock())
    return BusConsumer(Mock(), config, _token(**metadata))


def _properties(**headers):
    return Mock(headers=headers)


@pytest.fixture
def broker() -> FakeBroker:
    return FakeBroker()


@pytest.fixture
def connection(broker):
    connection = _BusConnection('amqp://fake')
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
        self.consumer._access = Mock(AccessCheck)

    async def test_a_lost_connection_is_raised_to_whoever_is_consuming(self):
        await self.consumer.connection_lost()

        with pytest.raises(BusConnectionLostError):
            async for _ in self.consumer:
                pass

    async def test_a_queued_event_is_handed_to_the_consumer(self):
        event = BusMessage(
            'foo', sentinel.headers, 'some.acl', sentinel.payload, sentinel.content
        )

        await self.consumer._queue.put(event)

        async for message in self.consumer:
            assert message == event
            break


class TestBusBindings:
    def test_a_user_binds_to_its_own_events_and_to_the_broadcasts(self):
        user_uuid = str(uuid4())
        consumer = _consumer(purpose='user', admin=False, uuid=user_uuid)

        assert consumer._generate_bindings('some_event') == [
            {'name': 'some_event', f'user_uuid:{user_uuid}': True},
            {'name': 'some_event', 'user_uuid:*': True},
        ]
        assert consumer._generate_bindings('*') == [
            {f'user_uuid:{user_uuid}': True},
            {'user_uuid:*': True},
        ]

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

        assert consumer._generate_bindings('some_event') == [
            {'name': 'some_event', 'origin_uuid': origin_uuid},
        ]
        assert consumer._generate_bindings('*') == [{'origin_uuid': origin_uuid}]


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

    @pytest.mark.parametrize('operation', ['exchange', 'queue', 'basic_consume'])
    async def test_a_consumer_failing_to_start_is_released(
        self, broker, connection, operation
    ):
        broker.fail(operation)
        consumer = connection.spawn_consumer(CONFIG, _token())

        with pytest.raises(BusConnectionError):
            async with consumer:
                pass

        assert consumer not in connection._consumers
        assert not any(channel.is_open for channel in broker.channels)


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0)

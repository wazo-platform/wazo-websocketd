# Copyright 2016-2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID, uuid4

from wazo_test_helpers import until

from .helpers.base import IntegrationTest, use_asset
from .helpers.constants import (
    MASTER_TENANT_UUID,
    TENANT1_UUID,
    TENANT2_UUID,
    USER1_UUID,
    USER2_UUID,
)
from .helpers.websocketd import WebSocketdClient


@use_asset('base')
class TestBus(IntegrationTest):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.event = {'name': 'foo', 'required_acl': None}
        self.subscribe_event_name = self.event['name']
        self.tenant_uuid = TENANT1_UUID
        self.user_uuid = uuid4()
        self.token = self.auth_client.make_token(
            user_uuid=self.user_uuid, acl=['websocketd', 'event.foo', 'event.bar']
        )

    async def asyncTearDown(self):
        self.auth_client.revoke_token(self.token)
        await super().asyncTearDown()

    async def test_receive_message_with_matching_event_name(self):
        await self._prepare()

        event = await self.websocketd_client.recv_msg()

        self.assertEqual(event, self.event)

    async def test_receive_message_with_matching_acl(self):
        self.event['required_acl'] = 'event.foo'
        await self._prepare()

        event = await self.websocketd_client.recv_msg()

        self.assertEqual(event, self.event)

    async def test_dont_receive_message_with_non_matching_event_name(self):
        self.subscribe_event_name = 'bar'
        await self._prepare(skip_publish=True)
        sentinel = {'name': 'bar', 'required_acl': 'event.bar', 'sentinel': True}

        await self._publish(self.event)
        await self._publish(sentinel)

        self.assertEqual(await self.websocketd_client.recv_msg(), sentinel)

    async def test_dont_receive_message_with_no_acl_defined(self):
        del self.event['required_acl']
        await self._prepare(skip_publish=True)
        sentinel = {'name': 'foo', 'required_acl': 'event.foo', 'sentinel': True}

        await self._publish(self.event)
        await self._publish(sentinel)

        self.assertEqual(await self.websocketd_client.recv_msg(), sentinel)

    async def test_dont_receive_message_with_non_matching_acl(self):
        self.event['required_acl'] = 'token.doesnt.have.this.acl'
        await self._prepare(skip_publish=True)
        sentinel = {'name': 'foo', 'required_acl': 'event.foo', 'sentinel': True}

        await self._publish(self.event)
        await self._publish(sentinel)

        self.assertEqual(await self.websocketd_client.recv_msg(), sentinel)

    async def test_dont_receive_message_before_start(self):
        await self._prepare(skip_start=True)

        await self.websocketd_client.wait_for_nothing()

    async def test_receive_message_v2(self):
        self.event = {'name': 'foo', 'required_acl': 'event.foo'}
        await self._prepare(version=2)
        event = await self.websocketd_client.recv_msg()
        self.assertEqual({"op": "event", "code": 0, "data": self.event}, event)

        with self.auth_client.token(acl=['websocketd']) as token:
            await self.websocketd_client.op_token(token)
            await self.bus_client.publish(self.event, self.tenant_uuid, self.user_uuid)
            await self.websocketd_client.wait_for_nothing()

        # Got right again
        with self.auth_client.token(acl=['websocketd', 'event.foo']) as token:
            await self.websocketd_client.op_token(token)
            await self.bus_client.publish(self.event, self.tenant_uuid, self.user_uuid)
            event = await self.websocketd_client.recv_msg()
        self.assertEqual({"op": "event", "code": 0, "data": self.event}, event)

    async def test_user_receives_user_events(self):
        event = {'name': 'foo', 'required_acl': 'event.foo'}

        async with self._connect(event):
            await self.bus_client.publish(event, user_uuid=USER1_UUID)
            self.assertEqual(event, await self.websocketd_client.recv_msg())

            await self.bus_client.publish(event, user_uuid='*')
            self.assertEqual(event, await self.websocketd_client.recv_msg())

    async def test_user_dont_receive_tenant_events_not_subscribed(self):
        event = {'name': 'foo', 'required_acl': 'event.foo'}
        other = {'name': 'bar', 'required_acl': 'event.foo'}
        sentinel = {**event, 'sentinel': True}

        async with self._connect(event):
            await self.bus_client.publish(other, user_uuid='*')
            await self.bus_client.publish(sentinel, user_uuid='*')
            self.assertEqual(await self.websocketd_client.recv_msg(), sentinel)

    async def test_users_of_a_tenant_all_receive_tenant_events(self):
        event = {'name': 'foo', 'required_acl': 'event.foo'}
        other_client = self._make_client()

        async with self._connect(event), self._connect(
            event, user_uuid=USER2_UUID, client=other_client
        ):
            await self.bus_client.publish(event, user_uuid='*')
            self.assertEqual(event, await self.websocketd_client.recv_msg())
            self.assertEqual(event, await other_client.recv_msg())

    async def test_user_receives_tenant_events_after_another_user_left(self):
        event = {'name': 'foo', 'required_acl': 'event.foo'}
        other_client = self._make_client()

        async with self._connect(event):
            ended = self._ended_sessions(USER2_UUID)
            async with self._connect(event, user_uuid=USER2_UUID, client=other_client):
                pass
            until.true(lambda: self._ended_sessions(USER2_UUID) > ended, timeout=5)

            await self.bus_client.publish(event, user_uuid='*')
            self.assertEqual(event, await self.websocketd_client.recv_msg())

    async def test_user_receives_tenant_events_v2(self):
        event = {'name': 'foo', 'required_acl': 'event.foo'}

        async with self._connect(event, version=2):
            await self.bus_client.publish(event, user_uuid='*')
            self.assertEqual(
                {'op': 'event', 'code': 0, 'data': event},
                await self.websocketd_client.recv_msg(),
            )

    async def test_user_dont_receive_tenant_events_before_start(self):
        event = {'name': 'foo', 'required_acl': 'event.foo'}

        async with self._connect(event, start=False):
            await self.bus_client.publish(event, user_uuid='*')
            await self.websocketd_client.wait_for_nothing()

    async def test_user_dont_receive_tenant_events_without_acl(self):
        event = {'name': 'foo', 'required_acl': 'event.foo'}
        forbidden = {'name': 'foo', 'required_acl': 'event.forbidden'}
        sentinel = {**event, 'sentinel': True}

        async with self._connect(event):
            await self.bus_client.publish(forbidden, user_uuid='*')
            await self.bus_client.publish(sentinel, user_uuid='*')
            self.assertEqual(await self.websocketd_client.recv_msg(), sentinel)

    async def test_user_dont_receive_event_for_other_users(self):
        event = {'name': 'foo', 'required_acl': 'event.foo'}

        sentinel = {**event, 'sentinel': True}

        async with self._connect(event):
            await self.bus_client.publish(event, user_uuid=USER2_UUID)
            await self.bus_client.publish(sentinel, user_uuid=USER1_UUID)
            self.assertEqual(await self.websocketd_client.recv_msg(), sentinel)

    async def test_user_dont_receive_events_from_other_tenants(self):
        event = {'name': 'foo', 'required_acl': 'event.foo'}

        sentinel = {**event, 'sentinel': True}

        async with self._connect(event):
            await self.bus_client.publish(event, tenant_uuid=TENANT2_UUID)
            await self.bus_client.publish(sentinel)
            self.assertEqual(await self.websocketd_client.recv_msg(), sentinel)

    async def test_user_dont_receive_events_from_master_tenant(self):
        event = {'name': 'foo', 'required_acl': 'event.foo'}

        sentinel = {**event, 'sentinel': True}

        async with self._connect(event):
            await self.bus_client.publish(event, tenant_uuid=MASTER_TENANT_UUID)
            await self.bus_client.publish(sentinel)
            self.assertEqual(await self.websocketd_client.recv_msg(), sentinel)

    async def test_user_receives_all_tenant_events_when_admin(self):
        event = {'name': 'foo', 'required_acl': 'event.foo'}

        async with self._connect(event, purpose='user', admin=True):
            await self.bus_client.publish(event, user_uuid=USER1_UUID)
            self.assertEqual(event, await self.websocketd_client.recv_msg())

            await self.bus_client.publish(event, user_uuid='*')
            self.assertEqual(event, await self.websocketd_client.recv_msg())

            await self.bus_client.publish(event, user_uuid=USER2_UUID)
            self.assertEqual(event, await self.websocketd_client.recv_msg())

    async def test_user_dont_receive_events_from_other_tenants_when_admin(self):
        event = {'name': 'foo', 'required_acl': 'event.foo'}

        sentinel = {**event, 'sentinel': True}

        async with self._connect(event, purpose='user', admin=True):
            await self.bus_client.publish(event, tenant_uuid=TENANT2_UUID)
            await self.bus_client.publish(sentinel)
            self.assertEqual(await self.websocketd_client.recv_msg(), sentinel)

    async def test_master_tenant_user_receives_all_messages(self):
        event = {'name': 'foo', 'required_acl': 'event.foo'}

        async with self._connect(event, tenant_uuid=MASTER_TENANT_UUID):
            await self.bus_client.publish(
                event, tenant_uuid=TENANT1_UUID, user_uuid=USER1_UUID
            )
            self.assertEqual(event, await self.websocketd_client.recv_msg())

            await self.bus_client.publish(
                event, tenant_uuid=TENANT2_UUID, user_uuid=USER2_UUID
            )
            self.assertEqual(event, await self.websocketd_client.recv_msg())

            await self.bus_client.publish(event, tenant_uuid=MASTER_TENANT_UUID)
            self.assertEqual(event, await self.websocketd_client.recv_msg())

    async def test_external_api_receives_all_tenant_events(self):
        event = {'name': 'foo', 'required_acl': 'event.foo'}

        async with self._connect(event, purpose='external_api'):
            await self.bus_client.publish(event, user_uuid=USER1_UUID)
            self.assertEqual(event, await self.websocketd_client.recv_msg())

            await self.bus_client.publish(event, user_uuid='*')
            self.assertEqual(event, await self.websocketd_client.recv_msg())

            await self.bus_client.publish(event, user_uuid=USER2_UUID)
            self.assertEqual(event, await self.websocketd_client.recv_msg())

    async def test_external_api_dont_receive_events_from_other_tenants(self):
        event = {'name': 'foo', 'required_acl': 'event.foo'}

        sentinel = {**event, 'sentinel': True}

        async with self._connect(event, purpose='external_api'):
            await self.bus_client.publish(event, tenant_uuid=TENANT2_UUID)
            await self.bus_client.publish(sentinel)
            self.assertEqual(await self.websocketd_client.recv_msg(), sentinel)

    async def test_internal_user_receives_all_tenant_events(self):
        event = {'name': 'foo', 'required_acl': 'event.foo'}

        async with self._connect(event, purpose='internal'):
            await self.bus_client.publish(event, user_uuid=USER1_UUID)
            self.assertEqual(event, await self.websocketd_client.recv_msg())

            await self.bus_client.publish(event, user_uuid='*')
            self.assertEqual(event, await self.websocketd_client.recv_msg())

            await self.bus_client.publish(event, user_uuid=USER2_UUID)
            self.assertEqual(event, await self.websocketd_client.recv_msg())

    async def test_internal_user_dont_receive_events_from_other_tenants(self):
        event = {'name': 'foo', 'required_acl': 'event.foo'}

        sentinel = {**event, 'sentinel': True}

        async with self._connect(event, purpose='internal'):
            await self.bus_client.publish(event, tenant_uuid=TENANT2_UUID)
            await self.bus_client.publish(sentinel)
            self.assertEqual(await self.websocketd_client.recv_msg(), sentinel)

    async def test_user_dont_receive_message_from_other_origin_uuid(self):
        event = {'name': 'foo', 'required_acl': 'event.foo'}

        sentinel = {**event, 'sentinel': True}

        async with self._connect(event):
            await self.bus_client.publish(event, origin_uuid='some-other-wazo-uuid')
            await self.bus_client.publish(sentinel)
            self.assertEqual(await self.websocketd_client.recv_msg(), sentinel)

    async def test_admin_dont_receive_message_from_other_origin_uuid(self):
        event = {'name': 'foo', 'required_acl': 'event.foo'}

        sentinel = {**event, 'sentinel': True}

        async with self._connect(event, admin=True):
            await self.bus_client.publish(event, origin_uuid='some-other-wazo-uuid')
            await self.bus_client.publish(sentinel)
            self.assertEqual(await self.websocketd_client.recv_msg(), sentinel)

    async def test_internal_user_dont_receive_message_from_other_origin_uuid(self):
        event = {'name': 'foo', 'required_acl': 'event.foo'}

        sentinel = {**event, 'sentinel': True}

        async with self._connect(event, purpose='internal'):
            await self.bus_client.publish(event, origin_uuid='some-other-wazo-uuid')
            await self.bus_client.publish(sentinel)
            self.assertEqual(await self.websocketd_client.recv_msg(), sentinel)

    async def _prepare(self, skip_start=False, version=1, skip_publish=False):
        await self.bus_client.connect()
        await self.websocketd_client.connect_and_wait_for_init(
            self.token, version=version
        )
        await self.websocketd_client.op_subscribe(self.subscribe_event_name)
        if not skip_start:
            await self.websocketd_client.op_start()
        if not skip_publish:
            await self._publish(self.event)

    async def _publish(self, event):
        await self.bus_client.publish(
            event, user_uuid=self.user_uuid, tenant_uuid=self.tenant_uuid
        )

    @asynccontextmanager
    async def _connect(
        self,
        event: dict[str, Any],
        *,
        version: int = 1,
        user_uuid: UUID = USER1_UUID,
        tenant_uuid: UUID = TENANT1_UUID,
        purpose: str = 'user',
        admin: bool = False,
        client: WebSocketdClient | None = None,
        start: bool = True,
    ) -> AsyncIterator[None]:
        client = client or self.websocketd_client
        token = self.auth_client.make_token(
            user_uuid=user_uuid,
            tenant_uuid=tenant_uuid,
            purpose=purpose,
            acl=['websocketd', event['required_acl']],
            admin=admin,
        )
        await self.bus_client.connect()
        await client.connect_and_wait_for_init(token, version=version)
        await client.op_subscribe(event['name'])
        if start:
            await client.op_start()
        try:
            yield
        finally:
            self.auth_client.revoke_token(token)
            await client.close()

    def _make_client(self) -> WebSocketdClient:
        client = self.asset_cls.make_websocketd(asyncio.get_running_loop())
        self.addAsyncCleanup(client.close)
        return client

    def _ended_sessions(self, user_uuid: UUID) -> int:
        logs = self.asset_cls.service_logs('websocketd')
        return sum(
            'websocket session terminated' in line and f'user={user_uuid}' in line
            for line in logs.splitlines()
        )


@use_asset('base')
class TestBusConnectionLost(IntegrationTest):
    async def test_ws_connection_is_closed_when_bus_connection_is_lost(self):
        with self.auth_client.token() as token:
            await self.websocketd_client.connect_and_wait_for_init(token)
            await self.websocketd_client.op_subscribe('foo')
            async with self.asset_cls.service_stopped('rabbitmq'):
                await self.websocketd_client.wait_for_close(code=1011)


@use_asset('base')
class TestRabbitMQRestart(IntegrationTest):
    async def test_can_connect_after_rabbitmq_restart(self):
        event = {'name': 'foo', 'required_acl': None}

        with self.auth_client.token() as token:
            await self.websocketd_client.connect_and_wait_for_init(token)
            await self.websocketd_client.op_subscribe('foo')
            self.asset_cls.restart_service('rabbitmq')
            await self.websocketd_client.wait_for_close(code=1011)
            await self.websocketd_client.close()
            self.bus_client = self.asset_cls.make_bus()
            await self.bus_client.connect()
            await self.websocketd_client.retry_connect_and_wait_for_init(token)
            await self.websocketd_client.op_subscribe('foo')
            await self.websocketd_client.op_start()
            await self.bus_client.publish(event)

            received_event = await self.websocketd_client.recv_msg()
        self.assertEqual(event, received_event)


@use_asset('base')
class TestClientPing(IntegrationTest):
    async def test_receive_pong_on_client_ping(self):
        with self.auth_client.token() as token:
            await self.websocketd_client.connect_and_wait_for_init(token, version=2)
            await self.websocketd_client.op_ping()

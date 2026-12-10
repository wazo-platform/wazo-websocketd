# Copyright 2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import Awaitable, Callable
from itertools import count
from typing import Any

from aioamqp.envelope import Envelope
from aioamqp.exceptions import ChannelClosed
from aioamqp.properties import Properties

Callback = Callable[['FakeChannel', bytes, Envelope, Properties], Awaitable[None]]
CancellationCallback = Callable[['FakeChannel', str], Awaitable[None]]
Headers = dict[str, Any]


def _matches(arguments: Headers, headers: Headers) -> bool:
    return all(headers.get(key) == value for key, value in arguments.items())


class FakeBroker:
    def __init__(self) -> None:
        self.queues: set[str] = set()
        self.exchange_bindings: list[tuple[str, str, Headers]] = []
        self.queue_bindings: list[tuple[str, str, Headers]] = []
        self.channels: list[FakeChannel] = []
        self._consumers: dict[str, tuple[FakeChannel, Callback]] = {}
        self._failures: Counter[str] = Counter()
        self._errors: dict[str, type[Exception]] = {}
        self._gates: dict[str, asyncio.Event] = {}
        self._tags = count(1)

    async def channel(self) -> FakeChannel:
        channel = FakeChannel(self)
        self.channels.append(channel)
        return channel

    def fail(
        self,
        operation: str,
        times: int = 1,
        error: type[Exception] = ChannelClosed,
    ) -> None:
        self._failures[operation] += times
        self._errors[operation] = error

    def hold(self, operation: str) -> asyncio.Event:
        gate = self._gates[operation] = asyncio.Event()
        return gate

    def bindings(self, queue: str) -> list[Headers]:
        return [args for name, _, args in self.queue_bindings if name == queue]

    def consuming_channel(self, queue: str) -> FakeChannel:
        return self._consumers[queue][0]

    async def cancel_consumer(self, queue: str) -> None:
        channel, _ = self._consumers.pop(queue)
        for callback in channel.cancellation_callbacks:
            await callback(channel, f'ctag-{queue}')

    def queues_like(self, prefix: str) -> list[str]:
        return sorted(queue for queue in self.queues if queue.startswith(prefix))

    async def publish(
        self, exchange: str, event: Headers, *, named: bool = True, **headers: Any
    ) -> None:
        if named:
            headers = {'name': event['name'], **headers}
        if 'required_acl' in event:
            headers['required_acl'] = event['required_acl']
        body = json.dumps(event).encode('utf-8')
        for queue in dict.fromkeys(self._route(exchange, headers)):
            if queue not in self._consumers:
                continue
            channel, callback = self._consumers[queue]
            envelope = Envelope('tag', next(self._tags), exchange, '', False)
            await callback(channel, body, envelope, Properties(headers=headers))

    def _route(self, exchange: str, headers: Headers) -> list[str]:
        queues = [
            queue
            for queue, source, args in self.queue_bindings
            if source == exchange and _matches(args, headers)
        ]
        for destination, source, args in self.exchange_bindings:
            if source == exchange and _matches(args, headers):
                queues.extend(self._route(destination, headers))
        return queues

    def _check(self, channel: FakeChannel, operation: str) -> None:
        if not channel.is_open:
            raise ChannelClosed()
        if self._failures[operation]:
            self._failures[operation] -= 1
            channel.kill()
            raise self._errors[operation](404, f'{operation} failed')

    def _drop_queue(self, queue: str) -> None:
        self.queues.discard(queue)
        self._consumers.pop(queue, None)
        self.queue_bindings = [b for b in self.queue_bindings if b[0] != queue]


class FakeChannel:
    def __init__(self, broker: FakeBroker) -> None:
        self._broker = broker
        self._owned_queues: set[str] = set()
        self.close_event = asyncio.Event()
        self.cancellation_callbacks: list[CancellationCallback] = []

    @property
    def is_open(self) -> bool:
        return not self.close_event.is_set()

    async def exchange(self, name: str, type_: str, **kwargs: Any) -> None:
        self._broker._check(self, 'exchange')

    async def exchange_bind(
        self, destination: str, source: str, routing_key: str, arguments: Headers
    ) -> None:
        self._broker._check(self, 'exchange_bind')
        self._broker.exchange_bindings.append((destination, source, arguments))

    async def queue(self, name: str, **kwargs: Any) -> dict[str, str]:
        self._broker._check(self, 'queue')
        self._broker.queues.add(name)
        self._owned_queues.add(name)
        return {'queue': name}

    async def queue_bind(
        self, queue: str, exchange: str, routing_key: str, arguments: Headers
    ) -> None:
        if gate := self._broker._gates.get('queue_bind'):
            await gate.wait()
        self._broker._check(self, 'queue_bind')
        self._broker.queue_bindings.append((queue, exchange, arguments))

    async def queue_unbind(
        self, queue: str, exchange: str, routing_key: str, arguments: Headers
    ) -> None:
        self._broker._check(self, 'queue_unbind')
        binding = (queue, exchange, arguments)
        if binding in self._broker.queue_bindings:
            self._broker.queue_bindings.remove(binding)

    async def basic_qos(self, **kwargs: Any) -> None:
        self._broker._check(self, 'basic_qos')

    async def basic_consume(
        self, callback: Callback, queue: str, **kwargs: Any
    ) -> dict[str, str]:
        self._broker._check(self, 'basic_consume')
        self._broker._consumers[queue] = (self, callback)
        return {'consumer_tag': f'ctag-{queue}'}

    def add_cancellation_callback(self, callback: CancellationCallback) -> None:
        self.cancellation_callbacks.append(callback)

    async def basic_cancel(self, consumer_tag: str) -> None:
        if gate := self._broker._gates.get('basic_cancel'):
            await gate.wait()
        self._broker._check(self, 'basic_cancel')

    async def basic_client_ack(self, delivery_tag: int, multiple: bool) -> None:
        pass

    async def close(self) -> None:
        self._broker._check(self, 'close')
        self.kill()

    def kill(self) -> None:
        self.close_event.set()
        for queue in self._owned_queues:
            self._broker._drop_queue(queue)

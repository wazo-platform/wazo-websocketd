# Copyright 2016-2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

import json
from unittest.mock import AsyncMock, Mock

import pytest

from ..bus import BusMessage
from ..exception import NoTokenError
from ..protocol import SessionProtocolEncoder
from ..session import Session, _extract_token_id
from .test_bus import _consumer

_CONFIG = {'websocket': {'ping_interval': 30}}


def _make_session(encoder=None):
    return Session(
        _CONFIG,
        Mock(),
        Mock(),
        encoder or Mock(),
        Mock(),
        AsyncMock(),
        '/',
    )


class TestSessionStart:
    @pytest.fixture
    def encoder(self) -> SessionProtocolEncoder:
        return SessionProtocolEncoder()

    async def _start(self, encoder: SessionProtocolEncoder, version: int) -> Session:
        session = _make_session(encoder)
        session._protocol_version = version
        session._consumer = _consumer()
        await session._do_ws_start(Mock())
        return session

    @pytest.mark.parametrize(
        ('version', 'expected'),
        [
            pytest.param(1, {'name': 'foo'}, id='v1'),
            pytest.param(
                2, {'op': 'event', 'code': 0, 'data': {'name': 'foo'}}, id='v2'
            ),
        ],
    )
    async def test_receives_events_encoded_for_its_protocol_version(
        self, encoder, version, expected
    ):
        session = await self._start(encoder, version)
        event = BusMessage('foo', {}, None, {'name': 'foo'}, '{"name": "foo"}')

        assert session._consumer.websocket is not None
        websocket, encode = session._consumer.websocket

        assert websocket is session._ws
        assert json.loads(encode(event)) == expected

    @pytest.mark.parametrize('version', [1, 2])
    async def test_sessions_of_a_protocol_version_share_their_encoding(
        self, encoder, version
    ):
        first = await self._start(encoder, version)
        second = await self._start(encoder, version)

        assert first._consumer.websocket is not None
        assert second._consumer.websocket is not None
        assert first._consumer.websocket[1] == second._consumer.websocket[1]


class TestSessionUserIdentity:
    def test_no_identity_before_authentication(self):
        session = _make_session()

        assert session.user_identity() == (None, None)

    def test_identity_after_authentication(self):
        session = _make_session()
        session._user_uuid = 'user-uuid-1234'
        session._tenant_uuid = 'tenant-uuid-5678'

        assert session.user_identity() == ('user-uuid-1234', 'tenant-uuid-5678')


class TestExtractTokenID:
    def setup_method(self):
        self.path = '/'
        self.websocket = Mock()
        self.websocket.request_headers.raw_items.return_value = []

    def test_token_id_in_path(self):
        self.path = '/?token=abcdef'

        assert _extract_token_id(self.websocket, self.path) == 'abcdef'

    def test_token_id_in_header(self):
        self.websocket.request_headers.raw_items.return_value = [
            ('X-Auth-Token', 'abcdef')
        ]

        assert _extract_token_id(self.websocket, self.path) == 'abcdef'

    def test_token_id_in_header_case_insensitive(self):
        self.websocket.request_headers.raw_items.return_value = [
            ('x-auth-token', 'abcdef')
        ]

        assert _extract_token_id(self.websocket, self.path) == 'abcdef'

    def test_token_id_in_path_and_header_returns_path(self):
        self.path = '/?token=abc'
        self.websocket.request_headers.raw_items.return_value = [
            ('X-Auth-Token', 'def')
        ]

        assert _extract_token_id(self.websocket, self.path) == 'abc'

    def test_no_token_id(self):
        with pytest.raises(NoTokenError):
            _extract_token_id(self.websocket, self.path)

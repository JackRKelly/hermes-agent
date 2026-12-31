"""A native event without a ``message_id`` (Signal, SimpleX) snapshots without a legacy-retry read.

Legacy admission rows always carry a ``request_id``, so none can match a ``None`` id; the lookup
must be skipped, not raise ``ValueError`` for want of a filter.
"""

from types import SimpleNamespace
from unittest.mock import patch

from gateway.config import Platform
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource
from gateway.session_envelope import _snapshot_native


def _runner():
    store = SimpleNamespace(
        _generate_session_key=lambda source: 'agent:main:signal:dm:1',
        lookup_by_session_key=lambda key: SimpleNamespace(session_id='s1'))
    return SimpleNamespace(session_store=store, config=SimpleNamespace(multiplex_profiles=False))


def _snapshot(message_id):
    source = SessionSource(platform=Platform.TELEGRAM, chat_id='1', chat_type='dm', user_id='u')
    event = MessageEvent(text='hello', message_type=MessageType.TEXT, source=source,
                         message_id=message_id)
    with patch('gateway.session_authorities.active_authority', return_value=SimpleNamespace(db=None)), \
         patch('hermes_state_runtime.list_session_admissions_matching', return_value=[]) as lookup:
        payload = _snapshot_native(_runner(), event, {'transport_profile': 'p'},
                                   encoded_source={'is_bot': False})
    return payload, lookup


def test_event_without_message_id_skips_the_legacy_lookup():
    payload, lookup = _snapshot(None)
    assert payload['text'] == 'hello'
    lookup.assert_not_called()


def test_event_with_message_id_still_looks_for_a_legacy_row():
    _, lookup = _snapshot('m1')
    lookup.assert_called_once()

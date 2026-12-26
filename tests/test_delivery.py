"""Exercise delivery boundaries with a fake broker and a real handler."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.consumers import base


def setup_delivery(monkeypatch, *, outcome=None, claimed=True):
    claim = AsyncMock(return_value=claimed)
    release = AsyncMock()
    dispatch = AsyncMock(side_effect=outcome)
    monkeypatch.setattr(base, "_claim_event", claim)
    monkeypatch.setattr(base, "_release_event", release)
    monkeypatch.setattr(base, "_dispatch", dispatch)
    message = SimpleNamespace(
        body=b'{"roadmapId": 1}',
        headers={"eventId": str(uuid4()), "eventType": base._ROADMAP},
        ack=AsyncMock(), reject=AsyncMock(),
    )
    return base._make_handler(None, None, None, None, None, None), message, release, dispatch


def test_cancel_during_dispatch_releases_claim_then_requests_redelivery(monkeypatch):
    handler, message, release, _ = setup_delivery(monkeypatch, outcome=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(handler(message))
    release.assert_awaited_once_with(None, message.headers["eventId"])
    message.reject.assert_awaited_once_with(requeue=True)
    message.ack.assert_not_awaited()


def test_dispatch_failure_releases_claim_and_routes_to_dlq(monkeypatch, caplog):
    handler, message, release, _ = setup_delivery(monkeypatch, outcome=ValueError("private-input"))
    asyncio.run(handler(message))
    release.assert_awaited_once()
    message.reject.assert_awaited_once_with(requeue=False)
    assert "private-input" not in caplog.text


def test_ack_failure_after_dispatch_keeps_claim(monkeypatch):
    handler, message, release, dispatch = setup_delivery(monkeypatch)
    message.ack.side_effect = ConnectionError
    with pytest.raises(ConnectionError):
        asyncio.run(handler(message))
    dispatch.assert_awaited_once()
    release.assert_not_awaited()
    message.reject.assert_not_awaited()


def test_duplicate_is_acknowledged_without_running_worker(monkeypatch):
    handler, message, release, dispatch = setup_delivery(monkeypatch, claimed=False)
    asyncio.run(handler(message))
    message.ack.assert_awaited_once()
    release.assert_not_awaited()
    dispatch.assert_not_awaited()

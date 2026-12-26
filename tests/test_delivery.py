"""Exercise delivery boundaries with a fake broker and a real handler."""
import asyncio
import json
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
        body=b'{"roadmapId":1,"userId":7,"jobCode":"backend","profileVersion":1}',
        routing_key=base._ROADMAP, exchange=base.settings.RABBITMQ_CORE_EXCHANGE,
        headers={"eventId": str(uuid4()), "eventType": base._ROADMAP},
        ack=AsyncMock(), reject=AsyncMock(),
    )
    handler = base._make_handler(None, None, None, None, None, None, expected_type=base._ROADMAP)
    return handler, message, release, dispatch


@pytest.mark.parametrize("change", [
    {"body": b'[]'}, {"body": b'{"private-input":0}'}, {"body": b'{'}, {"body": b'{' * 1500},
    {"body": b'{"roadmapId":1,"userId":false,"jobCode":"b","profileVersion":1}'},
    {"body": b'{"roadmapId":1,"userId":7,"userId":8,"jobCode":"b","profileVersion":1}'},
    {"body": b'{"roadmapId":1,"userId":7,"jobCode":"b","profileVersion":1,"x":NaN}'},
    {"headers": {}}, {"headers": {"eventId": "private-input", "eventType": base._ROADMAP}},
    {"headers": {"eventId": b"\xff", "eventType": base._ROADMAP}},
    {"exchange": "other"}, {"routing_key": base._AI},
])
def test_invalid_delivery_never_reserves_or_dispatches(change, monkeypatch, caplog):
    handler, message, release, dispatch = setup_delivery(monkeypatch)
    vars(message).update(change)
    asyncio.run(handler(message))
    message.reject.assert_awaited_once_with(requeue=False)
    base._claim_event.assert_not_awaited()
    dispatch.assert_not_awaited()
    release.assert_not_awaited()
    message.ack.assert_not_awaited()
    assert "private-input" not in caplog.text


def test_size_limit_applies_before_json(monkeypatch):
    handler, message, _, dispatch = setup_delivery(monkeypatch)
    monkeypatch.setattr(base.settings, "MESSAGE_MAX_BYTES", len(message.body))
    asyncio.run(handler(message))
    message.body += b" "
    asyncio.run(handler(message))
    dispatch.assert_awaited_once()
    base._claim_event.assert_awaited_once()
    message.reject.assert_awaited_once_with(requeue=False)


def test_claim_database_failure_skips_dispatch_and_redacts_error(monkeypatch, caplog):
    handler, message, release, dispatch = setup_delivery(monkeypatch)
    base._claim_event.side_effect = ConnectionError("private-input")
    asyncio.run(handler(message))
    message.reject.assert_awaited_once_with(requeue=False)
    dispatch.assert_not_awaited()
    release.assert_not_awaited()
    assert "private-input" not in caplog.text


def test_core_outbox_types_and_request_binding(monkeypatch):
    _, message, _, _ = setup_delivery(monkeypatch)
    uid = message.headers["eventId"]
    star = dict(requestId=uid, userId=7, questId=5, roadmapId=1,
                star=dict(situation="프로젝트", task="", action="", result=""))
    for event, data in [(base._PROFILE, {"jobCode": "backend"}), (base._AI, star)]:
        message.headers.update(eventType=event.encode(), traceId="line\nbreak")
        message.routing_key = event
        message.body = json.dumps(data, ensure_ascii=False).encode()
        assert base.parse_delivery(message, event) == (uid, event, None, data)
        with pytest.raises(ValueError):
            base.parse_delivery(message, base._ROADMAP)
    message.body = json.dumps(dict(star, requestId=str(uuid4()))).encode()
    with pytest.raises(ValueError):
        base.parse_delivery(message, base._AI)


def test_no_production_consumer_without_dedicated_account_and_database(monkeypatch):
    connect = AsyncMock()
    monkeypatch.setattr(base.aio_pika, "connect_robust", connect)
    monkeypatch.setattr(base.settings, "APP_ENV", "prod")
    monkeypatch.setattr(base.settings, "RABBITMQ_PASSWORD", "test-only")
    for user, db in (("guest", "configured"), ("worker", None)):
        monkeypatch.setattr(base.settings, "RABBITMQ_USER", user)
        monkeypatch.setattr(base.settings, "DATABASE_URL", db)
        with pytest.raises(RuntimeError):
            asyncio.run(base.setup_messaging(None))
    connect.assert_not_awaited()


def test_health_only_and_no_store():
    from fastapi.testclient import TestClient
    from app.main import app

    # Do not start the broker lifespan.
    client = TestClient(app)
    response = client.get("/health")
    assert response.status_code == 200
    assert set(response.json()) == {"status", "app", "env"}
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert client.get("/openapi.json").status_code == 404
    client.close()


def test_oversized_response_is_not_published():
    exchange = AsyncMock()
    publisher = base.AioPikaFanoutPublisher(exchange)
    with pytest.raises(ValueError):
        asyncio.run(publisher.publish({"eventId": str(uuid4()), "eventType": "AiEnhancementCompleted",
                                       "payload": {"resumeDraft": "가" * 350000}}))
    exchange.publish.assert_not_awaited()


def test_large_ai_response_notifies_core_once_with_matching_ids(monkeypatch):
    async def enhance(*args, **kwargs):
        return dict(enhancedStar={}, feedback=[], resumeDraft="가" * 350000)

    monkeypatch.setattr("app.consumers.ai_enhancement.build_star_enhancement", enhance)
    exchange = AsyncMock()
    publisher = base.AioPikaFanoutPublisher(exchange)
    payload = dict(userId=7, questId=5, roadmapId=1, requestId=str(uuid4()))
    result = asyncio.run(base.handle_ai_enhancement(payload, object(), publisher))
    exchange.publish.assert_awaited_once()
    sent = exchange.publish.await_args.args[0]
    data = json.loads(sent.body)
    assert result["payload"] == data and sent.headers["eventId"] == result["eventId"]
    assert all(data[key] == value for key, value in payload.items())
    assert data["status"] == "FAILED" and data["errorCode"] == "AI_RESULT_TOO_LARGE"
    assert data["resumeDraft"] == "" and data["feedback"] == [] and data["enhancedStar"] is None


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

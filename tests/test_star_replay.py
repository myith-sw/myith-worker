"""모델 실행, 결과 발행과 수신 확인의 실패 지점을 따로 검사한다."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from redis.exceptions import RedisError

from app.config.settings import settings
from app.consumers.ai_enhancement import handle_ai_enhancement
from app.messaging.star_replay import StarReplay, TTL


def example():
    payload = dict(requestId=str(uuid4()), userId=3, questId=8, roadmapId=6, skillCode="sql",
                   star=dict(situation="가상 프로젝트", task="자료 조회", action="자료 정리", result="완료"))
    model = SimpleNamespace(complete_json=AsyncMock(return_value={"enhancedStar": payload["star"]}))
    client = SimpleNamespace(get=AsyncMock(return_value=None), set=AsyncMock(), eval=AsyncMock())
    replay = StarReplay(client, Fernet(Fernet.generate_key()))
    return payload, model, replay


def send(payload, model, replay, errors, evidence="자료 정리"):
    publisher = SimpleNamespace(publish=AsyncMock(side_effect=errors))
    reader = AsyncMock(side_effect=evidence) if isinstance(evidence, Exception) else AsyncMock(return_value=evidence)
    result = asyncio.run(handle_ai_enhancement(payload, model, publisher, replay=replay, evidence_reader=reader))
    return result, publisher.publish


def interrupted():
    req, model, replay = example()
    with pytest.raises(ConnectionError):
        send(req, model, replay, [ConnectionError(), ConnectionError()])
    key, token = replay.client.set.await_args.args
    assert replay.client.set.await_args.kwargs == {"ex": TTL}
    assert req["star"]["situation"].encode() not in token
    replay.client.get.return_value = token
    return req, model, replay, key, token


def test_temporary_failure_resends_identical_envelope_without_redis():
    req, model, _ = example()
    result, calls = send(req, model, None, [ConnectionError(), None])
    assert result["payload"]["status"] == "COMPLETED"
    assert calls.await_count == 2 and calls.await_args_list[0] == calls.await_args_list[1]
    model.complete_json.assert_awaited_once()


def test_success_does_not_persist_analysis():
    req, model, replay = example()
    _, calls = send(req, model, replay, [None])
    calls.assert_awaited_once()
    replay.client.set.assert_not_awaited()


def test_replayed_payload_survives_another_failure_without_renewing_ttl():
    req, model, replay, key, token = interrupted()
    with pytest.raises(ConnectionError):
        send(req, model, replay, [ConnectionError(), ConnectionError()])
    replay.client.set.assert_awaited_once()
    replay.client.eval.assert_not_awaited()
    event, _ = send(req, model, replay, [None])
    model.complete_json.assert_awaited_once()
    assert event["payload"]["requestId"] == req["requestId"]
    assert replay.client.eval.await_args.args[2:] == (key, token)


@pytest.mark.parametrize("field", ["userId", "questId", "roadmapId", "requestId", "star", "evidence",
                                   "read_failure", "key", "expired", "invalid"])
def test_old_result_cannot_be_used_after_change(field):
    req, model, replay, key, token = interrupted()
    evidence = "자료 정리"
    if field == "star":
        req = dict(req, star=dict(req["star"], result="별도 정리"))
    elif field == "evidence":
        evidence = "개정된 자료"
    elif field == "read_failure":
        evidence = ConnectionError()
    elif field == "key":
        replay.cipher = Fernet(Fernet.generate_key())
    elif field == "expired":
        replay.client.get.return_value = replay.cipher.encrypt_at_time(replay.cipher.decrypt(token), 1)
    elif field == "invalid":
        replay.client.get.return_value = b"broken"
    else:
        req[field] = str(uuid4()) if field == "requestId" else 10
    send(req, model, replay, [None], evidence)
    assert model.complete_json.await_count == 2
    replay.client.eval.assert_not_awaited()


def test_redis_errors_do_not_hide_broker_errors_or_repeat_success(caplog):
    req, model, replay = example()
    replay.client.get.side_effect = replay.client.set.side_effect = RedisError("synthetic-secret")
    with pytest.raises(ConnectionError):
        send(req, model, replay, [ConnectionError(), ConnectionError()])
    req, model, replay, _, _ = interrupted()
    replay.client.eval.side_effect = RedisError("synthetic-secret")
    result, calls = send(req, model, replay, [None])
    assert result["payload"]["status"] == "COMPLETED"
    calls.assert_awaited_once()
    assert "synthetic-secret" not in caplog.text


def test_failed_enhancement_not_cached_and_invalid_message_not_retried():
    req, _, replay = example()
    with pytest.raises(ConnectionError):
        send(req, None, replay, [ConnectionError(), ConnectionError()])
    replay.client.set.assert_not_awaited()
    with pytest.raises(ValueError):
        send(req, None, replay, [ValueError("invalid message")])


def test_replay_is_opt_in_and_remote_plaintext_transport_is_rejected():
    with patch.multiple(settings, STAR_REPLAY_KEY=None, STAR_REPLAY_REDIS_URL=None):
        assert StarReplay.configured() is None
        settings.STAR_REPLAY_KEY = SecretStr(Fernet.generate_key().decode())
        settings.STAR_REPLAY_REDIS_URL = SecretStr("redis://example.invalid")
        assert StarReplay.configured() is None
        settings.STAR_REPLAY_REDIS_URL = SecretStr("redis://127.0.0.1")
        settings.STAR_REPLAY_KEY = SecretStr("malformed")
        assert StarReplay.configured() is None

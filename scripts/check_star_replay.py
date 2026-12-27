"""격리한 PostgreSQL + Redis에서 STAR 발행 실패 후 재처리를 비교한다."""

import asyncio
import json
import subprocess
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config.settings import settings
from app.consumers import base
from app.messaging.star_replay import StarReplay, TTL
from app.persistence.models import WorkerProcessedEvent
from scripts.check_batch_writes import local_postgres


async def scenario(factory, cache, failures):
    request_id = str(uuid4())
    star = dict(situation="가상 이력서", task="화면 검토", action="요청 처리", result="저장 완료")
    request = dict(requestId=request_id, questId=5, userId=1, roadmapId=3, star=star)
    provider = SimpleNamespace(complete_json=AsyncMock(return_value={"enhancedStar": star}))
    outcomes = [ConnectionError() for _ in range(failures)] + [None]
    publisher = SimpleNamespace(publish=AsyncMock(side_effect=outcomes))
    message = SimpleNamespace(
        body=json.dumps(request).encode(), headers={"eventType": base._AI, "eventId": request_id},
        routing_key=base._AI, exchange=settings.RABBITMQ_CORE_EXCHANGE, ack=AsyncMock(), reject=AsyncMock(),
    )

    async def deliver():
        # 재전달마다 새 소비자와 Redis 연결을 사용한다.
        replay = StarReplay.configured() if cache else None
        assert (replay is not None) == cache
        try:
            handler = base._make_handler(
                factory, provider, publisher, SimpleNamespace(read_evidence=AsyncMock()),
                None, None, expected_type=base._AI, replay=replay,
            )
            await handler(message)
            if cache:
                key = replay.key(request, None)
                if message.ack.await_count:
                    assert not await replay.client.exists(key)
                else:
                    value = await replay.client.get(key)
                    assert value and star["situation"].encode() not in value
                    assert 0 < await replay.client.ttl(key) <= TTL
        finally:
            if replay:
                await replay.client.aclose()

    await deliver()
    if failures == 2:
        message.reject.assert_awaited_once_with(requeue=False)
        message.ack.assert_not_awaited()
        await deliver()
    else:
        message.reject.assert_not_awaited()
    await deliver()  # 성공 후 동일한 이벤트 재수신
    assert message.ack.await_count == 2
    model_calls = provider.complete_json.await_count
    assert model_calls == (2 if failures == 2 and not cache else 1)
    events = [call.args[0] for call in publisher.publish.await_args_list]
    assert len(events) == failures + 1
    assert all(event["payload"]["enhancedStar"] == star for event in events)
    assert len({event["eventId"] for event in events}) == 1
    if cache or failures < 2:
        assert all(event == events[0] for event in events)
    print(f"failures={failures} replay={cache} model={model_calls} publish={len(events)} event_ids=1")


async def check(url, port):
    engine = create_async_engine(url.set(drivername="postgresql+asyncpg"))
    try:
        async with engine.begin() as conn:
            await conn.run_sync(WorkerProcessedEvent.__table__.create)
        factory = async_sessionmaker(engine)
        with patch.multiple(settings, STAR_REPLAY_REDIS_URL=SecretStr(f"redis://127.0.0.1:{port}"),
                            STAR_REPLAY_KEY=SecretStr(Fernet.generate_key().decode())):
            for failures in (0, 1, 2):
                for cache in (False, True):
                    await scenario(factory, cache, failures)
        async with factory() as session:
            assert await session.scalar(select(func.count()).select_from(WorkerProcessedEvent)) == 6
    finally:
        await engine.dispose()


def main():
    if not __debug__:
        raise RuntimeError("검증하려면 -O 없이 실행하세요.")
    container = subprocess.check_output([
        "docker", "run", "--pull=never", "--rm", "--detach", "-p", "127.0.0.1::6379",
        "redis:7-alpine", "redis-server", "--save", "", "--appendonly", "no",
    ], text=True).strip()
    try:
        for _ in range(30):
            ping = subprocess.run(["docker", "exec", container, "redis-cli", "ping"],
                                  capture_output=True, timeout=5)
            if ping.stdout.strip() == b"PONG":
                break
            time.sleep(0.25)
        else:
            raise TimeoutError("임시 Redis 준비 시간 초과")
        address = subprocess.check_output(["docker", "port", container, "6379/tcp"], text=True)
        host, port = address.strip().split(":")
        if host != "127.0.0.1":
            raise RuntimeError("로컬 전용 포트가 필요합니다.")
        with local_postgres() as url:
            asyncio.run(check(url, int(port)))
    finally:
        subprocess.run(["docker", "stop", "--time", "3", container], check=True, stdout=subprocess.DEVNULL)


if __name__ == "__main__":
    main()

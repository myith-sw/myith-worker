"""Run the Core wire contract against a disposable, loopback-only RabbitMQ container."""

import asyncio
import json
import subprocess
import time
from unittest.mock import patch
from uuid import uuid4

import aio_pika

from app.consumers import base


async def verify(port):
    # Ignore personal .env values. This process neither reads a DB nor contacts an API.
    with patch.multiple(base.settings, APP_ENV="local", RABBITMQ_HOST="127.0.0.1",
                        RABBITMQ_PORT=port, RABBITMQ_USER=None, RABBITMQ_PASSWORD=None,
                        DATABASE_URL=None, GOOGLE_APPLICATION_CREDENTIALS=None,
                        GITHUB_TOKEN=None, S3_BUCKET=None), patch.object(
                            base, "get_async_sessionmaker", return_value=None):
        runtime = await base.setup_messaging(None)
        try:
            async with await aio_pika.connect(host="127.0.0.1", port=port) as connection:
                channel = await connection.channel()
                requests = await channel.get_exchange(base.settings.RABBITMQ_CORE_EXCHANGE)
                replies = await channel.declare_queue(exclusive=True)
                await replies.bind(base.settings.RABBITMQ_WORKER_FANOUT)
                dlq = await channel.get_queue(base.settings.RABBITMQ_DLQ)

                async def send(kind, data, event_id):
                    body = json.dumps(data, ensure_ascii=False).encode()
                    headers = {"eventType": kind, "eventId": event_id, "traceId": "local-test"}
                    await requests.publish(aio_pika.Message(body, headers=headers,
                                                            content_type="application/json"), kind)

                async def receive(queue, kind):
                    for _ in range(100):
                        message = await queue.get(fail=False, timeout=2)
                        if message:
                            async with message.process():
                                assert message.headers["eventType"] == kind
                                assert message.headers["traceId"] == "local-test"
                                return json.loads(message.body)
                        await asyncio.sleep(0.05)
                    raise AssertionError(f"missing {kind}")

                await send(base._ROADMAP, dict(roadmapId=3, userId=7, jobCode="backend",
                                               profileVersion=1, experiences=[]), str(uuid4()))
                for step in (25, 60, 90, 100):
                    state = await receive(replies, "RoadmapGenerationProgress")
                    assert state["percent"] == step and state["roadmapId"] == 3
                result = await receive(replies, "CompetencyExtracted")
                assert result == {"roadmapId": 3, "userId": 7, "competencies": []}
                request_id = str(uuid4())
                await send(base._AI, dict(requestId=request_id, questId=5, roadmapId=3, userId=7,
                                          star=dict(situation="테스트", task="", action="", result="")), request_id)
                result = await receive(replies, "AiEnhancementCompleted")
                assert result["requestId"] == request_id and result["status"] == "FAILED"
                assert (result["userId"], result["roadmapId"], result["questId"]) == (7, 3, 5)
                await send(base._ROADMAP, {"roadmapId": 3}, str(uuid4()))
                assert await receive(dlq, base._ROADMAP) == {"roadmapId": 3}
                print("progress=25/60/90/100 fallback=empty enhancement=FAILED invalid=DLQ")
        finally:
            await runtime.close()


def main():
    container = subprocess.check_output([
        "docker", "run", "--pull=never", "--rm", "--detach", "-p", "127.0.0.1::5672",
        "rabbitmq:3-management-alpine",
    ], text=True).strip()
    try:
        deadline = time.monotonic() + 75
        while time.monotonic() < deadline:
            time.sleep(2)
            check = subprocess.run(["docker", "exec", container, "rabbitmq-diagnostics", "-q",
                                    "check_port_connectivity"], timeout=20, capture_output=True)
            if check.returncode == 0:
                break
        else:
            raise TimeoutError("임시 브로커 준비 시간 초과")
        address = subprocess.check_output(["docker", "port", container, "5672/tcp"], text=True)
        if not address.startswith("127.0.0.1:"):
            raise RuntimeError("loopback required")
        asyncio.run(asyncio.wait_for(verify(int(address.split(":")[1])), 45))
    finally:
        subprocess.run(["docker", "stop", "--time", "5", container], check=True,
                       stdout=subprocess.DEVNULL)


if __name__ == "__main__":
    main()

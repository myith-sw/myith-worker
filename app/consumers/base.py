"""RabbitMQ 전송·소비 배선 (D-2, D-6, D-7, PART J).

토폴로지는 Core RabbitConfig.java와 **정확히** 일치해야 한다 — 익스체인지 속성이 한 글자라도
다르면 PRECONDITION_FAILED(406)로 채널이 즉사한다. 작업 큐·DLQ는 Worker가 선언·소유한다
(Core는 작업 큐를 선언하지 않는다). Core→Worker 바인딩 라우팅 키 = eventType 문자열 그대로.

수신 형식은 Core OutboxRelayScheduler에서 정한다.
   eventId·eventType·traceId 는 **AMQP 헤더**, body 는 **payload 자체**(껍데기 없음).
   `json.loads(body)["eventId"]`는 KeyError다 — 반드시 헤더에서 꺼낸다. 필수 헤더가 없으면 DLQ.

멱등(D-6): 수신 eventId를 worker_processed_event에 **INSERT-선점**한다(동시 수신 대비, DB 고유
제약으로만). 위반이면 이미 처리된 것 → ACK 후 skip. **성공 경로는 선점이 남아 중복을 막는다.**

**선점 해제(보상):** dispatch가 던지면(사실상 브로커 발행 실패뿐 — handle_ai_enhancement는
LLM 실패에도 FAILED를 발행하고 정상 반환한다) 선점을 **삭제**하고 DLQ로 보낸다. 그래야 DLQ
재처리 때 다시 시도돼 H-2의 "FAILED 항상 발행"이 발행 실패 경로에서도 지켜진다 — 선점을 남기면
재처리가 중복으로 스킵돼 COMPLETED도 FAILED도 영영 안 나가고 프론트가 무한 폴링한다
(AiEnhancement엔 Core 안전망이 없다). 재발행 eventId가 결정론적이라(W2 C-3) 재시도가 중복
발행돼도 Core가 접는다.
"""

from __future__ import annotations

import asyncio
import logging
import uuid as _uuid

import aio_pika
from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError

from app.competency.document import DocumentSource
from app.competency.github import HttpxGitHubClient
from app.competency.ocr import get_ocr_provider
from app.competency.repository import CompetencyRepository
from app.competency.vision import get_vision_extractor
from app.config.settings import settings
from app.storage.s3 import S3Fetcher
from app.consumers.ai_enhancement import handle_ai_enhancement
from app.consumers.profile_build import handle_profile_build
from app.consumers.roadmap_generation import handle_roadmap_generation
from app.llm.provider import LLMProvider
from app.messaging.incoming import AI as _AI, PROFILE as _PROFILE, ROADMAP as _ROADMAP, parse_delivery
from app.messaging.star_replay import StarReplay
from app.persistence.database import get_async_sessionmaker
from app.persistence.models import WorkerProcessedEvent
from app.publishers.fanout import AioPikaFanoutPublisher

logger = logging.getLogger("myith.consumer.base")

async def _claim_event(session_factory, event_id: str) -> bool:
    """eventId를 선점(INSERT). True=신규(처리 진행), False=중복(이미 처리).

    로컬에서는 DB 없이 실행 가능하다. UUID 형식은 수신 시점에 확인한다.
    """
    if session_factory is None:
        return True
    eid = _uuid.UUID(event_id)
    async with session_factory() as session:
        session.add(WorkerProcessedEvent(event_id=eid))
        try:
            await session.commit()
            return True
        except IntegrityError:
            await session.rollback()
            return False


async def _release_event(session_factory, event_id: str) -> None:
    """선점 해제(보상). dispatch 실패 시 호출 → DLQ 재처리가 다시 시도 가능해진다.
    실패해도 삼킨다(치명적 아님 — 최악의 경우 재처리가 중복으로 스킵될 뿐)."""
    if session_factory is None:
        return
    try:
        eid = _uuid.UUID(str(event_id))
    except ValueError:
        return
    try:
        async with session_factory() as session:
            await session.execute(
                delete(WorkerProcessedEvent).where(WorkerProcessedEvent.event_id == eid)
            )
            await session.commit()
    except Exception:  # noqa: BLE001 — DB 일시 장애 등. 재처리 시 중복 스킵 가능성만 남는다.
        logger.warning("선점 해제 실패(재처리 시 중복으로 스킵될 수 있음): %s", event_id)


async def _safe_reject(message: aio_pika.abc.AbstractIncomingMessage, *, requeue=False) -> None:
    """기본은 DLQ 전송, 작업 취소 시에는 재전달을 요청한다."""
    try:
        await message.reject(requeue=requeue)
    except Exception:  # noqa: BLE001
        logger.warning("reject 실패(채널 상태 확인)")


async def _dispatch(
    event_type, payload, provider, publisher, repo, github_client, doc_source, trace_id, replay=None,
) -> None:
    if event_type == _AI:
        await handle_ai_enhancement(
            payload, provider, publisher, evidence_reader=repo.read_evidence, trace_id=trace_id, replay=replay,
        )
    elif event_type == _ROADMAP:
        await handle_roadmap_generation(
            payload, provider, publisher, repo,
            github_client=github_client, doc_source=doc_source, trace_id=trace_id,
        )
    elif event_type == _PROFILE:
        await handle_profile_build(payload)
    else:
        raise ValueError("unexpected event type")


def _make_handler(
    session_factory, provider: LLMProvider | None, publisher, repo, github_client, doc_source,
    *, expected_type: str, replay=None,
):
    async def on_message(message: aio_pika.abc.AbstractIncomingMessage) -> None:
        # 수동 ack/reject: 성공/중복=ACK, 헤더누락·처리실패=DLQ(reject requeue=False).
        try:
            event_id, event_type, trace_id, payload = parse_delivery(message, expected_type)
        except (ValueError, TypeError, RecursionError):
            logger.warning("수신 형식 또는 경로 불일치 → DLQ")
            await _safe_reject(message)
            return
        try:
            claimed = await _claim_event(session_factory, event_id)
        except asyncio.CancelledError:
            await _safe_reject(message, requeue=True)
            raise
        except Exception as exc:
            logger.error("이벤트 선점 실패 → DLQ error=%s", type(exc).__name__)
            await _safe_reject(message)
            return
        if not claimed:
            logger.info("중복 수신 → ACK+skip: eventId=%s", event_id)
            await message.ack()
            return
        try:
            await _dispatch(
                event_type, payload, provider, publisher, repo, github_client, doc_source, trace_id, replay,
            )
        except asyncio.CancelledError:
            # 종료 중 취소된 메시지가 재전달될 때 미완료 작업을 중복으로 오인하지 않는다.
            await _release_event(session_factory, event_id)
            await _safe_reject(message, requeue=True)
            raise
        except Exception as exc:
            # 보상: 선점 해제 → DLQ 재처리 시 재시도 가능(H-2 FAILED-always 보존).
            logger.error("메시지 처리 실패 → 선점 해제 후 DLQ error=%s", type(exc).__name__)
            await _release_event(session_factory, event_id)
            await _safe_reject(message)
        else:
            # 결과 발행 후 ACK만 실패했다면 완료 기록은 유지한다. 재전달되어도 재생성하지 않는다.
            await message.ack()

    return on_message


class MessagingRuntime:
    """연결 수명 관리. lifespan 종료 시 close()."""

    def __init__(self, connection: aio_pika.abc.AbstractRobustConnection, replay=None) -> None:
        self._connection = connection
        self._replay = replay

    async def close(self) -> None:
        try:
            await self._connection.close()
        finally:
            if self._replay:
                await self._replay.client.aclose()


async def setup_messaging(provider: LLMProvider | None) -> MessagingRuntime:
    """브로커 연결 → 익스체인지·큐·DLQ 선언 → 소비 시작. 연결 핸들을 돌려준다.

    실패는 호출부(main lifespan)가 잡아 비치명적으로 처리한다(O-3) — 여기서 삼키지 않는다.
    """
    if settings.APP_ENV != "local" and (
        not settings.DATABASE_URL or not settings.RABBITMQ_PASSWORD or
        not settings.RABBITMQ_USER or settings.RABBITMQ_USER.casefold() == "guest"
    ):
        raise RuntimeError("메시지 처리에 필요한 DB 또는 전용 브로커 계정 설정이 없습니다.")
    connection = await aio_pika.connect_robust(
        host=settings.RABBITMQ_HOST,
        port=settings.RABBITMQ_PORT,
        login=settings.RABBITMQ_USER or "guest",
        password=settings.RABBITMQ_PASSWORD or "guest",
    )
    replay = None
    try:
        replay = StarReplay.configured()
        channel = await connection.channel()
        await channel.set_qos(prefetch_count=settings.RABBITMQ_PREFETCH)  # 백프레셔 (PART J)

        # 익스체인지 — 속성은 Core와 반드시 일치(불일치=406). durable=True, auto_delete=False.
        core_events = await channel.declare_exchange(
            settings.RABBITMQ_CORE_EXCHANGE, aio_pika.ExchangeType.TOPIC, durable=True
        )
        worker_fanout = await channel.declare_exchange(
            settings.RABBITMQ_WORKER_FANOUT, aio_pika.ExchangeType.FANOUT, durable=True
        )

        # DLQ — Worker 소유. 작업 큐는 기본 익스체인지("")로 DLQ에 dead-letter한다.
        await channel.declare_queue(settings.RABBITMQ_DLQ, durable=True)
        dlq_args = {
            "x-dead-letter-exchange": "",
            "x-dead-letter-routing-key": settings.RABBITMQ_DLQ,
        }

        session_factory = get_async_sessionmaker()
        publisher = AioPikaFanoutPublisher(worker_fanout)
        repo = CompetencyRepository(session_factory)
        github_client = HttpxGitHubClient(token=settings.GITHUB_TOKEN)  # 토큰 없어도 동작(60/h)
        # G-4 문서: OCR 자격증명 없으면 ocr=None(2단계 스킵), Vision은 LLM 공급자 유무 따라감.
        doc_source = DocumentSource(
            S3Fetcher(), ocr=get_ocr_provider(), vision=get_vision_extractor(provider)
        )
        def handler_for(event_type):
            return _make_handler(session_factory, provider, publisher, repo, github_client, doc_source,
                                 expected_type=event_type, replay=replay)

        # AI 보완 (실 핸들러) — 우선순위 1
        ai_queue = await channel.declare_queue(
            settings.RABBITMQ_QUEUE_AI_ENHANCEMENT, durable=True, arguments=dlq_args
        )
        await ai_queue.bind(core_events, routing_key=_AI)
        await ai_queue.consume(handler_for(_AI))

        # 로드맵 생성 = G 교차검증 (실 핸들러) — 우선순위 2. 이 큐 바인딩이 있어야 경로가 열린다.
        roadmap_queue = await channel.declare_queue(
            settings.RABBITMQ_QUEUE_ROADMAP, durable=True, arguments=dlq_args
        )
        await roadmap_queue.bind(core_events, routing_key=_ROADMAP)
        await roadmap_queue.consume(handler_for(_ROADMAP))

        # 프로필 빌드 (ACK+로그) — 큐 적체 방지 + 관측
        pb_queue = await channel.declare_queue(
            settings.RABBITMQ_QUEUE_PROFILE_BUILD, durable=True, arguments=dlq_args
        )
        await pb_queue.bind(core_events, routing_key=_PROFILE)
        await pb_queue.consume(handler_for(_PROFILE))
    except Exception:
        # 선언 실패(406 등) 시 연결을 닫는다 — 안 그러면 main이 핸들을 못 받아(runtime=None)
        # RobustConnection의 백그라운드 태스크·소켓이 프로세스 내내 누수된다.
        await MessagingRuntime(connection, replay).close()
        raise

    logger.info(
        "메시징 소비 시작: %s, %s, %s → fanout=%s (provider=%s)",
        settings.RABBITMQ_QUEUE_AI_ENHANCEMENT,
        settings.RABBITMQ_QUEUE_ROADMAP,
        settings.RABBITMQ_QUEUE_PROFILE_BUILD,
        settings.RABBITMQ_WORKER_FANOUT,
        "on" if provider is not None else "off(폴백)",
    )
    return MessagingRuntime(connection, replay)

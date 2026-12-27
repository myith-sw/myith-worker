"""Validate the Core outbox contract before reserving an event or starting work."""

import json
import re
from uuid import UUID

from app.config.settings import settings

AI = "AiEnhancementRequested"
PROFILE = "JobProfileBuildRequested"
ROADMAP = "RoadmapGenerationRequested"


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate field")
        result[key] = value
    return result


def _header(headers, name):
    value = headers.get(name)
    if isinstance(value, bytes):
        return value.decode("ascii")
    return value if isinstance(value, str) else ""


def _positive_id(value):
    return type(value) is int and 0 < value < 2**63


def _check_fields(payload, event_id, event_type):
    if not isinstance(payload, dict):
        raise ValueError("object required")
    if event_type in (ROADMAP, PROFILE):
        job = payload.get("jobCode")
        if not isinstance(job, str) or not job.strip() or len(job) > 128:
            raise ValueError("job required")
    if event_type == PROFILE:
        return
    if not all(_positive_id(payload.get(key)) for key in ("roadmapId", "userId")):
        raise ValueError("invalid subject")
    if event_type == AI:
        if payload.get("requestId") != event_id or not _positive_id(payload.get("questId")):
            raise ValueError("request mismatch")
        star = payload.get("star")
        if not isinstance(star, dict) or not all(
            isinstance(star.get(key), str) for key in ("situation", "task", "action", "result")
        ):
            raise ValueError("invalid STAR")
    elif event_type == ROADMAP:
        if not _positive_id(payload.get("profileVersion")):
            raise ValueError("invalid profile version")
        experiences = payload.get("experiences", [])
        if not isinstance(experiences, list) or not all(isinstance(e, dict) for e in experiences):
            raise ValueError("invalid experiences")
        if payload.get("narrative") is not None and not isinstance(payload["narrative"], dict):
            raise ValueError("invalid narrative")


def _reject_constant(_value):
    raise ValueError("invalid JSON constant")


def parse_delivery(message, expected_type):
    headers = message.headers or {}
    event_id = _header(headers, "eventId")
    event_type = _header(headers, "eventType")
    if (event_type not in (AI, ROADMAP, PROFILE) or event_type != expected_type
            or event_type != message.routing_key or message.exchange != settings.RABBITMQ_CORE_EXCHANGE):
        raise ValueError("unexpected route")
    if len(event_id) != 36 or str(UUID(event_id)) != event_id:
        raise ValueError("invalid event id")
    if not 0 < len(message.body) <= settings.MESSAGE_MAX_BYTES:
        raise ValueError("invalid size")
    payload = json.loads(message.body.decode("utf-8"), object_pairs_hook=_unique_object,
                         parse_constant=_reject_constant)
    _check_fields(payload, event_id, event_type)
    trace = _header(headers, "traceId")
    trace = trace if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", trace) else None
    return event_id, event_type, trace, payload

"""STAR 보완 결과의 전달만 실패한 경우를 위한 짧은 재처리 기록."""

import asyncio
import hashlib
import json
import logging
from urllib.parse import urlsplit

from cryptography.fernet import Fernet, InvalidToken
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.config.settings import settings

logger = logging.getLogger("myith.star.replay")
TTL = 600
MAX_BYTES = 128 * 1024
_REMOVE = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""


class StarReplay:
    def __init__(self, client: Redis, cipher: Fernet):
        self.client = client
        self.cipher = cipher

    @classmethod
    def configured(cls):
        if not settings.STAR_REPLAY_REDIS_URL or not settings.STAR_REPLAY_KEY:
            return None
        try:
            url = settings.STAR_REPLAY_REDIS_URL.get_secret_value()
            parts = urlsplit(url)
            if parts.scheme != "rediss" and not (
                parts.scheme == "redis" and parts.hostname in ("127.0.0.1", "::1", "localhost")
            ):
                raise ValueError
            cipher = Fernet(settings.STAR_REPLAY_KEY.get_secret_value().encode("ascii"))
            return cls(Redis.from_url(url, socket_timeout=0.5, socket_connect_timeout=0.5), cipher)
        except (ValueError, RedisError):
            logger.warning("STAR 재처리 설정 오류로 외부 저장을 생략합니다.")
            return None

    def key(self, request, evidence):
        # 요청 번호, 사용자, 퀘스트, 원문과 모델 입력을 모두 대조한다.
        data = json.dumps([request, evidence, settings.llm_model_light, settings.STAR_FABRICATION_CHECK],
                          sort_keys=True,
                          ensure_ascii=False, separators=(",", ":"))
        return "worker:star:v1:" + hashlib.sha256(data.encode()).hexdigest()

    async def load(self, key):
        try:
            raw = await asyncio.wait_for(self.client.get(key), 0.8)
            if not raw or len(raw) > 2 * MAX_BYTES:
                return None
            record = json.loads(self.cipher.decrypt(raw, ttl=TTL))
            if record["key"] == key and record["event"]["payload"]["status"] == "COMPLETED":
                return record["event"], raw
        except (RedisError, OSError, InvalidToken, ValueError, TypeError, KeyError):
            logger.warning("STAR 재처리 기록을 사용할 수 없어 새로 생성합니다.")
        return None

    async def remember(self, key, event):
        if event["payload"]["status"] != "COMPLETED" or not event["payload"].get("enhancedStar"):
            return
        try:
            data = json.dumps({"key": key, "event": event}, ensure_ascii=False, allow_nan=False).encode()
            if len(data) <= MAX_BYTES:
                await asyncio.wait_for(self.client.set(key, self.cipher.encrypt(data), ex=TTL), 0.8)
        except (RedisError, OSError, ValueError, TypeError):
            logger.warning("STAR 전달 실패 기록을 건너뜁니다.")

    async def forget(self, key, raw):
        try:
            await asyncio.wait_for(self.client.eval(_REMOVE, 1, key, raw), 0.8)
        except (RedisError, OSError):
            # 이미 전달된 메시지를 정리 실패 때문에 다시 보내지 않는다.
            logger.warning("STAR 재처리 기록의 만료 정리를 기다립니다.")

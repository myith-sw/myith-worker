"""Compare the same collector with one and two slots. No external I/O."""
import asyncio
from statistics import median
from time import perf_counter
from unittest.mock import patch

from app.config.settings import settings
from app.consumers.roadmap_generation import _collect_sources


class FakeSources:
    async def fetch_repo_evidence(self, url):
        await asyncio.sleep(0.04)
        return url.rsplit("/", 1)[1]

    async def fetch_and_parse(self, key):
        await asyncio.sleep(0.04)
        return key.rsplit("/", 1)[1].removesuffix(".pdf")


async def measure():
    payload = {"userId": 7, "experiences": [
        {"repoUrl": f"https://github.com/example/repo{i}",
         "fileKey": f"uploads/7/01234567-89ab-4def-8123-0123456789ab/file{i}.pdf"} for i in range(3)
    ]}
    expected = [f"{kind}{i}" for i in range(3) for kind in ("repo", "file")]
    sources = FakeSources()
    timings = {1: [], 2: []}
    for _ in range(9):
        for slots in timings:
            with patch.multiple(settings, MAX_EXPERIENCES=3, EVIDENCE_CONCURRENCY=slots,
                                EVIDENCE_TIMEOUT_SECONDS=5):
                start = perf_counter()
                parts = await _collect_sources(payload, sources, sources)
                elapsed = (perf_counter() - start) * 1000
                if parts != expected:
                    raise AssertionError("근거 개수 또는 순서 불일치")
                timings[slots].append(elapsed)
    for slots, samples in timings.items():
        print(f"slots={slots} runs={len(samples)} sources={len(expected)} median_ms={median(samples):.1f}")


if __name__ == "__main__":
    asyncio.run(measure())

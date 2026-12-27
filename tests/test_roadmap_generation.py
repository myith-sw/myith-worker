"""G-2 로드맵 생성 컨슈머 오케스트레이션 테스트. LLM·DB·브로커 없이 주입식 검증."""

import asyncio

from app.consumers.roadmap_generation import (
    COMPETENCY_EXTRACTED,
    ROADMAP_PROGRESS,
    _collect_sources,
    _gather_content,
    handle_roadmap_generation,
)

def upload(name):
    return f"uploads/7/01234567-89ab-4def-8123-0123456789ab/{name}.pdf"


PAYLOAD = {
    "roadmapId": 42,
    "userId": 7,
    "jobCode": "backend",
    "profileVersion": 1,
    "narrative": {"strength": "React로 대시보드를 구현", "difficulty": "배포가 어려웠다"},
    "experiences": [{"content": "Docker로 배포까지 진행했다", "repoUrl": "http://x", "fileKey": upload("k")}],
}
SKILLS = [{"skillCode": "react", "skillName": "React"}, {"skillCode": "docker", "skillName": "Docker"}]
GOOD_RESP = {
    "competencies": [
        {"skillCode": "react", "evidence": "React로 대시보드를 구현", "confidence": 0.9, "mastery": 0.7}
    ]
}


class FakeProvider:
    def __init__(self, response):
        self._response = response

    async def complete_json(self, *, prompt, schema, model, max_tokens, system=None, effort=None, thinking_disabled=False):
        return self._response


class FakeRepo:
    def __init__(self, skills, log, templates=None):
        self._skills, self._log = skills, log
        self._templates = templates or {}
        self.written = None
        self.guidance_written = None

    async def load_skills(self, job_code, version):
        return self._skills

    async def write_competencies(self, roadmap_id, competencies):
        self._log.append(("write", roadmap_id))
        self.written = competencies

    async def load_guidance_templates(self, job_code, version):
        return self._templates

    async def write_guidance(self, roadmap_id, rows):
        self._log.append(("write_guid", roadmap_id))
        self.guidance_written = rows


class FakePublisher:
    def __init__(self, log):
        self._log = log
        self.published = []

    async def publish(self, envelope):
        self._log.append(("publish", envelope["eventType"]))
        self.published.append(envelope)


def _run(coro):
    return asyncio.run(coro)


def _progress(pub):
    return [e["payload"]["percent"] for e in pub.published if e["eventType"] == ROADMAP_PROGRESS]


def _extracted(pub):
    return [e for e in pub.published if e["eventType"] == COMPETENCY_EXTRACTED]


# ── 서술형만 수집 (repoUrl/fileKey 무시) ─────────────────────────────────


def test_gather_content_narrative_and_experiences_only():
    c = _gather_content(PAYLOAD)
    assert "React로 대시보드를 구현" in c and "Docker로 배포까지 진행했다" in c
    assert "http://x" not in c and "fileKey" not in c  # G-3/G-4 이후


# ── 🔴 D-5: DB 쓰기가 CompetencyExtracted 발행보다 먼저 ──────────────────


def test_db_write_before_competency_extracted():
    log = []
    repo = FakeRepo(SKILLS, log)
    pub = FakePublisher(log)
    _run(handle_roadmap_generation(PAYLOAD, FakeProvider(GOOD_RESP), pub, repo, trace_id="t"))
    write_i = next(i for i, e in enumerate(log) if e[0] == "write")
    comp_i = next(i for i, e in enumerate(log) if e == ("publish", COMPETENCY_EXTRACTED))
    assert write_i < comp_i


# ── 빈 배열도 발행 (D-3), 진행률 규약, W3 4필드 ──────────────────────────


def test_empty_competencies_still_publishes_extracted():
    pub = FakePublisher([])
    repo = FakeRepo(SKILLS, [])
    _run(handle_roadmap_generation(PAYLOAD, None, pub, repo))  # provider None → []
    ce = _extracted(pub)
    assert len(ce) == 1 and ce[0]["payload"]["competencies"] == []


def test_progress_sequence_25_60_90_100():
    pub = FakePublisher([])
    repo = FakeRepo(SKILLS, [])
    _run(handle_roadmap_generation(PAYLOAD, None, pub, repo))
    assert _progress(pub) == [25, 60, 90, 100]


def test_competency_element_exactly_four_fields():
    pub = FakePublisher([])
    repo = FakeRepo(SKILLS, [])
    _run(handle_roadmap_generation(PAYLOAD, FakeProvider(GOOD_RESP), pub, repo))
    el = _extracted(pub)[0]["payload"]["competencies"][0]
    assert set(el.keys()) == {"skillCode", "mastery", "confidence", "evidence"}  # W3


def test_extracted_payload_has_user_and_roadmap_ids():
    pub = FakePublisher([])
    repo = FakeRepo(SKILLS, [])
    _run(handle_roadmap_generation(PAYLOAD, FakeProvider(GOOD_RESP), pub, repo))
    p = _extracted(pub)[0]["payload"]
    assert p["roadmapId"] == 42 and p["userId"] == 7


def test_no_profile_skills_falls_back_to_empty():
    # 프로필 없음(load_skills []) → 추출 불가 → 빈 배열 발행(폴백)
    pub = FakePublisher([])
    repo = FakeRepo([], [])
    _run(handle_roadmap_generation(PAYLOAD, FakeProvider(GOOD_RESP), pub, repo))
    assert _extracted(pub)[0]["payload"]["competencies"] == []


# ── G-3: GitHub 저장소 요약이 같은 analyzer로 흘러가는지 ────────────────────


class FakeGitHub:
    def __init__(self, mapping):
        self._mapping = mapping
        self.calls = []

    async def fetch_repo_evidence(self, repo_url):
        self.calls.append(repo_url)
        return self._mapping.get(repo_url)


def test_collect_sources_appends_repo_and_dedups():
    payload = {
        "narrative": {"strength": "서술 강점", "difficulty": ""},
        "experiences": [
            {"content": "직접 만든 것", "repoUrl": "https://github.com/o/r1"},
            {"repoUrl": "https://github.com/o/r1"},  # 중복 → 1회만
            {"repoUrl": "https://github.com/o/r2"},  # None 반환 → 빠짐
        ],
    }
    gh = FakeGitHub({"https://github.com/o/r1": "[GitHub o/r1] React 구현", "https://github.com/o/r2": None})
    content = _run(_collect_sources(payload, gh))
    assert "서술 강점" in content and "직접 만든 것" in content
    assert "[GitHub o/r1] React 구현" in content
    assert gh.calls == ["https://github.com/o/r1", "https://github.com/o/r2"]  # r1 dedup


def test_collect_sources_none_client_is_narrative_only():
    content = _run(_collect_sources(PAYLOAD, None))
    assert "http://x" not in content  # repoUrl 무시(클라이언트 없음)
    assert "React로 대시보드를 구현" in content


def test_collect_sources_non_string_repourl_skips_without_crash():
    # 계약 위반(repoUrl이 리스트) → unhashable로 죽지 않고 스킵(C-3)
    payload = {"narrative": {"strength": "강점"}, "experiences": [{"repoUrl": ["x"]}, {"repoUrl": None}]}
    gh = FakeGitHub({})
    content = _run(_collect_sources(payload, gh))
    assert "강점" in content and gh.calls == []  # 비문자열은 fetch도 안 부름


# ── G-4: 업로드 문서(fileKey)가 같은 analyzer로 흘러가는지 ──────────────────


class FakeDoc:
    def __init__(self, mapping):
        self._mapping = mapping
        self.calls = []

    async def fetch_and_parse(self, file_key):
        self.calls.append(file_key)
        return self._mapping.get(file_key, "")


def test_collect_sources_appends_document_and_dedups():
    payload = {
        "userId": 7,
        "narrative": {"strength": "강점"},
        "experiences": [{"fileKey": upload(x)} for x in ("f1", "f1", "f2")],
    }
    ds = FakeDoc({upload("f1"): "[업로드 문서] PDF 근거", upload("f2"): ""})
    content = _run(_collect_sources(payload, None, ds))
    assert "[업로드 문서] PDF 근거" in content and ds.calls == [upload("f1"), upload("f2")]


def test_only_owner_document_is_requested_and_text_survives():
    name = upload("소개서 (1)")
    for key in (name.replace("/7/", "/8/"), name.replace("/7/", "/"), name.replace(".pdf", ".zip"),
                upload("a/b"), upload("a..b"), upload("a%b"), upload("a" * 147),
                name.replace("-4def", "-3def"), name + " ", upload(" 문서")):
        ds = FakeDoc({key: "제외"})
        payload = {"userId": 7, "experiences": [{"content": "설명", "fileKey": key}]}
        assert _run(_collect_sources(payload, None, ds)) == ["설명"]
        assert not ds.calls
    for extension in ("PNG", "jpeg", "pdf", "JPG"):
        key = name[:-3] + extension
        ds = FakeDoc({key: "문서"})
        assert _run(_collect_sources({"userId": 7, "experiences": [{"fileKey": key}]}, None, ds)) == ["문서"]


# ── H-1: 층2 guidance 쓰기가 competency 쓰기 뒤·발행 전(D-5) ──────────────


def test_guidance_write_between_competency_and_publish():
    log = []
    templates = {"react": {"none": "n", "aware": "a", "experienced": "e", "proficient": "p"}}
    repo = FakeRepo(SKILLS, log, templates=templates)
    _run(handle_roadmap_generation(PAYLOAD, FakeProvider(GOOD_RESP), FakePublisher(log), repo))
    comp_i = next(i for i, e in enumerate(log) if e[0] == "write")
    guid_i = next(i for i, e in enumerate(log) if e[0] == "write_guid")
    pub_i = next(i for i, e in enumerate(log) if e == ("publish", COMPETENCY_EXTRACTED))
    assert comp_i < guid_i < pub_i  # user_competency → user_quest_guidance → 발행


def test_collect_sources_caps_experiences(monkeypatch):
    # 🔴 파일 다수 → Vision 비용 폭발 방지. MAX_EXPERIENCES개만 처리(리뷰 medium 수정)
    from app.config.settings import settings

    monkeypatch.setattr(settings, "MAX_EXPERIENCES", 2)
    payload = {"userId": 7, "experiences": [{"fileKey": upload(f"f{i}")} for i in range(10)]}
    ds = FakeDoc({upload(f"f{i}"): f"doc{i}" for i in range(10)})
    _run(_collect_sources(payload, None, ds))
    assert ds.calls == [upload("f0"), upload("f1")]


def test_collect_parallel_in_input_order_with_one_document(monkeypatch):
    from app.config.settings import settings

    monkeypatch.setattr(settings, "EVIDENCE_CONCURRENCY", 2)

    async def scenario():
        first_document = asyncio.Event()
        active = documents = peak = peak_documents = 0
        calls = []

        class Sources:
            async def fetch_repo_evidence(self, url):
                nonlocal active, peak
                calls.append(url)
                active += 1
                peak = max(active, peak)
                await first_document.wait()
                active -= 1
                return "저장소"

            async def fetch_and_parse(self, key):
                nonlocal active, documents, peak, peak_documents
                active += 1
                documents += 1
                peak = max(peak, active)
                peak_documents = max(peak_documents, documents)
                await asyncio.sleep(0)
                first_document.set()
                active -= 1
                documents -= 1
                return key

        payload = {"userId": 7, "experiences": [
            {"repoUrl": "https://github.com/Org/App", "fileKey": upload("문서1")},
            {"repoUrl": "https://github.com/org/app.git", "fileKey": upload("문서2")},
            {"repoUrl": "https://github.com/org/app/tree/main", "fileKey": upload("문서1")},
        ]}
        parts = await asyncio.wait_for(_collect_sources(payload, Sources(), Sources()), 2)
        assert parts == ["저장소", upload("문서1"), upload("문서2")]
        assert calls == ["https://github.com/Org/App"]
        assert peak == 2 and peak_documents == 1

    _run(scenario())


def test_timeout_keeps_fast_sources_and_cleans_up(monkeypatch, caplog):
    from app.config.settings import settings

    monkeypatch.setattr(settings, "EVIDENCE_TIMEOUT_SECONDS", 0.05)
    closed = []

    class Doc:
        async def fetch_and_parse(self, key):
            if key == upload("broken"):
                raise ValueError("private-file-name")
            try:
                await asyncio.Event().wait()
            finally:
                closed.append(key)

    url = "https://github.com/o/r"
    payload = {"userId": 7, "experiences": [
        {"content": "서술형", "fileKey": upload("broken")},
        {"repoUrl": url, "fileKey": upload("slow")},
        {"fileKey": upload("queued")},
    ]}
    assert _run(_collect_sources(payload, FakeGitHub({url: "코드"}), Doc())) == ["서술형", "코드"]
    assert closed == [upload("slow")]
    assert "private-file-name" not in caplog.text


def test_cancelled_document_keeps_other_sources_and_publishes_once():
    class CancelledDocument:
        async def fetch_and_parse(self, key):
            raise asyncio.CancelledError

    url = "https://github.com/o/r"
    payload = {"experiences": [{"repoUrl": url, "fileKey": upload("k")}], "roadmapId": 42, "userId": 7}
    pub = FakePublisher([])
    _run(handle_roadmap_generation(
        payload, FakeProvider(GOOD_RESP), pub, FakeRepo(SKILLS, []),
        github_client=FakeGitHub({url: "React로 대시보드를 구현"}), doc_source=CancelledDocument()
    ))
    assert len(_extracted(pub)) == 1
    assert _extracted(pub)[0]["payload"]["competencies"] == GOOD_RESP["competencies"]


def test_parent_cancellation_does_not_publish_or_write():
    import pytest

    async def scenario():
        started = asyncio.Event()
        closed = asyncio.Event()
        log = []

        class Doc:
            async def fetch_and_parse(self, key):
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    closed.set()

        task = asyncio.create_task(handle_roadmap_generation(
            PAYLOAD, FakeProvider(GOOD_RESP), FakePublisher(log), FakeRepo(SKILLS, log), doc_source=Doc()
        ))
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert closed.is_set()
        assert log == [("publish", ROADMAP_PROGRESS)]

    _run(scenario())


def test_fallback_skips_github_document_and_template_lookup():
    class Repo(FakeRepo):
        async def load_guidance_templates(self, job_code, version):
            raise AssertionError("결과 없이는 템플릿 조회 불필요")

    for skills, provider in ((SKILLS, None), ([], FakeProvider(GOOD_RESP))):
        gh, ds, pub = FakeGitHub({}), FakeDoc({}), FakePublisher([])
        payload = {**PAYLOAD, "experiences": [{"fileKey": upload("k"), "repoUrl": "https://github.com/o/r"}]}
        result = _run(handle_roadmap_generation(
            payload, provider, pub, Repo(skills, []), github_client=gh, doc_source=ds
        ))
        assert gh.calls == ds.calls == []
        assert _progress(pub) == [25, 60, 90, 100]
        assert result["payload"]["competencies"] == []

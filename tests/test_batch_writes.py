"""Offline regression checks for bulk inserts and partial updates."""
import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from app.competency.repository import CompetencyRepository
from app.ncs.certification_loader import load_certifications
from app.ncs.skill_map_loader import load_seed, load_skill_map
from app.ncs.source import SeedNcsSource
from app.ncs.standard_loader import load_units
from app.persistence.models import NcsUnit, UserCompetency
from app.persistence.upsert import BATCH_SIZE, upserts


def test_ncs_statement_count_grows_by_batch():
    source = SeedNcsSource()
    for loader, data in [(load_units, source), (load_certifications, source), (load_skill_map, load_seed())]:
        session = MagicMock()
        rows = loader(session, data)
        assert rows > 0
        assert session.execute.call_count == (rows + BATCH_SIZE - 1) // BATCH_SIZE


def test_noop_and_chunk_limit():
    assert list(upserts(NcsUnit, [])) == []
    units = [dict(code=str(i), name="단위", level=3) for i in range(BATCH_SIZE + 1)]
    assert len(list(upserts(NcsUnit, units))) == 2


def test_last_write_wins_and_omitted_skills_survive(monkeypatch):
    monkeypatch.setattr("app.persistence.upsert.insert", insert)
    engine = create_engine("sqlite://")
    UserCompetency.__table__.create(engine)

    def entry(code, evidence, roadmap=10):
        return dict(roadmap_id=roadmap, skill_code=code, evidence=evidence, mastery=0.1, confidence=0.8)

    with Session(engine) as session:
        for statement in upserts(UserCompetency, [entry("a", "first"), entry("b", "stay"), entry("a", "other", 11)]):
            session.execute(statement)
        session.commit()
        before = session.get(UserCompetency, (10, "a")).created_at
        for statement in upserts(UserCompetency, [entry("a", "second"), entry("a", "last")]):
            session.execute(statement)
        session.commit()
        assert session.get(UserCompetency, (10, "a")).created_at == before
        assert sorted(session.scalars(select(UserCompetency.evidence))) == ["last", "other", "stay"]
    engine.dispose()


@pytest.mark.parametrize("method", ["write_competencies", "write_guidance"])
def test_runtime_writes_are_batched_without_changing_commit_boundary(method):
    session = AsyncMock()
    session.__aenter__.return_value = session
    repository = CompetencyRepository(lambda: session)
    rows = [dict(skillCode=str(i), evidence="test", mastery=.5, confidence=.8,
                 guidance="guide", tier="aware") for i in range(25)]
    write = getattr(repository, method)
    asyncio.run(write(1, []))
    session.execute.assert_not_awaited()
    asyncio.run(write(1, rows))
    session.execute.assert_awaited_once()
    session.commit.assert_awaited_once()

"""Verify both SQLAlchemy drivers with a private, socket-only PostgreSQL instance."""
import asyncio
from contextlib import contextmanager
from pathlib import Path
from subprocess import DEVNULL, run
from tempfile import TemporaryDirectory

from sqlalchemy import URL, create_engine, event, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from app.competency.repository import CompetencyRepository
from app.ncs.certification_loader import load_certifications
from app.ncs.skill_map_loader import load_seed, load_skill_map
from app.ncs.source import SeedNcsSource
from app.ncs.standard_loader import load_units
from app.persistence.models import NcsCertification, NcsUnit, SkillNcsMap, UserCompetency, UserQuestGuidance


@contextmanager
def local_postgres():
    # DATABASE_URL 및 기존 데이터 디렉터리를 참조하지 않는다.
    with TemporaryDirectory(prefix="myith-", dir="/tmp") as folder:
        data = str(Path(folder) / "db")
        run(["initdb", "-D", data, "-U", "review", "--no-locale", "--encoding=UTF8",
             "--auth-host=scram-sha-256", "--auth-local=trust"], check=True, stdout=DEVNULL)
        ctl = ["pg_ctl", "-D", data, "-w"]
        run([*ctl, "-l", str(Path(folder) / "pg.log"), "-o",
             f"-k {folder} -p 5432 -c listen_addresses=''", "start"], check=True)
        try:
            yield URL.create("postgresql+psycopg2", username="review", database="postgres",
                             query={"host": folder, "port": "5432"})
        finally:
            run([*ctl, "-m", "fast", "stop"], check=True)


def count_inserts(engine):
    calls = []

    @event.listens_for(engine, "before_cursor_execute")
    def observe(connection, cursor, statement, parameters, context, executemany):
        if context.isinsert:
            calls.append(1)

    return calls


def check_seeds(url):
    engine = create_engine(url)
    try:
        for model in (NcsUnit, NcsCertification, SkillNcsMap, UserCompetency, UserQuestGuidance):
            model.__table__.create(engine)
        calls = count_inserts(engine)
        source = SeedNcsSource()
        with Session(engine) as session:
            for attempt in range(2):
                calls.clear()
                counts = (load_units(session, source), load_certifications(session, source),
                          load_skill_map(session, load_seed()))
                session.commit()
                stored = tuple(session.scalar(select(func.count()).select_from(model))
                               for model in (NcsUnit, NcsCertification, SkillNcsMap))
                if counts != stored:
                    raise AssertionError((counts, stored))
                print(f"seed pass={attempt+1} rows={stored} inserts={len(calls)}")
    finally:
        engine.dispose()


async def check_results(url):
    engine = create_async_engine(url.set(drivername="postgresql+asyncpg"))
    try:
        sessions = async_sessionmaker(engine)
        calls = count_inserts(engine.sync_engine)
        repository = CompetencyRepository(sessions)
        rows = [dict(skillCode=str(i), evidence="처음", mastery=.5, confidence=.8,
                     guidance="안내", tier="aware") for i in range(25)]
        await repository.write_competencies(1, rows)
        await repository.write_guidance(1, rows)
        if len(calls) != 2:
            raise AssertionError("역량과 안내를 한 번씩 저장해야 합니다.")
        print(f"results rows={2*len(rows)} inserts={len(calls)}")
        changed = dict(rows[0], evidence="변경", guidance="새 안내")
        await repository.write_competencies(1, [rows[0], changed])
        await repository.write_guidance(1, [changed])
        async with sessions() as session:
            for model, field in [(UserCompetency, "evidence"), (UserQuestGuidance, "guidance")]:
                saved = {r.skill_code: getattr(r, field) for r in (await session.scalars(select(model)))}
                expected = {r["skillCode"]: r[field] for r in [*rows, changed]}
                if saved != expected:
                    raise AssertionError(f"{model.__tablename__} 부분 갱신 불일치")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    with local_postgres() as connection:
        check_seeds(connection)
        asyncio.run(check_results(connection))

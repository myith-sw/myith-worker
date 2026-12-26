"""Multi-row INSERTs for worker-owned tables. Callers own the transaction."""
from collections.abc import Iterable, Iterator

from sqlalchemy.dialects.postgresql import Insert, insert

# 가장 넓은 능력단위도 SQL 하나에 매개변수 2,250개 이하로 제한한다.
BATCH_SIZE = 250


def upserts(model, rows: Iterable[dict]) -> Iterator[Insert]:
    """한 기본키를 한 문장에서 두 번 갱신하지 않도록 마지막 입력을 남긴다."""
    table = model.__table__
    keys = tuple(column.name for column in table.primary_key)
    unique = {tuple(row[key] for key in keys): row for row in rows}
    # 겹치는 키를 여러 요청이 함께 갱신해도 같은 순서로 잠금을 얻는다.
    ordered = [unique[key] for key in sorted(unique)]
    for start in range(0, len(ordered), BATCH_SIZE):
        batch = ordered[start:start + BATCH_SIZE]
        statement = insert(table).values(batch)
        # 입력에 없는 생성 시각과 기본키는 최초 값을 유지한다.
        updates = {field: statement.excluded[field] for field in batch[0] if field not in keys}
        yield statement.on_conflict_do_update(index_elements=list(keys), set_=updates)

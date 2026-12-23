"""
PostgreSQL 内核级并发防撞验证（需要 docker compose up -d 且已运行 alembic upgrade head）
验证：
1. 两个并发线程在同一毫秒争抢同一间教室的同一时段（上课 vs 外部出租），PostgreSQL GiST 排他约束保证恰好 1 个成功、1 个抛出 ClassroomConflictError。
2. 半开区间 [08:00, 10:00) 与 [10:00, 12:00) 无缝连排可同时成功，不误报冲突。
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import os
import pytest
from sqlalchemy import select, text

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.exceptions import ClassroomConflictError
from app.models.domain import Classroom, ClassroomReservation
from app.services.reservation_service import create_reservation


def _pg_available() -> bool:
    if os.getenv("SKIP_PG_TESTS") == "1":
        return False
    try:
        with SessionLocal() as db:
            db.execute(text("SELECT 1"))
            return db.scalar(select(Classroom).limit(1)) is not None
    except Exception:
        return False


@pytest.mark.skipif(not _pg_available(), reason="需要本地运行 PostgreSQL 并执行 alembic upgrade head + seed_data")
def test_concurrent_classroom_booking_only_one_winner():
    tz = settings.tz
    with SessionLocal() as db:
        room = db.scalar(select(Classroom).where(Classroom.code == "202-外"))
        assert room is not None
        room_id = room.id

    start_dt = datetime(2027, 2, 14, 14, 0, tzinfo=tz)
    end_dt = datetime(2027, 2, 14, 16, 0, tzinfo=tz)

    def attempt(reserve_type: str):
        with SessionLocal() as db:
            try:
                res = create_reservation(
                    db,
                    classroom_id=room_id,
                    reserve_type=reserve_type,
                    start_time=start_dt,
                    end_time=end_dt,
                    note=f"concurrency-test-{reserve_type}",
                )
                return ("ok", res.id)
            except ClassroomConflictError:
                return ("conflict", None)

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(attempt, "external_rental")
            f2 = pool.submit(attempt, "maintenance")
            results = [f1.result(), f2.result()]

        statuses = sorted(r[0] for r in results)
        assert statuses == ["conflict", "ok"]
    finally:
        with SessionLocal() as db:
            db.query(ClassroomReservation).filter(
                ClassroomReservation.note.like("concurrency-test-%")
            ).delete(synchronize_session=False)
            db.commit()


@pytest.mark.skipif(not _pg_available(), reason="需要本地运行 PostgreSQL 并执行 alembic upgrade head + seed_data")
def test_half_open_interval_back_to_back_allowed():
    tz = settings.tz
    with SessionLocal() as db:
        room = db.scalar(select(Classroom).where(Classroom.code == "202-里"))
        assert room is not None
        r1 = create_reservation(
            db, room.id, "external_rental",
            datetime(2027, 2, 15, 8, 0, tzinfo=tz),
            datetime(2027, 2, 15, 10, 0, tzinfo=tz),
            note="b2b-test-1",
        )
        r2 = create_reservation(
            db, room.id, "external_rental",
            datetime(2027, 2, 15, 10, 0, tzinfo=tz),
            datetime(2027, 2, 15, 12, 0, tzinfo=tz),
            note="b2b-test-2",
        )
        assert r1.id != r2.id
        db.delete(r1)
        db.delete(r2)
        db.commit()

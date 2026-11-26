from sqlalchemy import JSON, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from src.config.database import Base


class BenchSchedule(Base):
    __tablename__ = 'bench_schedules'

    id: Mapped[int] = mapped_column(primary_key=True)
    label: Mapped[str | None] = mapped_column(String(140), nullable=True)
    shift_key: Mapped[str | None] = mapped_column(String(80), nullable=True, index=True)
    capacity: Mapped[int | None] = mapped_column(nullable=True)
    created_by: Mapped[int | None] = mapped_column(ForeignKey('accounts.id'), nullable=True)
    created_at: Mapped[str] = mapped_column(String(32))
    updated_at: Mapped[str | None] = mapped_column(String(32), nullable=True)


class BenchHandover(Base):
    __tablename__ = 'bench_handovers'
    __table_args__ = (UniqueConstraint('schedule_id', 'handover_key',
                                       name='uq_bench_handover_schedule_key'),)

    id: Mapped[int] = mapped_column(primary_key=True)
    schedule_id: Mapped[int] = mapped_column(ForeignKey('bench_schedules.id'), index=True)
    handover_key: Mapped[str] = mapped_column(String(100), index=True)
    run_id: Mapped[int | None] = mapped_column(nullable=True, index=True)
    signed_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    payload: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[str] = mapped_column(String(32))


class BenchStart(Base):
    __tablename__ = 'bench_starts'
    __table_args__ = (
        UniqueConstraint('schedule_id', 'request_key', name='uq_bench_start_request'),
        UniqueConstraint('schedule_id', 'part_id', name='uq_bench_start_part'),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    schedule_id: Mapped[int] = mapped_column(ForeignKey('bench_schedules.id'), index=True)
    part_id: Mapped[str] = mapped_column(String(100), index=True)
    request_key: Mapped[str] = mapped_column(String(160))
    payload: Mapped[dict] = mapped_column(JSON)
    actor_id: Mapped[int | None] = mapped_column(ForeignKey('accounts.id'), nullable=True)
    created_at: Mapped[str] = mapped_column(String(32))

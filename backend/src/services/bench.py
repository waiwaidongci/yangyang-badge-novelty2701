"""Transactional bench scheduling and idempotent start reporting."""

from __future__ import annotations

import threading
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.domain import bench as core
from src.models.bench import BenchHandover, BenchSchedule, BenchStart
from src.models.review import Review
from src.models.run import Run
from src.services.audit import record
from src.utils.time import utc_stamp

_locks_guard = threading.Lock()
_schedule_locks: dict[int, threading.RLock] = {}


def schedule_lock(schedule_id: int) -> threading.RLock:
    with _locks_guard:
        lock = _schedule_locks.get(schedule_id)
        if lock is None:
            lock = threading.RLock()
            _schedule_locks[schedule_id] = lock
        return lock


def payload_dict(payload: Any) -> dict[str, Any]:
    if payload is None:
        return {}
    if isinstance(payload, dict):
        return payload
    if hasattr(payload, 'model_dump'):
        return payload.model_dump()
    return dict(payload)


def _capacity(data: dict[str, Any]) -> int | None:
    return core._capacity_from(**data)  # noqa: SLF001 - tolerant alias parsing


def _explicit_handovers(data: dict[str, Any]) -> list[Any]:
    return _handover_wrappers(data)


def _handover_wrappers(data: dict[str, Any]) -> list[Any]:
    for key in ('handovers', 'handover_sheets', 'orders', 'sheets'):
        if data.get(key) is not None:
            return core._list_value(data[key])  # noqa: SLF001
    if any(data.get(key) is not None for key in (
            'items', 'parts', 'entries', 'rows', 'tables', 'calibration_scores',
            'calibration_parts', 'part_id', 'badge_retest')):
        return [data]
    return []


def _run_handovers(session: Session, data: dict[str, Any]) -> list[core.FlexDict]:
    run_ids: list[Any] = []
    for key in ('run_ids', 'approved_run_ids', 'analysis_run_ids'):
        if data.get(key) is not None:
            run_ids.extend(core._list_value(data[key]))  # noqa: SLF001
    for key in ('run_id', 'approved_run_id'):
        if data.get(key) is not None:
            run_ids.append(data[key])
    if data.get('all_approved_runs') or data.get('all_signed_handovers'):
        rows = session.execute(select(Run, Review).join(Review, Review.run_id == Run.id)
                               .where(Review.decision == 'approved')
                               .order_by(Run.id)).all()
        run_ids.extend(run.id for run, _review in rows)

    result = []
    seen: set[int] = set()
    for raw_id in run_ids:
        try:
            run_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        if run_id in seen:
            continue
        seen.add(run_id)
        run = session.get(Run, run_id)
        review = session.get(Review, run_id)
        if run is None or run.result is None:
            raise LookupError(f'运行 {run_id} 不存在或尚未完成')
        if review is None or review.decision != 'approved':
            raise HTTPException(409, f'运行 {run_id} 的交接单尚未签核')
        result.append(core.handover_from_run(run, review))
    return result


def _normalize_many(session: Session, data: dict[str, Any]) -> list[core.FlexDict]:
    raw = _explicit_handovers(data)
    normalized = core.normalize_handovers(raw) if raw else []
    normalized.extend(_run_handovers(session, data))
    return normalized


def create_schedule(session: Session, payload: Any, actor: Any = None) -> dict[str, Any]:
    data = payload_dict(payload)
    capacity = _capacity(data)
    now = utc_stamp()
    schedule = BenchSchedule(
        label=data.get('label') or data.get('name'),
        shift_key=data.get('shift_key') or data.get('shift') or data.get('class_key'),
        capacity=capacity,
        created_by=getattr(actor, 'id', None),
        created_at=now,
        updated_at=now,
    )
    session.add(schedule)
    session.flush()

    for index, handover in enumerate(_normalize_many(session, data)):
        key = str(handover.get('handover_id') or f'HANDOVER-{index + 1:04d}')
        session.add(BenchHandover(schedule_id=schedule.id, handover_key=key,
                                 run_id=_as_int(handover.get('run_id')),
                                 signed_at=handover.get('signed_at'),
                                 payload=dict(handover), created_at=now))
    record(session, 'bench.schedule_created', schedule.id, getattr(actor, 'id', None))
    session.commit()
    return get_schedule(session, schedule.id, actor)


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _load_schedule(session: Session, schedule_id: int, lock: bool = False) -> BenchSchedule:
    statement = select(BenchSchedule).where(BenchSchedule.id == schedule_id)
    if lock:
        statement = statement.with_for_update()
    schedule = session.scalar(statement)
    if schedule is None:
        raise LookupError('找不到复测台位排班')
    return schedule


def _handover_rows(session: Session, schedule_id: int) -> list[BenchHandover]:
    return list(session.scalars(select(BenchHandover).where(
        BenchHandover.schedule_id == schedule_id).order_by(BenchHandover.id)))


def _start_rows(session: Session, schedule_id: int) -> list[BenchStart]:
    return list(session.scalars(select(BenchStart).where(
        BenchStart.schedule_id == schedule_id).order_by(BenchStart.id)))


def snapshot_for(session: Session, schedule: BenchSchedule) -> dict[str, Any]:
    handovers = _handover_rows(session, schedule.id)
    starts = _start_rows(session, schedule.id)
    board = core.BenchBoard([row.payload for row in handovers], schedule.capacity,
                            [row.payload for row in starts])
    result = board.snapshot()
    result.update({
        'id': schedule.id,
        'schedule_id': schedule.id,
        'label': schedule.label,
        'shift_key': schedule.shift_key,
        'created_at': schedule.created_at,
        'updated_at': schedule.updated_at,
        'handover_count': len(handovers),
        'handovers': [{'id': row.id, 'handover_id': row.handover_key,
                       'run_id': row.run_id, 'signed_at': row.signed_at}
                      for row in handovers],
        'start_records': [row.payload for row in starts],
    })
    return dict(result)


def get_schedule(session: Session, schedule_id: int, actor: Any = None) -> dict[str, Any]:
    return snapshot_for(session, _load_schedule(session, schedule_id))


def list_schedules(session: Session, actor: Any = None) -> list[dict[str, Any]]:
    rows = list(session.scalars(select(BenchSchedule).order_by(BenchSchedule.id.desc()).limit(100)))
    # List summaries avoid loading every JSON payload into the response.
    return [{
        'id': row.id, 'schedule_id': row.id, 'label': row.label,
        'shift_key': row.shift_key, 'capacity': row.capacity,
        'slot_count': row.capacity, 'created_at': row.created_at,
        'updated_at': row.updated_at,
    } for row in rows]


def add_handover(session: Session, schedule_id: int, payload: Any,
                 actor: Any = None) -> dict[str, Any]:
    data = payload_dict(payload)
    with schedule_lock(schedule_id):
        schedule = _load_schedule(session, schedule_id, lock=True)
        # Payload may itself be the handover, or wrap one under common keys.
        candidates = _explicit_handovers(data)
        if not candidates and (_first_part(data) or 'tables' in data or 'result' in data):
            candidates = [data]
        normalized = core.normalize_handovers(candidates) if candidates else []
        normalized.extend(_run_handovers(session, data))
        if not normalized:
            raise ValueError('缺少已签交接单内容')
        now = utc_stamp()
        for index, handover in enumerate(normalized):
            key = str(core._first(data, 'handover_id', 'id') or handover.get('handover_id')
                      or f'HANDOVER-{len(_handover_rows(session, schedule_id)) + index + 1:04d}')
            existing = session.scalar(select(BenchHandover).where(
                BenchHandover.schedule_id == schedule_id,
                BenchHandover.handover_key == key))
            if existing is not None:
                continue
            session.add(BenchHandover(schedule_id=schedule.id, handover_key=key,
                                      run_id=_as_int(handover.get('run_id')),
                                      signed_at=handover.get('signed_at'),
                                      payload=dict(handover), created_at=now))
        schedule.updated_at = now
        record(session, 'bench.handover_added', schedule.id, getattr(actor, 'id', None))
        session.commit()
        return get_schedule(session, schedule.id, actor)


def _first_part(data: dict[str, Any]) -> Any:
    return core._first(data, 'part_id', 'slide_id', 'buckle_id', 'part_no')  # noqa: SLF001


def start_part(session: Session, schedule_id: int, payload: Any,
               actor: Any = None, idempotency_key: str | None = None) -> dict[str, Any]:
    data = payload_dict(payload)
    part_id = _first_part(data) or data.get('id')
    if part_id is None:
        raise ValueError('开测报告缺少件号')
    part_id = str(part_id)
    request_key = str(data.get('request_key') or data.get('idempotency_key')
                      or data.get('request_id') or data.get('start_request_id')
                      or idempotency_key or f'part:{part_id}')

    lock = schedule_lock(schedule_id)
    with lock:
        schedule = _load_schedule(session, schedule_id, lock=True)

        existing_request = session.scalar(select(BenchStart).where(
            BenchStart.schedule_id == schedule_id,
            BenchStart.request_key == request_key))
        if existing_request is not None:
            result = dict(existing_request.payload or {})
            result.update({'duplicate': True, 'replayed': True, 'idempotent': True,
                           'idempotent_replay': True})
            return result

        existing_part = session.scalar(select(BenchStart).where(
            BenchStart.schedule_id == schedule_id,
            BenchStart.part_id == part_id))
        if existing_part is not None:
            raise HTTPException(409, '该滑扣已开测；同一开测请求请使用原幂等键重试')

        handovers = _handover_rows(session, schedule_id)
        starts = _start_rows(session, schedule_id)
        board = core.BenchBoard([row.payload for row in handovers], schedule.capacity,
                                [row.payload for row in starts])
        try:
            receipt = board.start(part_id=part_id, request_key=request_key,
                                  started_at=data.get('started_at'),
                                  reported_at=data.get('reported_at'))
        except core.PartNotRanked as exc:
            raise HTTPException(404, str(exc)) from exc
        except core.BenchRejected as exc:
            raise HTTPException(409, str(exc)) from exc

        row = BenchStart(schedule_id=schedule.id, part_id=part_id, request_key=request_key,
                         payload=dict(receipt), actor_id=getattr(actor, 'id', None),
                         created_at=utc_stamp())
        session.add(row)
        schedule.updated_at = utc_stamp()
        record(session, 'bench.started', schedule.id, getattr(actor, 'id', None))
        try:
            session.commit()
        except IntegrityError as exc:
            session.rollback()
            replay = session.scalar(select(BenchStart).where(
                BenchStart.schedule_id == schedule_id,
                BenchStart.request_key == request_key))
            if replay is not None:
                result = dict(replay.payload or {})
                result.update({'duplicate': True, 'replayed': True, 'idempotent': True,
                           'idempotent_replay': True})
                return result
            raise HTTPException(409, '开测请求与并发占位冲突，请刷新排班后重试') from exc
        return dict(receipt)

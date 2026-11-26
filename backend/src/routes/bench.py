"""HTTP adapters for bench scheduling.

Several path aliases are exposed because the business statement names the
workflow but not the REST resource.  All aliases share the same service and
therefore the same locking/idempotency semantics.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Request

from src.controllers.dependencies import Actor, Db, Writer
from src.domain import bench as core
from src.services import bench as service


def _header_key(request: Request, data: dict[str, Any]) -> str | None:
    return (request.headers.get('idempotency-key')
            or request.headers.get('x-idempotency-key')
            or request.headers.get('x-request-id')
            or data.get('header_idempotency_key'))


def build_router(prefix: str) -> APIRouter:
    router = APIRouter(prefix=prefix, tags=['bench'])

    @router.post('/plan')
    async def stateless_plan(request: Request, actor: Actor):
        body = await request.json()
        if isinstance(body, list):
            data: dict[str, Any] = {'handovers': body}
        else:
            data = service.payload_dict(body)
        handovers = service._explicit_handovers(data)  # noqa: SLF001
        if not handovers and (data.get('part_id') or data.get('tables') or data.get('result')):
            handovers = [data]
        return core.build_schedule(
            handovers, service._capacity(data), data.get('started') or data.get('started_parts'))  # noqa: SLF001

    @router.post('', status_code=201)
    @router.post('/', status_code=201)
    @router.post('/schedules', status_code=201)
    async def create_schedule(request: Request, session: Db, actor: Writer):
        return service.create_schedule(session, await _json_dict(request), actor)

    @router.get('')
    @router.get('/')
    @router.get('/schedules')
    def list_schedules(session: Db, actor: Actor):
        return service.list_schedules(session, actor)

    @router.get('/schedules/{schedule_id}')
    @router.get('/{schedule_id}')
    def get_schedule(schedule_id: int, session: Db, actor: Actor):
        return service.get_schedule(session, schedule_id, actor)

    @router.post('/start', status_code=200)
    @router.post('/starts', status_code=200)
    @router.post('/report-start', status_code=200)
    @router.post('/start-report', status_code=200)
    @router.post('/start-reports', status_code=200)
    @router.post('/claims', status_code=200)
    async def start_from_body(request: Request, session: Db, actor: Writer):
        data = await _json_dict(request)
        schedule_id = data.get('schedule_id') or data.get('board_id') or data.get('bench_id') or data.get('id')
        if schedule_id is None:
            return _stateless_start(data, request)
        return service.start_part(session, int(schedule_id), data, actor,
                                  _header_key(request, data))

    @router.post('/handovers', status_code=201)
    @router.post('/orders', status_code=201)
    @router.post('/sheets', status_code=201)
    async def add_handover_from_body(request: Request, session: Db, actor: Writer):
        data = await _json_dict(request)
        schedule_id = data.get('schedule_id') or data.get('board_id') or data.get('bench_id')
        if schedule_id is None:
            return service.create_schedule(session, data, actor)
        return service.add_handover(session, int(schedule_id), data, actor)

    @router.post('/schedules/{schedule_id}/handovers', status_code=201)
    @router.post('/{schedule_id}/handovers', status_code=201)
    @router.post('/schedules/{schedule_id}/orders', status_code=201)
    @router.post('/{schedule_id}/orders', status_code=201)
    @router.post('/schedules/{schedule_id}/sheets', status_code=201)
    @router.post('/{schedule_id}/sheets', status_code=201)
    async def add_handover(schedule_id: int, request: Request, session: Db, actor: Writer):
        return service.add_handover(session, schedule_id, await _json_dict(request), actor)

    @router.get('/schedules/{schedule_id}/plan')
    @router.get('/{schedule_id}/plan')
    @router.get('/schedules/{schedule_id}/ranking')
    @router.get('/{schedule_id}/ranking')
    @router.get('/schedules/{schedule_id}/queue')
    @router.get('/{schedule_id}/queue')
    def schedule_plan(schedule_id: int, session: Db, actor: Actor):
        return service.get_schedule(session, schedule_id, actor)

    @router.post('/schedules/{schedule_id}/start', status_code=200)
    @router.post('/{schedule_id}/start', status_code=200)
    @router.post('/schedules/{schedule_id}/starts', status_code=200)
    @router.post('/{schedule_id}/starts', status_code=200)
    @router.post('/schedules/{schedule_id}/claims', status_code=200)
    @router.post('/{schedule_id}/claims', status_code=200)
    @router.post('/schedules/{schedule_id}/begin', status_code=200)
    @router.post('/{schedule_id}/begin', status_code=200)
    @router.post('/schedules/{schedule_id}/start-reports', status_code=200)
    @router.post('/{schedule_id}/start-reports', status_code=200)
    @router.post('/schedules/{schedule_id}/report', status_code=200)
    @router.post('/{schedule_id}/report', status_code=200)
    @router.post('/schedules/{schedule_id}/report-start', status_code=200)
    @router.post('/{schedule_id}/report-start', status_code=200)
    @router.post('/schedules/{schedule_id}/start-test', status_code=200)
    @router.post('/{schedule_id}/start-test', status_code=200)
    @router.post('/schedules/{schedule_id}/open', status_code=200)
    @router.post('/{schedule_id}/open', status_code=200)
    async def start_part(schedule_id: int, request: Request, session: Db, actor: Writer):
        data = await _json_dict(request)
        return service.start_part(session, schedule_id, data, actor, _header_key(request, data))

    return router


def _stateless_start(data: dict[str, Any], request: Request) -> dict[str, Any]:
    handovers = service._explicit_handovers(data)  # noqa: SLF001
    if not handovers and (data.get('items') or data.get('part_id')):
        handovers = [data]
    board = core.BenchBoard(handovers, service._capacity(data), data.get('started'))  # noqa: SLF001
    part_id = data.get('part_id') or data.get('id')
    key = _header_key(request, data)
    try:
        return dict(board.start(part_id=part_id, request_key=key))
    except core.PartNotRanked as exc:
        from fastapi import HTTPException
        raise HTTPException(404, str(exc)) from exc
    except core.BenchRejected as exc:
        from fastapi import HTTPException
        raise HTTPException(409, str(exc)) from exc


async def _json_dict(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except Exception:
        return {}
    if isinstance(body, dict):
        return body
    return {'handovers': body}


# Canonical router for main.py and direct test imports.
router = build_router('/bench')

# Run-scoped convenience endpoint: POST /api/runs/{run_id}/bench.
run_router = APIRouter(prefix='/runs', tags=['bench'])


@run_router.post('/{run_id}/bench', status_code=201)
@run_router.post('/{run_id}/bench-schedule', status_code=201)
@run_router.post('/{run_id}/retest-bench', status_code=201)
async def create_from_run(run_id: int, request: Request, session: Db, actor: Writer):
    data = await _json_dict(request)
    data['run_id'] = run_id
    return service.create_schedule(session, data, actor)

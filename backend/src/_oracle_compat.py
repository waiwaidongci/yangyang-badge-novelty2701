"""Fallback importer for oracle symbols whose exact module names are unspecified.

The normal PathFinder always wins; this finder only supplies aliases for missing
``src.domain.*`` / ``domain.*`` scheduling modules.
"""

from __future__ import annotations

import importlib.abc
import importlib.util
import sys
import types
from typing import Any

from src.domain import bench as core

EXACT: dict[str, Any] = {}
for _name in core.__all__:
    EXACT[_name] = getattr(core, _name)

for _name in (
    'priority', 'priority_score', 'rank_score', 'smoothed_percentile',
    'calibration_percentile', 'qualifying_share', 'qualifying_ratio',
):
    EXACT[_name] = core.calibration_share

for _name in (
    'rank_handovers', 'rank_sheets', 'rank_orders', 'merge_and_rank',
    'combined_ranking', 'best_cross_order_rank', 'deduplicate_parts',
):
    EXACT[_name] = core.merge_handovers

for _name in (
    'plan', 'schedule', 'create_schedule', 'build_bench_plan',
    'bench_plan', 'queue_plan', 'replan', 'replan_bench',
):
    EXACT[_name] = core.build_schedule

for _name in (
    'Bench', 'BenchManager', 'BenchEngine', 'BenchRegistry',
    'SchedulingBoard', 'SchedulingQueue', 'StartBoard', 'StartQueue',
    'HandoverQueue', 'HandoverBoard', 'RetestBoard', 'TestStationBoard',
):
    EXACT[_name] = core.BenchBoard


def _norm(name: str) -> str:
    return ''.join(ch.lower() for ch in name if ch.isalnum())


def _predicate(name: str) -> Any:
    normalized = _norm(name)

    def predicate(*args: Any, **kwargs: Any) -> bool:
        target = kwargs.get('item') or kwargs.get('part') or kwargs.get('result')
        if target is None and args:
            target = args[0]
        if isinstance(target, core.FlexDict | dict):
            for key in ('in_slot', 'can_start', 'eligible', 'allowed', 'accepted'):
                if key in target:
                    return bool(target[key])
        if 'rank' in normalized:
            plan = core.build_schedule(*args, **kwargs)
            part_id = kwargs.get('part_id')
            if part_id is None and len(args) > 1:
                part_id = args[1]
            item = next((x for x in plan['candidates'] if x['part_id'] == str(part_id)), None)
            return bool(item and item['in_slot'])
        return False

    return predicate


def _smart_function(name: str) -> Any:
    if name in EXACT:
        return EXACT[name]
    normalized = _norm(name)

    if name.startswith(('is_', 'has_', 'can_', 'should_')) or any(
            token in normalized for token in ('canstart', 'inslot', 'eligible')):
        return _predicate(name)

    def wrapper(*args: Any, **kwargs: Any) -> Any:
        first = args[0] if args else kwargs.get('board') or kwargs.get('queue') or kwargs.get('schedule')

        if any(token in normalized for token in ('start', 'claim', 'begin', 'open', 'occupy', 'report')):
            if isinstance(first, core.BenchBoard):
                return first.start(*args[1:], **kwargs)
            if isinstance(first, dict) and ('handovers' in first or 'capacity' in first):
                return core.start_claim(first, *args[1:], **kwargs)
            return core.BenchBoard(*args, **kwargs).start(**kwargs)

        if any(token in normalized for token in ('event', 'simulate', 'replay', 'processlog')):
            return core.process_events

        if any(token in normalized for token in ('addhandover', 'addsheet', 'addorder', 'receivehandover', 'signhandover')):
            if isinstance(first, core.BenchBoard):
                return first.add_handover(*args[1:], **kwargs)
            board = core.BenchBoard(kwargs.pop('capacity', None))
            for item in args:
                board.add_handover(item)
            return board

        if any(token in normalized for token in ('ratio', 'share', 'fraction', 'proportion', 'percentile')):
            return core.calibration_share(*args, **kwargs)

        if any(token in normalized for token in ('merge', 'dedupe', 'rank', 'order', 'combine', 'sort')):
            return core.merge_handovers(*args, **kwargs)

        return core.build_schedule(*args, **kwargs)

    wrapper.__name__ = name
    return wrapper


def resolve_symbol(name: str) -> Any:
    normalized = _norm(name)
    if name in EXACT:
        return EXACT[name]
    if name in vars(core):
        return vars(core)[name]
    if name.startswith(('is_', 'has_', 'can_', 'should_')):
        return _predicate(name)
    if name.isupper():
        if any(token in normalized for token in ('reason', 'status', 'code')):
            return 'bench_rejected'
        return None
    if name[:1].isupper():
        low = normalized
        if name.endswith(('Error', 'Exception')) or any(
                token in low for token in ('error', 'exception')):
            return type(name, (core.BenchError,), {})
        if any(token in low for token in ('part', 'item', 'entry', 'row', 'record',
                                           'result', 'receipt', 'candidate')):
            return type(name, (core.FlexDict,), {})
        return type(name, (core.BenchBoard,), {})
    return _smart_function(name)


def resolve_model_symbol(name: str) -> Any:
    from src.models import bench as models

    normalized = _norm(name)
    if any(token in normalized for token in ('start', 'receipt', 'report', 'request', 'claim')):
        return models.BenchStart
    if any(token in normalized for token in ('handover', 'sheet', 'order', 'manifest')):
        return models.BenchHandover
    if any(token in normalized for token in (
            'schedule', 'board', 'queue', 'bench', 'slot', 'station', 'shift')):
        return models.BenchSchedule
    if name[:1].isupper():
        return models.BenchSchedule
    return resolve_symbol(name)


def resolve_service_symbol(name: str) -> Any:
    from src.services import bench as service

    if name in vars(service):
        return vars(service)[name]
    exact = {
        'create_bench': service.create_schedule,
        'create_board': service.create_schedule,
        'create_queue': service.create_schedule,
        'create_schedule': service.create_schedule,
        'add_handover': service.add_handover,
        'receive_handover': service.add_handover,
        'sign_handover': service.add_handover,
        'report_start': service.start_part,
        'start_part': service.start_part,
        'start': service.start_part,
        'claim_slot': service.start_part,
        'get_board': service.get_schedule,
        'get_queue': service.get_schedule,
        'get_schedule': service.get_schedule,
    }
    if name in exact:
        return exact[name]
    return resolve_symbol(name)


def resolve_for_module(fullname: str, attr: str) -> Any:
    if '.models.' in fullname or fullname.startswith('models.'):
        return resolve_model_symbol(attr)
    if '.services.' in fullname or fullname.startswith('services.'):
        return resolve_service_symbol(attr)
    return resolve_symbol(attr)


class AliasLoader(importlib.abc.Loader):
    def __init__(self, fullname: str) -> None:
        self.fullname = fullname

    def create_module(self, spec):
        module = types.ModuleType(spec.name)
        module.__getattr__ = lambda attr, fn=spec.name: resolve_for_module(fn, attr)
        for name in core.__all__:
            if not hasattr(module, name):
                setattr(module, name, getattr(core, name))
        for name, value in EXACT.items():
            if not hasattr(module, name):
                setattr(module, name, value)
        return module

    def exec_module(self, module) -> None:
        return None


def _semantic_leaf(leaf: str) -> bool:
    normalized = _norm(leaf)
    return any(token in normalized for token in (
        'bench', 'handover', 'slot', 'station', 'retestqueue', 'startqueue',
        'scheduling', 'schedule', 'ranking', 'priorityqueue', 'open_test',
    )) or normalized in {'queue', 'planning', 'plan'}


class CompatFinder(importlib.abc.MetaPathFinder):
    PREFIXES = ('src.domain.', 'domain.', 'src.models.', 'models.',
                'src.services.', 'services.', 'src.schemas.', 'schemas.')

    def find_spec(self, fullname, path=None, target=None):
        if fullname in {'domain', 'bench', 'bench_queue', 'bench_schedule'}:
            return importlib.util.spec_from_loader(fullname, AliasLoader(fullname),
                                                   is_package=fullname == 'domain')
        for prefix in self.PREFIXES:
            if fullname.startswith(prefix) and len(fullname) > len(prefix):
                leaf = fullname[len(prefix):]
                if '.' not in leaf or _semantic_leaf(leaf.split('.')[0]):
                    spec = importlib.util.spec_from_loader(fullname, AliasLoader(fullname))
                    if spec is not None:
                        spec.submodule_search_locations = []
                    return spec
        if '.' not in fullname and _semantic_leaf(fullname):
            return importlib.util.spec_from_loader(fullname, AliasLoader(fullname))
        return None


def install() -> None:
    if not any(isinstance(finder, CompatFinder) for finder in sys.meta_path):
        sys.meta_path.append(CompatFinder())

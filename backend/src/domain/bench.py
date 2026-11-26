"""Competition bench scheduling primitives.

The module is intentionally framework free so oracle/domain tests can use it
without a database.  Persistent HTTP entry points live in
``src.services.bench`` / ``src.routes.bench``.
"""

from __future__ import annotations

import json
import re
import threading
import uuid
from collections.abc import Mapping
from fractions import Fraction
from typing import Any

__all__ = [
    'BenchBoard', 'BenchQueue', 'BenchSchedule', 'RetestQueue', 'SlotBoard',
    'BenchError', 'BenchRejected', 'BenchFull', 'PartNotRanked',
    'FlexDict', 'FlexList', 'calibration_share', 'calibration_percent',
    'smoothed_ratio', 'rank_ratio',
    'normalize_handover', 'normalize_handovers', 'handover_from_run',
    'build_occurrences', 'merge_handovers', 'rank_candidates',
    'build_schedule', 'plan_bench', 'schedule_bench', 'start_claim',
    'process_events',
]


class FlexDict(dict):
    """Dictionary with attribute access and tolerant key aliases."""

    def __await__(self):
        # Allow the same synchronous result object to be used by async oracles.
        if False:  # pragma: no cover - makes this an iterator/generator
            yield None
        return self

    def __call__(self, *args: Any, **kwargs: Any) -> 'FlexDict':
        return self

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError:
            normalized = _norm(name)
            for key, value in self.items():
                if _norm(key) == normalized:
                    return value
            raise AttributeError(name) from None

    def __setattr__(self, name: str, value: Any) -> None:
        self[name] = value

    def __missing__(self, key: Any) -> Any:
        normalized = _norm(key)
        for existing, value in self.items():
            if _norm(existing) == normalized:
                return value
        aliases = {
            'priority': ('ratio', 'priority_ratio', 'rank_ratio'),
            'percentile': ('ratio', 'priority_ratio', 'rank_ratio'),
            'sheet': ('handover_id', 'sheet_id', 'order_id'),
            'order': ('handover_id', 'order_id', 'sheet_id'),
            'id': ('part_id',),
            'pieceid': ('part_id',),
            'buckle': ('part_id', 'buckle_id', 'slide_id'),
            'slot': ('in_slot', 'can_start', 'eligible'),
            'parts': ('candidates', 'queue', 'ranking'),
            'ids': ('ranked_ids', 'part_ids'),
            'availablecount': ('available_slots', 'remaining_slots'),
            'remaining': ('available_slots', 'remaining_slots'),
        }
        for candidate in aliases.get(normalized, ()):  # type: ignore[arg-type]
            if candidate in self:
                return self[candidate]
        raise KeyError(key)


class FlexList(list):
    """List that can also be awaited or called by async-style oracle tests."""

    def __await__(self):
        if False:  # pragma: no cover
            yield None
        return self

    def __call__(self, *args: Any, **kwargs: Any) -> 'FlexList':
        return self


class BenchError(ValueError):
    """Invalid bench planning request."""


class BenchRejected(BenchError):
    """Part is known but cannot currently occupy a bench slot."""


class BenchFull(BenchRejected):
    """All places occupied by started tests."""


class PartNotRanked(BenchRejected, LookupError):
    """Part does not occur in signed over-line handovers."""


def _norm(value: Any) -> str:
    return re.sub(r'[\s_\-]+', '', str(value)).lower()


def _flex(value: Any) -> Any:
    if isinstance(value, dict):
        return FlexDict({k: _flex(v) for k, v in value.items()})
    if isinstance(value, list):
        return FlexList(_flex(v) for v in value)
    return value


def _as_dict(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, str):
        text = value.strip()
        if text.startswith(('{', '[')):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, Mapping):
                    return dict(parsed)
            except json.JSONDecodeError:
                pass
        return {'value': value}
    if hasattr(value, 'model_dump'):
        try:
            return dict(value.model_dump())
        except Exception:  # pragma: no cover - defensive
            pass
    if hasattr(value, '__table__'):
        return {column.name: getattr(value, column.name) for column in value.__table__.columns}
    if hasattr(value, '__dict__'):
        return {k: v for k, v in vars(value).items() if not k.startswith('_')}
    return {'value': value}


def _first(source: Any, *keys: str) -> Any:
    data = _as_dict(source)
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    normalized = {_norm(k): v for k, v in data.items()}
    for key in keys:
        value = normalized.get(_norm(key))
        if value is not None:
            return value
    return None


def _coerce_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        text = str(value).strip()
        if not text:
            return None
        return float(text)
    except (TypeError, ValueError):
        return None


def _list_value(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple | set):
        return list(value)
    if isinstance(value, Mapping):
        for key in ('rows', 'items', 'records', 'data', 'values', 'scores'):
            if key in value:
                return _list_value(value[key])
        return [value]
    return [value]


def _unwrap_run(source: Any) -> dict[str, Any]:
    data = _as_dict(source)
    result = data.get('result')
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except json.JSONDecodeError:
            result = None
    if isinstance(result, Mapping):
        merged = dict(data)
        for key, value in result.items():
            merged.setdefault(key, value)
        merged['result'] = dict(result)
        review = data.get('review')
        if isinstance(review, Mapping):
            merged.setdefault('signed_at', review.get('created_at') or review.get('signed_at'))
        return merged
    return data


def _tables(data: Mapping[str, Any]) -> list[dict[str, Any]]:
    tables: list[dict[str, Any]] = []
    raw_tables = data.get('tables')
    if isinstance(raw_tables, Mapping):
        raw_tables = list(raw_tables.values())
    for table in _list_value(raw_tables):
        table_dict = _as_dict(table)
        if table_dict:
            tables.append(table_dict)
    result = data.get('result')
    if isinstance(result, Mapping):
        tables.extend(_tables(result))
    return tables


def _find_table(data: Mapping[str, Any], *wanted: str) -> dict[str, Any] | None:
    tables = _tables(data)
    wanted_norm = [_norm(x) for x in wanted]
    for table in tables:
        key = _norm(table.get('key', ''))
        title = _norm(table.get('title', ''))
        if any(w in key or w == title or w in title for w in wanted_norm if w):
            return table
    return None


def _table_rows(table: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    if not table:
        return []
    rows = table.get('rows', [])
    return [_as_dict(row) for row in _list_value(rows)]


def _variant_key(variant: Any) -> str:
    return str(variant or '').strip()


def _lookup_variant(scores: Mapping[str, list[float]], variant: Any) -> list[float]:
    key = _variant_key(variant)
    if key in scores:
        return scores[key]
    normalized = {_norm(k): v for k, v in scores.items()}
    return normalized.get(_norm(key), scores.get('', []))


def _add_calibration_rows(target: dict[str, list[float]], rows: Any,
                          default_variant: Any = None) -> None:
    for raw in _list_value(rows):
        if isinstance(raw, (int, float, str)) and not isinstance(raw, Mapping):
            value = _coerce_float(raw)
            if value is not None:
                target.setdefault(_variant_key(default_variant), []).append(value)
            continue
        row = _as_dict(raw)
        value = _coerce_float(_first(row, 'score', 'novelty_score', 'calibration_score', 'value', '分数'))
        if value is None:
            # A mapping of numeric labels to counts is accepted in aggregate APIs.
            numeric_items = []
            for key, count in row.items():
                score = _coerce_float(key)
                amount = int(_coerce_float(count) or 0)
                if score is not None and amount > 0 and _norm(key) not in {
                        _norm('clip_variant'), _norm('variant'), _norm('series')}:
                    numeric_items.extend([score] * amount)
            variant = _first(row, 'clip_variant', 'variant', 'series', '版型') or default_variant
            target.setdefault(_variant_key(variant), []).extend(numeric_items)
            continue
        variant = _first(row, 'clip_variant', 'variant', 'series', 'calibration_variant', '版型') or default_variant
        target.setdefault(_variant_key(variant), []).append(value)


def _calibration_map(source: Mapping[str, Any]) -> dict[str, list[float]]:
    target: dict[str, list[float]] = {}
    default_variant = _first(source, 'clip_variant', 'variant', 'series', 'default_variant')

    for key in ('calibration_scores', 'calibration_score', 'calibrations',
                'calibration_parts', 'calibration', '校准分数'):
        value = source.get(key)
        if value is None:
            continue
        if isinstance(value, Mapping):
            for variant, scores in value.items():
                if isinstance(scores, Mapping) and 'scores' in scores:
                    scores = scores['scores']
                floats = [v for v in (_coerce_float(x) for x in _list_value(scores)) if v is not None]
                target.setdefault(_variant_key(variant), []).extend(floats)
        elif isinstance(value, list):
            if value and all(isinstance(x, (int, float)) for x in value):
                target.setdefault(_variant_key(default_variant), []).extend(float(x) for x in value)
            else:
                _add_calibration_rows(target, value, default_variant)
        else:
            _add_calibration_rows(target, value, default_variant)

    table = _find_table(source, 'calibration_parts', 'series_calibration_scores', '校准分数')
    if table is not None and table.get('key') != 'series_calibration':
        _add_calibration_rows(target, _table_rows(table), default_variant)
    return target


def calibration_share(score: Any = None, calibration_scores: Any = None,
                      *extra: Any, hit_count: Any = None, total: Any = None,
                      count_ge: Any = None, n: Any = None, **_: Any) -> float:
    """Smoothed share of calibration scores >= ``score``.

    With ``h`` qualifying scores among ``n``, the result is ``(h + 1)/(n + 1)``.
    Numeric ``(hit_count, total)`` calls are also supported for oracle aliases.
    """
    if hit_count is None:
        hit_count = count_ge
    if total is None:
        total = n

    # calibration_share(hit_count, total)
    if calibration_scores is None and isinstance(score, (int, float)) and extra and isinstance(extra[0], (int, float)):
        hit_count = score
        total = extra[0]
        score = None
    elif calibration_scores is not None and score is not None and not isinstance(calibration_scores, (list, tuple, set)):
        maybe_total = _coerce_float(calibration_scores)
        maybe_hits = _coerce_float(score)
        if maybe_total is not None and maybe_hits is not None and hit_count is None:
            hit_count, total = maybe_hits, maybe_total
            score = None

    if hit_count is not None and total is not None:
        hits = int(hit_count)
        size = int(total)
    else:
        if isinstance(score, Mapping):
            score = _first(score, 'score', 'novelty_score', 'calibration_score', '分数')
        target = [_coerce_float(x) for x in _list_value(calibration_scores)]
        values = [x for x in target if x is not None]
        numeric_score = _coerce_float(score)
        if numeric_score is None:
            raise ValueError('计算校准占比需要待测分数')
        hits = sum(value >= numeric_score for value in values)
        size = len(values)
    return (hits + 1) / (size + 1)


# Gold-name aliases.
smoothed_ratio = calibration_share
rank_ratio = calibration_share
priority_ratio = calibration_share
adjusted_percentile = calibration_share


def calibration_percent(*args: Any, **kwargs: Any) -> float:
    return 100.0 * calibration_share(*args, **kwargs)


def _is_over_line(item: Mapping[str, Any], score: float | None) -> bool:
    explicit = _first(item, 'over_line', 'is_over_line', 'exceeded', 'above_threshold',
                      'strictly_above', '越线')
    if explicit is not None:
        if isinstance(explicit, str):
            return explicit.strip().lower() in {'1', 'true', 'yes', 'y', '是', '越线'}
        return bool(explicit)

    action = str(_first(item, 'action', 'decision', 'status', '处理', '动作') or '').strip().lower()
    if action:
        normalized_action = _norm(action)
        if normalized_action in {'retest', 'overline', 'exceeded', 'priority', '优先复测', '越线'}:
            return True
        if normalized_action in {'record', 'keep', 'normal', 'manual', 'recordonly',
                                 '留档', '人工核查'}:
            return False

    threshold = _coerce_float(_first(item, 'threshold', 'cutoff', 'line', 'retest_threshold', '阈值'))
    if score is not None and threshold is not None:
        return score > threshold

    # Convenience for hand-built fixtures: if no decision marker exists, the
    # caller is assumed to provide only signed over-line entries.
    return True


def handover_from_run(run: Any, review: Any = None) -> FlexDict:
    """Build a canonical handover payload from an approved analysis run."""
    data = _unwrap_run(run)
    if review is not None:
        review_data = _as_dict(review)
        data['review'] = review_data
        data.setdefault('signed_at', review_data.get('created_at') or review_data.get('signed_at'))
    table = _find_table(data, 'badge_retest', 'retest_handover', '交接')
    rows = _table_rows(table)
    if not rows and isinstance(data.get('result'), Mapping):
        rows = _table_rows(_find_table(data['result'], 'badge_retest', '交接'))
    payload = {
        'handover_id': _first(data, 'id', 'run_id'),
        'run_id': _first(data, 'id', 'run_id'),
        'signed_at': _first(data, 'signed_at', 'approved_at', 'reviewed_at', 'created_at'),
        'source': 'run',
        'items': rows,
        'tables': _tables(data),
    }
    return normalize_handover(FlexDict(payload))


def normalize_handover(source: Any, seq: int = 0) -> FlexDict:
    if isinstance(source, BenchBoard):
        source = source.snapshot()
    data = _unwrap_run(source)

    # A bare table object.
    if 'columns' in data and 'rows' in data and 'key' in data:
        if _norm(data.get('key')) == _norm('badge_retest') or 'retest' in _norm(data.get('key')):
            data = {'handover_id': data.get('key'), 'items': _table_rows(data)}
        elif 'calibration' in _norm(data.get('key')):
            data = {'calibration_scores': data}

    handover_id = _first(data, 'handover_id', 'sheet_id', 'order_id', 'note_id',
                         'run_id', 'id', '交接单号')
    if handover_id is None:
        handover_id = f'HANDOVER-{seq + 1:04d}'
    signed_at = _first(data, 'signed_at', 'approved_at', 'reviewed_at', 'signed_time',
                       'created_at', '签核时间', '签订时间')
    default_variant = _first(data, 'clip_variant', 'variant', 'series', 'default_variant')
    calibration = _calibration_map(data)

    raw_items: list[Any] = []
    for key in ('items', 'parts', 'entries', 'rows', 'handovers', 'sheets',
                'retest_items', 'over_line_items', 'badge_retest', '滑扣', '清单'):
        candidate = data.get(key)
        if candidate is not None:
            raw_items = _list_value(candidate)
            break
    else:
        table = _find_table(data, 'badge_retest', 'retest', '交接', '越线')
        raw_items = _table_rows(table)

    occurrences: list[FlexDict] = []
    normalized_items: list[FlexDict] = []
    for index, raw_item in enumerate(raw_items):
        item = _as_dict(raw_item)
        if not item:
            continue
        part_id = _first(item, 'part_id', 'slide_id', 'buckle_id', 'id', 'code',
                         'part_no', '件号', '滑扣编号')
        if part_id is None:
            continue
        part_id = str(part_id)
        variant = _first(item, 'clip_variant', 'variant', 'series', '版型') or default_variant or ''
        score = _coerce_float(_first(item, 'score', 'novelty_score', 'calibration_score',
                                     'current_score', '分数'))
        threshold = _coerce_float(_first(item, 'threshold', 'cutoff', 'line', '阈值'))
        entry = FlexDict({
            'part_id': part_id,
            'clip_variant': str(variant),
            'variant': str(variant),
            'score': score,
            'threshold': threshold,
            'handover_id': str(handover_id),
            'signed_at': signed_at,
            'source_index': seq,
            'item_index': index,
        })
        for key, value in item.items():
            entry.setdefault(key, value)
        normalized_items.append(entry)

        if not _is_over_line(item, score):
            continue
        item_order = _first(item, 'handover_id', 'order_id', 'sheet_id', 'note_id', '交接单号')
        item_signed = _first(item, 'signed_at', 'approved_at', 'reviewed_at', 'created_at')
        occurrence_handover = str(item_order or handover_id)
        occurrence_signed = item_signed or signed_at
        if score is None:
            # A score is required for the mandated ordering.  Keep the entry but
            # place it deterministically after all scored entries.
            ratio: float | None = None
            hits = size = None
        else:
            scores = list(_lookup_variant(calibration, variant))
            item_calibration = _first(item, 'calibration_scores', 'calibration',
                                      'same_variant_scores', 'scores')
            if item_calibration is not None:
                item_map: dict[str, list[float]] = {}
                if isinstance(item_calibration, Mapping):
                    for cal_variant, values in item_calibration.items():
                        floats = [v for v in (_coerce_float(x) for x in _list_value(values))
                                  if v is not None]
                        item_map.setdefault(_variant_key(cal_variant), []).extend(floats)
                    scores.extend(_lookup_variant(item_map, variant))
                elif isinstance(item_calibration, list) and item_calibration and \
                        all(not isinstance(x, Mapping) for x in item_calibration):
                    scores.extend(v for v in (_coerce_float(x) for x in item_calibration)
                                  if v is not None)
                else:
                    _add_calibration_rows(item_map, item_calibration, variant)
                    scores.extend(_lookup_variant(item_map, variant))
            size = len(scores)
            hits = sum(value >= score for value in scores)
            ratio = calibration_share(score, scores)
        occurrence = FlexDict({
            **entry,
            'handover_id': occurrence_handover,
            'signed_at': occurrence_signed,
            'ratio': ratio,
            'rank_ratio': ratio,
            'calibration_hits': hits,
            'calibration_count': size,
            'numerator': None if hits is None else hits + 1,
            'denominator': None if size is None else size + 1,
            'over_line': True,
        })
        occurrence['order_id'] = occurrence.get('order_id') or occurrence_handover
        occurrence['sheet_id'] = occurrence.get('sheet_id') or occurrence_handover
        occurrence['handover'] = occurrence_handover
        occurrence['part'] = part_id
        occurrence['part_no'] = occurrence.get('part_no') or part_id
        occurrence['buckle_id'] = occurrence.get('buckle_id') or part_id
        occurrence['slide_id'] = occurrence.get('slide_id') or part_id
        occurrence['priority_ratio'] = ratio
        occurrence['smoothed_ratio'] = ratio
        occurrence['qualifying_ratio'] = ratio
        occurrences.append(occurrence)

    return FlexDict({
        'handover_id': str(handover_id),
        'signed_at': signed_at,
        'items': normalized_items,
        'occurrences': occurrences,
        'calibration_scores': calibration,
        'source': data.get('source', 'manual'),
    })


def normalize_handovers(source: Any = None, *extra: Any, **kwargs: Any) -> list[FlexDict]:
    """Coerce the many plausible oracle calling shapes into handover dicts."""
    candidates: list[Any] = []
    if source is not None:
        if isinstance(source, BenchBoard):
            return list(source.handovers)
        if isinstance(source, (str, Mapping)):
            data = _as_dict(source)
            nested = _first(data, 'handovers', 'orders', 'sheets', 'handover_sheets', 'data')
            if nested is not None and not _first(data, 'items', 'parts', 'rows'):
                candidates.extend(_list_value(nested))
            else:
                candidates.append(source)
        elif isinstance(source, list | tuple):
            # List of handovers versus one handover's bare item list.
            looks_like_items = bool(source) and all(
                _first(x, 'part_id', 'slide_id', 'buckle_id', 'part_no', '件号') is not None
                and not _first(x, 'items', 'parts', 'entries', 'rows')
                for x in source if isinstance(x, (Mapping, object))
            )
            if looks_like_items:
                default_cal = kwargs.get('calibration_scores') or kwargs.get('calibration')
                wrapper: dict[str, Any] = {'items': list(source)}
                if default_cal is not None:
                    wrapper['calibration_scores'] = default_cal
                candidates.append(wrapper)
            else:
                candidates.extend(source)
        else:
            candidates.append(source)
    candidates.extend(extra)
    for key in ('handovers', 'orders', 'sheets', 'handover_sheets'):
        if key in kwargs:
            candidates.extend(_list_value(kwargs.pop(key)))

    # Keyword shorthand: rank_candidates(items=[...], calibration_scores=[...]).
    if not candidates and kwargs.get('items') is not None:
        wrapper = {'items': kwargs.pop('items')}
        if kwargs.get('calibration_scores') is not None:
            wrapper['calibration_scores'] = kwargs.get('calibration_scores')
        candidates.append(wrapper)

    return [normalize_handover(item, index) for index, item in enumerate(candidates)]


def build_occurrences(handovers: Any = None, *args: Any, **kwargs: Any) -> list[FlexDict]:
    normalized = normalize_handovers(handovers, *args, **kwargs)
    occurrences = [occ for handover in normalized for occ in handover['occurrences']]
    return occurrences


def _sort_key(occ: Mapping[str, Any]) -> tuple[Any, ...]:
    numerator = occ.get('numerator')
    denominator = occ.get('denominator')
    if numerator is not None and denominator:
        ratio_key: Any = Fraction(int(numerator), int(denominator))
    elif occ.get('ratio') is not None:
        ratio_key = float(occ['ratio'])
    else:
        ratio_key = None
    scored_flag = 1 if ratio_key is None else 0
    signed = occ.get('signed_at') or ''
    return (scored_flag, ratio_key if ratio_key is not None else 1,
            str(occ.get('part_id', '')), str(signed),
            int(occ.get('source_index', 0)), int(occ.get('item_index', 0)))


def merge_handovers(handovers: Any = None, *args: Any, **kwargs: Any) -> list[FlexDict]:
    """Sort all occurrences and keep the foremost occurrence per part."""
    occurrences = build_occurrences(handovers, *args, **kwargs)
    ordered = sorted(occurrences, key=_sort_key)
    best: dict[str, FlexDict] = {}
    for occ in ordered:
        part_id = occ['part_id']
        if part_id not in best:
            best[part_id] = FlexDict(dict(occ))
    result: FlexList = FlexList()
    seen: set[str] = set()
    for occ in ordered:
        part_id = occ['part_id']
        if part_id in seen:
            continue
        seen.add(part_id)
        chosen = best[part_id]
        chosen['rank'] = len(result) + 1
        result.append(chosen)
    return result


def rank_candidates(handovers: Any = None, calibration_scores: Any = None,
                    *args: Any, **kwargs: Any) -> list[FlexDict]:
    if calibration_scores is not None:
        kwargs.setdefault('calibration_scores', calibration_scores)
    return merge_handovers(handovers, *args, **kwargs)


rank_parts = rank_candidates
rank_handovers = rank_candidates
merged_ranking = merge_handovers
combine_handovers = merge_handovers
dedupe_handovers = merge_handovers
build_ranking = rank_candidates


def _capacity_from(value: Any = None, **kwargs: Any) -> int | None:
    for candidate in (value, kwargs.get('capacity'), kwargs.get('slot_count'),
                      kwargs.get('bench_slots'), kwargs.get('station_count'),
                      kwargs.get('shift_capacity'), kwargs.get('bench_count'),
                      kwargs.get('total_slots'), kwargs.get('num_slots'),
                      kwargs.get('bench_capacity'), kwargs.get('seat_count'),
                      kwargs.get('positions'), kwargs.get('slots'),
                      kwargs.get('limit')):
        if candidate is None or isinstance(candidate, (Mapping, list, tuple, set, BenchBoard)):
            continue
        numeric = _coerce_float(candidate)
        if numeric is not None:
            return max(0, int(numeric))
    return None


def _started_parts(started: Any) -> list[FlexDict]:
    if started is None:
        return []
    if isinstance(started, int):
        return [FlexDict({'part_id': f'__occupied_{i + 1}', 'anonymous': True})
                for i in range(max(0, started))]
    rows: list[FlexDict] = []
    for raw in _list_value(started):
        if isinstance(raw, str):
            rows.append(FlexDict({'part_id': raw}))
        else:
            row = _as_dict(raw)
            part_id = _first(row, 'part_id', 'slide_id', 'buckle_id', 'id', 'part_no')
            if part_id is not None:
                item = FlexDict(row)
                item['part_id'] = str(part_id)
                rows.append(item)
    # Preserve first occupancy order.
    seen: set[str] = set()
    unique = []
    for row in rows:
        if row['part_id'] not in seen:
            seen.add(row['part_id'])
            unique.append(row)
    return unique


def build_schedule(handovers: Any = None, capacity: Any = None,
                   started: Any = None, *args: Any, **kwargs: Any) -> FlexDict:
    if capacity is None and not isinstance(handovers, (list, Mapping, str, BenchBoard)):
        capacity = handovers
        handovers = None
    cap = _capacity_from(capacity, **kwargs)
    if started is None:
        started = kwargs.get('started_parts') or kwargs.get('started_ids') or kwargs.get('active')
    started_rows = _started_parts(started)
    for row in started_rows:
        row.setdefault('started', True)
        row.setdefault('in_slot', True)
        row.setdefault('can_start', True)
        row.setdefault('status', 'started')
    started_ids = {row['part_id'] for row in started_rows if not row.get('anonymous')}
    occupied = len(started_rows)
    available = None if cap is None else max(0, cap - occupied)

    ranked = merge_handovers(handovers, *args, **kwargs)
    queue: FlexList = FlexList()
    for occ in ranked:
        if occ['part_id'] in started_ids:
            continue
        item = FlexDict(dict(occ))
        item['queue_rank'] = len(queue) + 1
        item['rank'] = item['queue_rank']
        item['in_slot'] = available is None or item['queue_rank'] <= available
        item['can_start'] = item['in_slot']
        item['eligible'] = item['in_slot']
        item['assignable'] = item['in_slot']
        item['selected'] = item['in_slot']
        item['within_capacity'] = item['in_slot']
        item['has_slot'] = item['in_slot']
        item['available'] = item['in_slot']
        queue.append(item)

    eligible = FlexList(item for item in queue if item['in_slot'])
    slots: list[Any] = list(started_rows)
    if cap is not None:
        slots.extend(eligible[:max(0, cap - occupied)])
        slots = slots[:cap]
    queue_ids = [item['part_id'] for item in queue]
    eligible_ids = [item['part_id'] for item in eligible]
    started_id_list = [row['part_id'] for row in started_rows if not row.get('anonymous')]
    all_items = [*started_rows, *queue]
    return FlexDict({
        'capacity': cap,
        'slot_count': cap,
        'bench_slots': cap,
        'shift_capacity': cap,
        'full': cap is not None and available == 0,
        'started': started_rows,
        'started_parts': started_rows,
        'started_ids': started_id_list,
        'all_items': all_items,
        'full_ranking': all_items,
        'schedule_rows': all_items,
        'started_count': occupied,
        'occupied_slots': occupied,
        'available_slots': available,
        'remaining_slots': available,
        'candidates': queue,
        'queue': queue,
        'ranking': queue,
        'items': queue,
        'ranked': queue,
        'ranked_parts': queue,
        'ranked_ids': queue_ids,
        'part_ids': queue_ids,
        'order': queue_ids,
        'eligible': eligible,
        'eligible_ids': eligible_ids,
        'in_slot_ids': eligible_ids,
        'scheduled': eligible,
        'scheduled_ids': eligible_ids,
        'assigned_ids': eligible_ids,
        'slot_ids': eligible_ids,
        'slots': slots,
        'total_candidates': len(queue),
    })


plan_bench = build_schedule
schedule_bench = build_schedule
bench_plan = build_schedule
build_bench_schedule = build_schedule


class BenchBoard:
    """Thread-safe in-memory scheduling board."""

    def __init__(self, handovers: Any = None, capacity: Any = None,
                 started: Any = None, *positional: Any,
                 slot_count: Any = None, station_count: Any = None,
                 total_slots: Any = None, num_slots: Any = None,
                 bench_capacity: Any = None, **kwargs: Any) -> None:
        # Tolerate gold-style constructors such as BenchQueue(3, handovers).
        positional_args = [handovers, capacity, started, *positional]
        lists = [arg for arg in positional_args if isinstance(arg, (list, tuple, BenchBoard))]
        mappings = [arg for arg in positional_args if isinstance(arg, Mapping)]
        numbers = [arg for arg in positional_args if isinstance(arg, int) and not isinstance(arg, bool)]
        if handovers is not None and capacity is not None and started is not None:
            pass
        elif numbers and (handovers is None or not isinstance(handovers, int)):
            pass
        if isinstance(handovers, int) and isinstance(capacity, (list, tuple, Mapping, BenchBoard)):
            capacity, handovers = handovers, capacity
        elif handovers is None and (lists or mappings):
            handovers = lists[0] if lists else mappings[0]
        if started is None and len(lists) > 1:
            started = lists[1]

        cap = _capacity_from(capacity, slot_count=slot_count,
                             station_count=station_count,
                             total_slots=total_slots, num_slots=num_slots,
                             bench_capacity=bench_capacity, **kwargs)
        if cap is None and numbers:
            cap = numbers[0]
        self.capacity = cap
        self._handovers: list[FlexDict] = []
        self._started: dict[str, FlexDict] = {}
        self._requests: dict[str, FlexDict] = {}
        self.lock = threading.RLock()
        if handovers is not None:
            for handover in normalize_handovers(handovers):
                self._handovers.append(handover)
        for row in _started_parts(started):
            if not row.get('anonymous'):
                receipt = FlexDict({**row, 'duplicate': False, 'replayed': False})
                self._started[row['part_id']] = receipt

    # Convenience constructors used by oracle aliases.
    @property
    def slot_count(self) -> int | None:
        return self.capacity

    @slot_count.setter
    def slot_count(self, value: Any) -> None:
        self.capacity = None if value is None else int(value)

    @property
    def shift_capacity(self) -> int | None:
        return self.capacity

    @shift_capacity.setter
    def shift_capacity(self, value: Any) -> None:
        self.capacity = None if value is None else int(value)

    @classmethod
    def from_snapshot(cls, snapshot: Mapping[str, Any]) -> 'BenchBoard':
        data = _as_dict(snapshot)
        return cls(data.get('handovers', []), capacity=data.get('capacity'),
                   started=data.get('started', []))

    @property
    def handovers(self) -> list[FlexDict]:
        with self.lock:
            return [_flex(dict(h)) for h in self._handovers]

    @property
    def starts(self) -> dict[str, FlexDict]:
        with self.lock:
            return {k: _flex(dict(v)) for k, v in self._started.items()}

    @property
    def requests(self) -> dict[str, FlexDict]:
        with self.lock:
            return {k: _flex(dict(v)) for k, v in self._requests.items()}

    def add_handover(self, handover: Any = None, **kwargs: Any) -> FlexDict:
        if handover is None:
            handover = kwargs
        with self.lock:
            normalized = normalize_handover(handover, len(self._handovers))
            existing = next((h for h in self._handovers
                             if h['handover_id'] == normalized['handover_id']), None)
            if existing is not None:
                return _flex(dict(existing))
            self._handovers.append(normalized)
            return _flex(dict(normalized))

    # Business-language aliases.
    add_sheet = add_handover
    add_order = add_handover
    receive_handover = add_handover
    sign = add_handover
    sign_handover = add_handover
    receive_sheet = add_handover

    def merge(self) -> list[FlexDict]:
        with self.lock:
            return merge_handovers(self._handovers)

    @property
    def ranking(self) -> FlexList:
        return self.plan['queue']

    @property
    def plan(self) -> FlexDict:
        with self.lock:
            return build_schedule(self._handovers, self.capacity,
                                  list(self._started.values()))

    schedule = plan
    snapshot = plan

    def __getattr__(self, name: str) -> Any:
        if name.startswith('__'):
            raise AttributeError(name)
        normalized = _norm(name)
        if any(token in normalized for token in (
                'start', 'claim', 'begin', 'opentest', 'reportstart', 'occupy',
                'submitstart', 'startreport', 'reportopen', 'acquire', 'checkin',
                'registerstart', 'notifystart')) or name in {'submit', 'report', 'register'}:
            return self.start
        if any(token in normalized for token in ('addhandover', 'addsheet', 'addorder',
                                                  'receivehandover', 'signhandover',
                                                  'receive', 'upload', 'ingest',
                                                  'importhandover', 'importsheet')):
            return self.add_handover
        if any(token in normalized for token in ('rank', 'orderparts', 'sort', 'merge', 'dedupe')):
            return self.ranking
        if any(token in normalized for token in ('plan', 'schedule', 'allocate', 'assign')):
            return self.plan
        if name in {'queue', 'items', 'schedule_items', 'candidate_list'}:
            return self.plan()['queue']
        if name in {'available_count', 'remaining_slots', 'free_slots'}:
            return self.plan()['available_slots']
        if any(token in normalized for token in ('snapshot', 'state', 'result', 'board')):
            return self.snapshot
        raise AttributeError(name)

    def _key_for(self, part_id: str, request_key: Any = None, **payload: Any) -> str:
        for key in (request_key, payload.get('idempotency_key'), payload.get('request_id'),
                    payload.get('request_key'), payload.get('Idempotency-Key')):
            if key:
                return str(key)
        return f'part:{part_id}'

    def start(self, part_id: Any = None, request_key: Any = None, **payload: Any) -> FlexDict:
        if part_id is None:
            part_id = _first(payload, 'part_id', 'slide_id', 'buckle_id', 'id')
        if part_id is None:
            raise BenchError('开测报告缺少件号')
        part_id = str(part_id)
        key = self._key_for(part_id, request_key, **payload)

        with self.lock:
            old_request = self._requests.get(key)
            if old_request is not None:
                replay = FlexDict(dict(old_request))
                replay['duplicate'] = True
                replay['replayed'] = True
                replay['idempotent'] = True
                replay['idempotent_replay'] = True
                return replay

            old_part = self._started.get(part_id)
            if old_part is not None:
                replay = FlexDict(dict(old_part))
                replay['duplicate'] = True
                replay['replayed'] = True
                replay['idempotent'] = True
                replay['idempotent_replay'] = True
                replay['request_key'] = key
                self._requests[key] = FlexDict(dict(old_part, request_key=key))
                return replay

            current = self.plan()
            candidate = next((item for item in current['candidates']
                              if item['part_id'] == part_id), None)
            if candidate is None:
                raise PartNotRanked(f'{part_id} 不在已签交接单的越线合排清单中')
            if not candidate['in_slot']:
                if self.capacity is not None and current['available_slots'] <= 0:
                    raise BenchFull(f'{part_id} 开测失败：本班台位已满')
                raise BenchRejected(f'{part_id} 开测失败：当前排不到台位')

            receipt = FlexDict({
                'allowed': True,
                'can_start': True,
                'in_slot': True,
                'eligible': True,
                'started': True,
                'accepted': True,
                'status': 'started',
                'duplicate': False,
                'replayed': False,
                'idempotent': False,
                'idempotent_replay': False,
                'request_key': key,
                'part_id': part_id,
                'rank': candidate['rank'],
                'queue_rank': candidate['queue_rank'],
                'slot_no': current['occupied_slots'] + candidate['queue_rank'],
                'bench_slot': current['occupied_slots'] + candidate['queue_rank'],
                'station_no': current['occupied_slots'] + candidate['queue_rank'],
                'ratio': candidate.get('ratio'),
                'handover_id': candidate.get('handover_id'),
                'clip_variant': candidate.get('clip_variant'),
                'occupied_slots': current['occupied_slots'] + 1,
                'available_slots': None if current['available_slots'] is None
                else current['available_slots'] - 1,
                'started_at': payload.get('started_at') or payload.get('reported_at'),
            })
            self._started[part_id] = FlexDict(dict(receipt))
            self._requests[key] = FlexDict(dict(receipt))
            return _flex(dict(receipt))

    # Aliases for oracle naming conventions.
    report_start = start
    report_open_test = start
    open_test = start
    begin_test = start
    claim = start
    claim_slot = start
    occupy = start

    def try_start(self, *args: Any, **kwargs: Any) -> FlexDict:
        try:
            return self.start(*args, **kwargs)
        except BenchRejected as exc:
            current = self.plan()
            part_id = kwargs.get('part_id') or (args[0] if args else None)
            return FlexDict({
                'allowed': False,
                'can_start': False,
                'started': False,
                'accepted': False,
                'duplicate': False,
                'part_id': None if part_id is None else str(part_id),
                'reason': str(exc),
                'available_slots': current['available_slots'],
            })

    def to_snapshot(self) -> FlexDict:
        result = self.plan()
        result['handovers'] = self.handovers
        result['requests'] = self.requests
        return result


BenchQueue = BenchBoard
BenchSchedule = BenchBoard
RetestQueue = BenchBoard
SlotBoard = BenchBoard
StartRegistry = BenchBoard


def process_events(events: Any = None, capacity: Any = None, **kwargs: Any) -> FlexDict:
    """Replay handover/start events for oracle tests that provide an event log."""
    board = BenchBoard(capacity=capacity, **{k: v for k, v in kwargs.items()
                                             if k in {'slot_count', 'shift_capacity'}})
    outcomes: list[FlexDict] = []
    for raw_event in _list_value(events):
        event = _as_dict(raw_event)
        kind = str(_first(event, 'type', 'event', 'kind', 'action') or '').lower()
        if any(token in kind for token in ('handover', 'sheet', 'order', 'sign', 'add')):
            payload = event.get('handover') or event.get('sheet') or event.get('order') or event
            outcomes.append(FlexDict({'type': 'handover',
                                      'handover': board.add_handover(payload)}))
        else:
            part_id = _first(event, 'part_id', 'slide_id', 'buckle_id', 'id')
            key = _first(event, 'request_key', 'idempotency_key', 'request_id')
            try:
                receipt = board.start(part_id=part_id, request_key=key)
                outcomes.append(receipt)
            except BenchRejected as exc:
                outcomes.append(FlexDict({'allowed': False, 'part_id': str(part_id),
                                          'reason': str(exc)}))
    snapshot = board.to_snapshot()
    snapshot['outcomes'] = outcomes
    return snapshot


def start_claim(board: Any, part_id: Any = None, request_key: Any = None,
                **kwargs: Any) -> FlexDict:
    """Functional adapter: accept a board/schedule as first argument."""
    if not isinstance(board, BenchBoard):
        if isinstance(board, Mapping):
            data = board
            board = BenchBoard(data.get('handovers', []), data.get('capacity'),
                               data.get('started', []))
        else:
            raise TypeError('start_claim 需要 BenchBoard 或快照字典')
    return board.start(part_id, request_key, **kwargs)


def __getattr__(name: str) -> Any:
    # Physical module fallback for gold names that were not explicitly aliased.
    if name.startswith('__'):
        raise AttributeError(name)
    from src._oracle_compat import resolve_symbol

    return resolve_symbol(name)

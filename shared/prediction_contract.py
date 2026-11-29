"""Shared, versioned GRV event rules. No network, database or file writes."""
from __future__ import annotations

import calendar
import hashlib
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

CONTRACT_VERSION = 2
GRV_BAND = Decimal('5')
HORIZON_MONTHS = 3
BUSINESS_TZ = timezone(timedelta(hours=8))
DIRECTIONS = ('up', 'down', 'neutral')


def payload_hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
        allow_nan=False, separators=(',', ':')).encode('utf-8')).hexdigest()


def number(value) -> Decimal:
    if isinstance(value, bool):
        raise ValueError('boolean is not an observation')
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError('invalid numeric observation') from exc
    if not result.is_finite():
        raise ValueError('non-finite numeric observation')
    return result


def direction(baseline, value, band=GRV_BAND) -> str:
    base, actual, width = number(baseline), number(value), number(band)
    if width < 0:
        raise ValueError('negative event band')
    if actual > base + width:
        return 'up'
    if actual < base - width:
        return 'down'
    return 'neutral'


def outcome(baseline, value, event_direction, band=GRV_BAND) -> float:
    if event_direction not in DIRECTIONS:
        raise ValueError('unsupported event direction')
    return float(direction(baseline, value, band) == event_direction)


def brier(probability, binary_outcome) -> float:
    p, y = number(probability), number(binary_outcome)
    if not Decimal('0') <= p <= Decimal('1') or y not in (Decimal('0'), Decimal('1')):
        raise ValueError('Brier requires a probability and a binary outcome')
    return float((p - y) ** 2)


def due_at(created_at: datetime, months=HORIZON_MONTHS) -> datetime:
    if created_at.tzinfo is None or isinstance(months, bool) or not isinstance(months, int) or months < 1:
        raise ValueError('aware timestamp and positive calendar horizon required')
    local = created_at.astimezone(BUSINESS_TZ)
    serial = local.year * 12 + local.month - 1 + months
    year, month = divmod(serial, 12)
    month += 1
    day = min(local.day, calendar.monthrange(year, month)[1])
    return local.replace(year=year, month=month, day=day, hour=23, minute=59, second=59, microsecond=0).astimezone(timezone.utc)


def event_statistics(values, baseline, expected_count=None) -> dict:
    observations = [number(value) for value in values]
    if not observations:
        raise ValueError('complete finite MC observations required')
    if expected_count is not None and (isinstance(expected_count, bool) or
                                      not isinstance(expected_count, int) or expected_count < 1):
        raise ValueError('positive integer MC count required')
    if expected_count is not None and len(observations) != expected_count:
        raise ValueError('MC sample count mismatch')
    base = number(baseline)
    counts = {name: 0 for name in DIRECTIONS}
    for value in observations:
        counts[direction(base, value)] += 1
    n = len(observations)
    return {
        'contract_version': CONTRACT_VERSION,
        'metric': 'global_composite',
        'horizon_months': HORIZON_MONTHS,
        'baseline': str(base),
        'band': str(GRV_BAND),
        'sample_count': n,
        'counts': counts,
        'probabilities': {name: counts[name] / n for name in DIRECTIONS},
        'm3_values': [str(value) for value in observations],
    }


def utc_timestamp(value) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if not isinstance(value, datetime):
        raise ValueError('invalid timestamp')
    # tianji_db normalizes legacy DB rows to naive UTC text.
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def validate_prediction(pred) -> dict:
    """Recompute counts and verify stored claim before evaluating a v2 row."""
    meta = pred.get('contract_metadata')
    if (pred.get('contract_version') != CONTRACT_VERSION or not isinstance(meta, dict) or
            pred.get('target_metric') != 'global_composite' or
            pred.get('target_direction') not in DIRECTIONS or
            meta.get('horizon_months') != HORIZON_MONTHS or
            number(meta.get('band')) != GRV_BAND):
        raise ValueError('unsupported or incomplete prediction contract')
    stats = event_statistics(meta.get('m3_values', []), meta.get('baseline'), meta.get('sample_count'))
    agent = meta.get('agent_calibration')
    if (not isinstance(agent, dict) or not agent.get('agents') or
            agent.get('params_hash') != payload_hash(agent['agents']) or
            not isinstance(agent.get('signature'), str) or len(agent['signature']) != 64 or
            meta.get('source_id') != 'macro-sim' or not meta.get('run_id')):
        raise ValueError('missing parameter or source provenance')
    if (meta.get('contract_version') != CONTRACT_VERSION or meta.get('metric') != stats['metric'] or
            meta.get('sample_count') != stats['sample_count'] or
            stats['counts'] != meta.get('counts') or
            number(pred.get('target_threshold')) != number(meta['baseline']) or
            pred.get('b_sample_count') != stats['sample_count'] or
            pred.get('time_horizon') != 'quarterly' or
            utc_timestamp(pred.get('due_at')) != due_at(utc_timestamp(pred.get('created_at')))):
        raise ValueError('prediction contract metadata mismatch')
    for name in DIRECTIONS:
        if number(meta.get('probabilities', {}).get(name)) != number(stats['probabilities'][name]):
            raise ValueError('stored MC probabilities mismatch')
    if (number(pred.get('final_prob')) != number(stats['probabilities'][pred['target_direction']]) or
            number(pred.get('b_prob')) != number(pred.get('final_prob'))):
        raise ValueError('claim probability differs from full MC event count')
    return stats

from datetime import datetime, timezone
from decimal import Decimal

import pytest
from prediction_contract import direction, outcome, brier, due_at, event_statistics


@pytest.mark.parametrize('value,expected', [(45, 'neutral'), (55, 'neutral'),
    ('44.9999999999999999999', 'down'), ('55.0000000000000000001', 'up'), (51, 'neutral')])
def test_strict_event_boundaries(value, expected):
    assert direction(50, value) == expected


def test_one_point_rise_is_not_a_five_point_event():
    y = outcome(60, 61, 'up')
    assert y == 0
    assert brier(1, y) == 1


@pytest.mark.parametrize('created,expected', [
    ('2026-11-29T14:00:00+00:00', '2027-02-28T15:59:59+00:00'),
    ('2027-11-30T01:00:00+00:00', '2028-02-29T15:59:59+00:00'),
    ('2026-08-31T17:00:00+00:00', '2026-12-01T15:59:59+00:00'),
    ('2026-01-31T10:00:00+00:00', '2026-04-30T15:59:59+00:00'),
])
def test_calendar_horizon_and_business_timezone(created, expected):
    assert due_at(datetime.fromisoformat(created)).isoformat() == expected


def test_all_samples_count_even_if_paths_would_be_filtered():
    stats = event_statistics([51] * 96 + [80] * 4, 50, 100)
    assert stats['counts'] == {'up': 4, 'down': 0, 'neutral': 96}
    assert stats['probabilities']['up'] == .04
    assert stats['sample_count'] == 100
    assert sum(stats['probabilities'].values()) == 1


@pytest.mark.parametrize('values,count', [([], 0), ([51], 2), ([float('nan')], 1),
    ([float('inf')], 1), ([True], 1), ([51], True), ([51], -1)])
def test_incomplete_or_invalid_samples_rejected(values, count):
    with pytest.raises(ValueError):
        event_statistics(values, 50, count)


@pytest.mark.parametrize('p,y', [(-.1, 0), (1.1, 1), (float('nan'), 0), (.5, .5), (True, 0)])
def test_invalid_brier_inputs_rejected(p, y):
    with pytest.raises(ValueError):
        brier(p, y)


def test_naive_calendar_start_rejected():
    with pytest.raises(ValueError):
        due_at(datetime(2026, 11, 29))

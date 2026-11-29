import json
import sys
from pathlib import Path
from datetime import datetime, timezone

import pytest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import tianji_verifier as verifier
from prediction_contract import event_statistics, due_at, payload_hash


def prediction(base=60, samples=None, event='up'):
    created = datetime(2026, 8, 31, 17, tzinfo=timezone.utc)
    stats = event_statistics(samples or [80] * 100, base, 100)
    params = {'A1': {'sensitivity': 1, 'threshold': .5, 'magnitude': 1}}
    stats.update(source_id='macro-sim', run_id='test-run',
        agent_calibration={'agents': params, 'params_hash': payload_hash(params), 'signature': 'a'*64})
    return dict(id='test', type='quantitative', contract_version=2, target_metric='global_composite',
        target_direction=event, target_threshold=base, final_prob=stats['probabilities'][event],
        b_prob=stats['probabilities'][event],
        b_sample_count=100, time_horizon='quarterly', created_at=created.isoformat(),
        due_at=due_at(created).isoformat(), contract_metadata=stats)


def write_history(tmp_path, monkeypatch, records):
    path = tmp_path / 'grv_history.jsonl'
    path.write_text('\n'.join(json.dumps(r) for r in records), encoding='utf-8')
    monkeypatch.setattr(verifier, 'GRV_HISTORY_PATH', str(path))


def test_declared_five_point_rise_p1_actual_plus1_is_failure(tmp_path, monkeypatch):
    write_history(tmp_path, monkeypatch, [{'date': '2026-12-01', 'global_composite': 61}])
    result = verifier.verify_quantitative(prediction())
    assert result['outcome_value'] == 61
    assert result['evaluation_metadata']['binary_outcome'] == 0
    assert result['brier_score'] == 1


def test_m3_neutral_not_m24_up(tmp_path, monkeypatch):
    write_history(tmp_path, monkeypatch, [{'date': '2026-12-01', 'global_composite': 51}])
    result = verifier.verify_quantitative(prediction(50, [51]*100, 'neutral'))
    assert result['evaluation_metadata']['binary_outcome'] == 1
    assert result['brier_score'] == 0


def test_stale_or_future_or_nonfinite_observation_is_not_a_due_observation(tmp_path, monkeypatch):
    write_history(tmp_path, monkeypatch, [{'date': '2026-11-30', 'global_composite': 80},
        {'date': '2026-12-02', 'global_composite': 80}, {'date': '2026-12-01', 'global_composite': float('nan')}])
    assert verifier.verify_quantitative(prediction()) is None


def test_latest_business_date_observation_selected_independent_of_file_order(tmp_path, monkeypatch):
    write_history(tmp_path, monkeypatch, [{'updated': '2026-12-01T15:00:00Z', 'global_composite': 61},
        {'updated': '2026-11-30T23:00:00Z', 'global_composite': 80}])
    result = verifier.verify_quantitative(prediction())
    assert result['outcome_value'] == 61
    assert result['evaluation_metadata']['source_sha256']


@pytest.mark.parametrize('field,value', [('contract_version', None), ('contract_version', 99),
    ('final_prob', .5), ('target_threshold', 61), ('target_direction', 'above'),
    ('b_sample_count', 10), ('due_at', '2026-11-30T00:00:00')])
def test_legacy_or_inconsistent_contract_not_scored(tmp_path, monkeypatch, field, value):
    write_history(tmp_path, monkeypatch, [{'date': '2026-12-01', 'global_composite': 80}])
    pred = prediction()
    pred[field] = value
    assert verifier.verify_quantitative(pred) is None


def test_extreme_base_rate_has_no_bss():
    assert verifier._compute_bss([.1]*20, [1]*20) is None

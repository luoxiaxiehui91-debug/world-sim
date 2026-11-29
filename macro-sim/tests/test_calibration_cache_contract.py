import copy
import json
import sys
from pathlib import Path
from datetime import datetime, timedelta, timezone

import pytest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import run
from core import calibrator


def qualified():
    agents = {'A1': {'sensitivity': 1., 'threshold': .5, 'magnitude': 1.}}
    proof={'verdict':'PASS','params_hash':calibrator.snapshot_hash(agents),'signature':'engine-sig',
           'training_rows_hash':'h','seeds':[42,7,123,2024,777],'steps':50,
           'delta_steps':{str(seed):49 for seed in (42,7,123,2024,777)},'baseline_hash':'fixture'}
    return {'score': 70, 'agents': agents, 'params_hash': calibrator.snapshot_hash(agents),
            'independent_probe':proof,
            'calib_steps': 50, 'completed_steps': 50, 'abort_reason': None,
            'quality_status': 'qualified', 'training_window': {'steps': 50, 'rows_hash': 'h'},
            'guards': dict(all_pass=True, **{k: {'pass': True} for k in
                ('A_active', 'B_collapse', 'C_tuning')}),
            'calib_version': calibrator.CACHE_VERSION, 'signature': 'engine-sig',
            'timestamp': datetime.now(timezone.utc).isoformat()}


def test_successful_cache_roundtrip_preserves_guards_and_params(tmp_path):
    path = tmp_path / 'cache.json'
    data = qualified()
    assert calibrator.promote_qualified_cache(path, data)
    loaded = calibrator.load_qualified_cache(path, 'engine-sig', ['A1'])
    assert loaded['guards'] == data['guards']
    assert loaded['agents'] == data['agents']
    assert loaded['_from_cache'] is True
    assert list(tmp_path.glob('*.tmp')) == []


@pytest.mark.parametrize('field,value', [('calib_version', 14), ('calib_version', calibrator.CACHE_VERSION+1),
    ('signature', 'other-engine'), ('guards', {}), ('score', float('nan')),
    ('params_hash', 'changed'), ('agents', {}),
    ('timestamp', '2026-01-01T00:00:00'),
    ('timestamp', (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()),
    ('timestamp', (datetime.now(timezone.utc) - timedelta(days=8)).isoformat())])
def test_unknown_failed_future_stale_or_mismatched_cache_rejected(tmp_path, field, value):
    data = qualified()
    data[field] = value
    path = tmp_path / 'cache.json'
    path.write_text(json.dumps(data), encoding='utf-8')
    assert calibrator.load_qualified_cache(path, 'engine-sig', ['A1']) is None


def test_failed_calibration_cannot_overwrite_last_qualified_file(tmp_path):
    path = tmp_path / 'cache.json'
    calibrator.promote_qualified_cache(path, qualified())
    original = path.read_bytes()
    failed = qualified()
    failed['guards']['A_active']['pass'] = False
    assert not calibrator.promote_qualified_cache(path, failed)
    assert path.read_bytes() == original


def test_atomic_write_failure_keeps_last_qualified_file(tmp_path, monkeypatch):
    path = tmp_path / 'cache.json'
    calibrator.promote_qualified_cache(path, qualified())
    original = path.read_bytes()
    def failed_replace(*args):
        raise OSError('injected rename failure')
    monkeypatch.setattr(calibrator.os, 'replace', failed_replace)
    with pytest.raises(OSError):
        calibrator.promote_qualified_cache(path, qualified())
    assert path.read_bytes() == original
    assert list(tmp_path.glob('*.tmp')) == []


def test_failed_gate_blocks_before_loading_world_or_predicting(tmp_path, monkeypatch):
    from core import world_state, bifurcation
    monkeypatch.setattr(calibrator, 'run_calibration', lambda **kw: {'score': 99, 'guards': {}})
    def forbidden(*args, **kwargs):
        raise AssertionError('downstream must not run after failed gate')
    monkeypatch.setattr(world_state, 'load_from_macro_scan', forbidden)
    monkeypatch.setattr(bifurcation, 'run_prediction', forbidden)
    # Path is resolved relative to /app; use an existing temporary output via patch.
    original_path = run.Path
    monkeypatch.setattr(run, 'Path', lambda p: tmp_path / 'status.json' if p == '/app/output/prediction_status.json' else original_path(p))
    assert run.run_full_simulation()['status'] == 'blocked_calibration'


def test_recent_failure_is_persistent_but_different_engine_is_not_blocked(tmp_path):
    path = tmp_path / 'last_failure.json'
    data = qualified()
    data['guards']['all_pass'] = False
    path.write_text(json.dumps(data), encoding='utf-8')
    assert calibrator.load_recent_failure(path, 'engine-sig')['quality_status'] == 'failed_retry_cooldown'
    assert calibrator.load_recent_failure(path, 'new-engine') is None
    future = datetime.now(timezone.utc) + timedelta(days=2)
    assert calibrator.load_recent_failure(path, 'engine-sig', now=future) is None


def test_unavailable_llm_stops_after_three_calls_and_persists_cooldown(tmp_path, monkeypatch):
    history = [dict(date=f'{2022+i//12:04d}-{i%12+1:02d}', grv=30 + i%2*40,
        grv_energy=20, grv_military=30, grv_trade=30, us_china_grv=50,
        t10y2y=-10, credit_spread=150+i%2*100, dff=5) for i in range(56)]
    monkeypatch.setattr(calibrator, 'load_monthly_history', lambda *a, **kw: history)
    monkeypatch.setattr(calibrator, 'CACHE_PATH', tmp_path / 'cache.json')
    monkeypatch.setattr(calibrator, 'FAILURE_PATH', tmp_path / 'failure.json')
    monkeypatch.setattr(calibrator, 'CALIB_LOG_PATH', tmp_path / 'calibration.jsonl')
    monkeypatch.setattr(calibrator, 'TUNING_STATE_PATH', tmp_path / 'tuning.json')
    calls = []
    def unavailable(*args, diagnostics=None, **kwargs):
        calls.append(1)
        diagnostics['response_valid'] = False
        return []
    monkeypatch.setattr(calibrator, '_call_llm_for_adjustment', unavailable)
    config = str(Path(__file__).resolve().parents[1] / 'config/agents.yaml')
    result = calibrator.run_calibration(config_path=config)
    assert result['quality_status'] == 'llm_unavailable'
    assert result['completed_steps'] < 50
    assert len(calls) == 3
    assert not calibrator.CACHE_PATH.exists()
    assert calibrator.FAILURE_PATH.exists()
    again = calibrator.run_calibration(config_path=config)
    assert again['quality_status'] == 'failed_retry_cooldown'
    assert len(calls) == 3

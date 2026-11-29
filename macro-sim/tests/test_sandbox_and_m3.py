import sys
from pathlib import Path
import pytest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import run
from core import bifurcation, llm_client, world_state
from runtime_mode import sandbox, is_sandbox


def world():
    return world_state.MacroWorldState(vix=20, vix_baseline=20, grv=50, grv_baseline=50,
        grv_energy=20, grv_energy_baseline=20, grv_military=30, grv_trade=30,
        us_china_grv=50, t10y2y=-10, credit_spread=250, dff=5, situation_level=2)


def test_real_prediction_pipeline_uses_m3_before_clustering(monkeypatch):
    def history(self):
        return [dict(cycle=i, grv=51 if i < 3 else 80, market_sentiment=0,
                     credit_spread=250, actions={}) for i in range(24)]
    monkeypatch.setattr(bifurcation.MacroSimModel, 'run', history)
    with sandbox():
        paths = bifurcation.run_prediction(world(), {},
            n_runs=100, config_path=str(Path(__file__).resolve().parents[1] / 'config/agents.yaml'))
    assert paths[0].final_grv_mean == 80
    assert paths[0].grv_contract_statistics['counts'] == {'up': 0, 'down': 0, 'neutral': 100}


def test_sandbox_blocks_nested_llm_accounting_and_pg_connections(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('sandbox must never resolve a live client')
    monkeypatch.setattr(llm_client, '_resolve_client', forbidden)
    monkeypatch.setattr(llm_client, '_platform_of', forbidden)
    with sandbox():
        assert llm_client.call_llm('test') == ''
        assert llm_client.record_llm_usage('sim_mc') is None
        with pytest.raises(RuntimeError, match='sandbox'):
            run._pg_conn()
        assert run._archive_to_tianji(None, [], {}, '', 2, None)['status'] == 'sandbox'
    assert is_sandbox() is False


def test_predict_only_has_separate_artifacts_and_no_archive_or_notification(tmp_path, monkeypatch):
    monkeypatch.setattr(run, 'REPORT_DIR', tmp_path / 'production')
    monkeypatch.setattr(run, 'SANDBOX_DIR', tmp_path / 'sandbox')
    monkeypatch.setattr(world_state, 'load_from_macro_scan',
                        lambda **kw: world())
    def prediction(**kwargs):
        assert is_sandbox()
        assert kwargs['calibrated_agent_params'] == {}
        return []
    monkeypatch.setattr(bifurcation, 'run_prediction', prediction)
    def report(*args, **kwargs):
        output = run._report_dir()
        output.mkdir(parents=True)
        target = output / 'sandbox.md'
        target.write_text('sandbox', encoding='utf-8')
        return target
    monkeypatch.setattr(run, '_write_report', report)
    def forbidden(*args, **kwargs):
        raise AssertionError('predict-only must not call archive/notification')
    monkeypatch.setattr(run, '_archive_to_tianji', forbidden)
    monkeypatch.setattr(run, '_send_ntfy', forbidden)
    result = run.run_predict_only()
    assert result['status'] == 'sandbox'
    assert not (tmp_path / 'production').exists()
    assert (tmp_path / 'sandbox/sandbox.md').exists()
    assert len(list((tmp_path / 'sandbox').glob('*_grv_traj.json'))) == 1

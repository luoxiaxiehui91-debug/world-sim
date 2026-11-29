import copy
import json
import sys
from pathlib import Path
from types import SimpleNamespace as Obj
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from core import calibrator as cal, llm_client as llm, bifurcation as bif
from core.agents.base import AgentParams
from runtime_mode import sandbox
import random

class Stream:
    def __init__(self,chunks):self.chunks=chunks;self.closed=False
    def __iter__(self):return iter(self.chunks)
    def close(self):self.closed=True

def chunk(content=None,reasoning=None,finish=None,usage=None):
    return Obj(choices=[Obj(delta=Obj(content=content,reasoning_content=reasoning),finish_reason=finish)],usage=usage)

def setup_client(monkeypatch,response):
    requests=[]
    def create(**kwargs):requests.append(kwargs);return response
    client=Obj(chat=Obj(completions=Obj(create=create)))
    monkeypatch.setattr(llm,'_resolve_client',lambda usage:(client,'mock'))
    monkeypatch.setattr(llm,'_platform_of',lambda usage:'mock')
    monkeypatch.setattr(llm,'record_llm_usage',lambda *a,**kw:None)
    return requests

def test_stream_returns_complete_content_and_excludes_reasoning(monkeypatch):
    response=Stream([chunk(reasoning='thinking'),chunk('[{"agent":"A2",'),
                     chunk('"param":"threshold","new":0.6}]',finish='stop')])
    requests=setup_client(monkeypatch,response)
    elapsed=iter([0.,0.,0.,.4,39.,40.,40.,40.])
    monkeypatch.setattr(llm.time,'monotonic',lambda:next(elapsed,40.))
    diag={}
    value=llm.call_llm('test',max_retries=1,stream=True,total_timeout=180,diagnostics=diag)
    assert json.loads(value)[0]['new']==.6
    assert 'thinking' not in value
    assert diag['reasoning_chars']==8 and diag['finish_reason']=='stop'
    assert response.closed and requests[0]['stream'] is True
    assert requests[0]['timeout'] == 90.0

def test_total_deadline_closes_stream_and_returns_failure(monkeypatch):
    response=Stream([chunk('unfinished')])
    requests=setup_client(monkeypatch,response)
    elapsed=iter([0.,0.,0.,181.,181.,181.,181.])
    monkeypatch.setattr(llm.time,'monotonic',lambda:next(elapsed,181.))
    diag={}
    assert llm.call_llm('test',stream=True,total_timeout=180,max_retries=1,diagnostics=diag)==''
    assert diag['error_type']=='TimeoutError'
    assert response.closed and len(requests)==1
    assert diag['stage']=='stream'

def test_stream_without_final_marker_is_not_success(monkeypatch):
    response=Stream([chunk('[]')])
    setup_client(monkeypatch,response)
    assert llm.call_llm('test',stream=True,max_retries=1)==''
    assert response.closed

def test_json_reason_brackets_do_not_truncate_adjustments():
    diag={}
    fence=chr(96)*3
    raw=fence+'json\n[{"agent":"A2","param":"threshold","new":0.6,"reason":"[收紧]方向"}]\n'+fence
    result=cal._parse_adjustments(raw,{'A2':{}},{},diag)
    assert result[0]['reason']=='[收紧]方向'
    assert diag['response_valid'] is True

@pytest.mark.parametrize('inst',[
    {'agent':'UNKNOWN','param':'threshold','new':.5},
    {'agent':'A2','param':'threshold','new':True},
    {'agent':'A2','param':'threshold','new':1.1},
    {'agent':'A2','param':'magnitude','new':float('nan')},
    {'agent':'A2','param':'internal_factions.missing.weight','new':.4},
])
def test_unsupported_adjustments_do_not_count_as_valid_response(inst):
    diag={}
    assert cal._parse_adjustments(json.dumps([inst]),{'A2':{}},{},diag)==[]
    assert diag['response_valid'] is False

def test_configured_magnitude_outside_generic_range_is_preserved_in_cache(tmp_path):
    config=str(Path(__file__).resolve().parents[1]/'config/agents.yaml')
    agents,_=cal.load_agents(config)
    states=cal._agent_state_snapshot(agents,{})
    assert states['A13']['magnitude']==2.5
    assert cal._valid_params(states,agents)
    bad=copy.deepcopy(states);bad['A13']['magnitude']=2.6
    assert not cal._valid_params(bad,agents)
    from test_calibration_cache_contract import qualified
    result=qualified()
    result.update(agents=states,params_hash=cal.snapshot_hash(states),configured_agent_params=cal._agent_state_snapshot(agents))
    path=tmp_path/'cache.json'
    result['independent_probe']['params_hash']=result['params_hash']
    assert cal.promote_qualified_cache(path,result)
    restored=cal.load_qualified_cache(path,'engine-sig',agents)
    assert restored['agents']['A13']['magnitude']==2.5

def test_partial_run_cannot_be_qualified_even_if_flags_say_pass():
    from test_calibration_cache_contract import qualified
    result=qualified();result['completed_steps']=14
    assert not cal.calibration_is_qualified(result)

def test_faction_override_survives_month_reload_and_is_snapshotted():
    agent=Obj(params=AgentParams(),soul={'internal_factions':{'risk':{'weight':.45}}})
    overrides={'A2':{'risk':.3}}
    cal._restore_faction_overrides({'A2':agent},overrides)
    agent.soul={'internal_factions':{'risk':{'weight':.45}}}
    cal._restore_faction_overrides({'A2':agent},overrides)
    state=cal._agent_state_snapshot({'A2':agent},overrides)
    assert agent.soul['internal_factions']['risk']['weight']==.3
    assert state['A2']['faction_weights']=={'risk':.3}

def test_prediction_consumes_calibrated_faction_override(monkeypatch):
    config=str(Path(__file__).resolve().parents[1]/'config/agents.yaml')
    agents,_=cal.load_agents(config)
    faction=next(iter(agents['A1'].soul['internal_factions']))
    def history(model):
        assert model.agents['A1'].soul['internal_factions'][faction]['weight']==.23
        return [dict(cycle=i,grv=51,market_sentiment=0,credit_spread=250,actions={}) for i in range(24)]
    monkeypatch.setattr(bif.MacroSimModel,'run',history)
    from test_sandbox_and_m3 import world
    with sandbox():
        paths=bif.run_prediction(world(),{'A1':{'sensitivity':1,'threshold':.5,'magnitude':1,
            'faction_weights':{faction:.23}}},n_runs=10,config_path=config)
    assert paths[0].grv_contract_statistics['sample_count']==10


def test_full_soul_sensitivity_cancels_and_is_not_offered_for_tuning():
    config=str(Path(__file__).resolve().parents[1]/'config/agents.yaml')
    agents,_=cal.load_agents(config)
    agent=agents['A3']
    outputs=[]
    for value in (.1, 2.):
        agent.params.sensitivity=value
        random.seed(42)
        outputs.append([agent._decide_soul({'grv_stress':.7,'market_sentiment':-.5}) for _ in range(50)])
    assert [d.action for d in outputs[0]] == [d.action for d in outputs[1]]
    for a,b in zip(*outputs):
        assert a.evidence['faction_weights']==b.evidence['faction_weights']
    controls=cal._calibration_controls(agents)
    assert 'sensitivity' not in controls['A3'] and 'threshold' not in controls['A3']
    assert 'sensitivity' in controls['A2'] and 'threshold' in controls['A2']
    diag={}
    raw=json.dumps([{'agent':'A3','param':'sensitivity','new':.5}])
    assert cal._parse_adjustments(raw,cal._agent_state_snapshot(agents),{},diag,controls)==[]
    assert diag['response_valid'] is False


def test_declared_faction_range_is_enforced():
    config=str(Path(__file__).resolve().parents[1]/'config/agents.yaml')
    agents,_=cal.load_agents(config)
    controls=cal._calibration_controls(agents)
    params=cal._agent_state_snapshot(agents)
    raw=json.dumps([{'agent':'A1','param':'internal_factions.hawk.weight','new':.8}])
    diag={}
    assert cal._parse_adjustments(raw,params,{'A1':['hawk']},diag,controls)==[]
    raw=json.dumps([{'agent':'A1','param':'internal_factions.hawk.weight','new':.3}])
    assert len(cal._parse_adjustments(raw,params,{'A1':['hawk']},diag,controls))==1


def test_numeric_adjustment_matches_serialized_prediction_state():
    raw=json.dumps([{'agent':'A2','param':'threshold','new':.44444}])
    parsed=cal._parse_adjustments(raw,{'A2':{}},{})
    params=AgentParams()
    params.threshold=parsed[0]['new']
    assert params.threshold == params.to_dict()['threshold'] == .444


def test_invalid_adjustment_responses_are_not_reported_as_api_unavailable(monkeypatch,tmp_path):
    config=str(Path(__file__).resolve().parents[1]/'config/agents.yaml')
    history=[{'date':f'{2022+i//12}-{i%12+1:02d}','grv':50.+(i%3-1)*20,
              'credit_spread':250.+(-1)**i*20,'t10y2y':-10.,'dff':4.,'vix':18.,
              'grv_energy':50.,'grv_military':50.,'grv_trade':50.,'us_china_grv':50.} for i in range(56)]
    monkeypatch.setattr(cal,'load_monthly_history',lambda *a,**kw:history)
    monkeypatch.setattr(cal,'calibration_signature',lambda *a,**kw:'test')
    for name in ('CACHE_PATH','FAILURE_PATH','CALIB_LOG_PATH','TUNING_STATE_PATH'):
        monkeypatch.setattr(cal,name,tmp_path/(name+'.json'))
    def invalid(*a,**kw):
        kw['diagnostics'].update(response_valid=False,parse_error='no_supported_adjustment')
        return []
    monkeypatch.setattr(cal,'_call_llm_for_adjustment',invalid)
    result=cal.run_calibration(config_path=config,force_recalibration=True)
    assert result['abort_reason']=='invalid_calibration_response'
    assert result['quality_status']=='invalid_calibration_response'
    assert result['llm_calls']==3 and result['completed_steps']<50
    assert not cal.calibration_is_qualified(result)


@pytest.mark.parametrize('field,value',[
    ('verdict','FAIL'),('params_hash','other'),('signature','other'),
    ('training_rows_hash','other'),('seeds',[42]),('steps',25),('delta_steps',{}),('baseline_hash',None),
])
def test_independent_acceptance_proof_must_pass_and_bind_exact_state(field,value):
    from test_calibration_cache_contract import qualified
    result=qualified()
    assert cal.calibration_is_qualified(result)
    result['independent_probe'][field]=value
    assert not cal.calibration_is_qualified(result)


def test_training_score_and_guards_without_probe_cannot_qualify():
    from test_calibration_cache_contract import qualified
    result=qualified();result.pop('independent_probe')
    assert cal._basic_calibration_is_qualified(result)
    assert not cal.calibration_is_qualified(result)


def test_missing_frozen_baseline_fails_independent_acceptance(monkeypatch,tmp_path):
    from test_calibration_cache_contract import qualified
    monkeypatch.setattr(cal,'PROBE_BASELINE_PATH',tmp_path/'missing-baseline.json')
    monkeypatch.setattr(cal,'CACHE_PATH',tmp_path/'cache.json')
    proof=cal._run_independent_acceptance(qualified(),'unused','unused','unused')
    assert proof['verdict']=='FAIL' and 'baseline unavailable' in proof['error']


def test_fixed_state_probe_and_ease_capability_use_calibrated_state(monkeypatch,tmp_path):
    config=str(Path(__file__).resolve().parents[1]/'config/agents.yaml')
    history=[{'date':f'{2022+i//12}-{i%12+1:02d}','grv':50.+(i%3-1)*20,
              'credit_spread':250.+(-1)**i*20,'t10y2y':-10.,'dff':4.,'vix':18.,
              'grv_energy':50.,'grv_military':50.,'grv_trade':50.,'us_china_grv':50.} for i in range(56)]
    monkeypatch.setattr(cal,'load_monthly_history',lambda *a,**kw:history)
    monkeypatch.setattr(cal,'PROBE_PATH',tmp_path/'probe.json')
    observed=[]
    original=cal.MacroSimModel
    class Recording(original):
        def step(self,*a,**kw):
            observed.append((self.agents['A2'].params.threshold,
                self.agents['A1'].soul['internal_factions']['hawk']['weight']))
            return super().step(*a,**kw)
    monkeypatch.setattr(cal,'MacroSimModel',Recording)
    params={'A2':{'sensitivity':1.,'threshold':.444,'magnitude':.25},
            'A1':{'sensitivity':1.,'threshold':.5,'magnitude':1.,'faction_weights':{'hawk':.23}}}
    with sandbox():
        probe=cal.run_probe(config_path=config,calibrated_agent_params=params)
    assert len(observed)==100 and all(pair==(.444,.23) for pair in observed)
    assert probe['n_delta_steps']==49 and probe['training_rows_hash']==cal.snapshot_hash(history[-50:])
    params['A2']['threshold']=.3
    with sandbox():
        ease=cal._run_ease_probe(history,history[0],50,config,calibrated_agent_params=params)
    assert ease['layer1_pass'] is False and ease['gate']=='FAIL'

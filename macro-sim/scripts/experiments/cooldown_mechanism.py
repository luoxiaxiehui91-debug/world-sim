"""Isolated mechanism experiment; never promotes parameters or changes production code.

Uses the existing 50-month probe and unmodified five-seed R4 acceptance. Inputs,
parameters, candidate fingerprint and traces are persisted in an owned output.
"""
import hashlib,json,os,sys
from pathlib import Path
sys.path.insert(0,'/app')
from core import calibrator as cal
from core import llm_client
from scripts import run_probe_acceptance as acceptance
from runtime_mode import sandbox

VARIANTS=('baseline','hold-only','monthly-ease','combined')
OriginalModel=cal.MacroSimModel

def make_model(variant,trace):
    assert variant in VARIANTS
    class ExperimentModel(OriginalModel):
        def step(self,*args,**kwargs):
            agent=self.agents['A2']
            before={'cycle':self.world.cycle,'ease':getattr(agent,'_ease_cooldown',0),
                'activation':agent.activation_countdown}
            snapshot=super().step(*args,**kwargs)
            action=snapshot.get('actions',{}).get('A2','NO_ACTION')
            decided='A2' in self.decision_trace[-1]
            if variant in ('hold-only','combined') and decided and action=='HOLD':
                agent.activation_countdown=0
            # Preserve TWO complete following monthly steps. Do not decrement the
            # newly reset counter in the EASE month; update even when not activated.
            if variant in ('monthly-ease','combined') and action!='EASE_CREDIT' and before['ease']>0:
                agent._ease_cooldown=max(0,before['ease']-1)
            before.update(action=action,decided=decided,after_ease=getattr(agent,'_ease_cooldown',0),
                after_activation=agent.activation_countdown)
            trace.append(before)
            return snapshot
    return ExperimentModel

def timing_fixture(variant):
    """Counter example plus unchanged two-month anti-flip boundary."""
    from core.world_state import make_world_from_history_row
    rows={'date':'2022-01','grv':80.,'grv_energy':50.,'grv_military':.5,'grv_trade':.5,
        'us_china_grv':50.,'t10y2y':-10.,'credit_spread':400.,'dff':5.}
    def model():
        agents,_=cal.load_agents('/app/config/agents.yaml')
        for agent in agents.values():agent.activation_prob=0.
        agents['A2']._ease_cooldown=2
        return make_model(variant,[])(make_world_from_history_row(rows,rows),agents=agents,use_llm=False)
    quiet=model();values=[]
    with sandbox():
        for _ in range(3):quiet.step();values.append(quiet.agents['A2']._ease_cooldown)
    assert values==([1,0,0] if variant in ('monthly-ease','combined') else [2,2,2])
    forced=model();actions=[]
    with sandbox():
        for _ in range(3):
            forced.agents['A2'].forced_activate=True
            actions.append(forced.step()['actions']['A2'])
    assert actions[:2]==['HOLD','HOLD'] and actions[2]=='TIGHTEN_CREDIT',actions
    return {'nonactivated_counter_sequence':values,'forced_decision_sequence':actions,
        'two_following_months_block_tighten':True}

def main():
    state,variant,window=sys.argv[1:4]
    assert state in ('default','production','high-score') and window in ('latest','holdout','previous-month')
    assert variant in VARIANTS
    out=Path('/app/output');out.mkdir(parents=True,exist_ok=True)
    baseline=out/'baseline_v2030b.json'
    assert baseline.is_file() and baseline.stat().st_size>0
    assert os.environ.get('NTFY_URL','')==''
    def forbidden(*args,**kwargs):raise AssertionError('Offline experiment attempted an LLM call')
    llm_client.call_llm=forbidden
    params=None if state=='default' else json.loads(Path('/params',state+'.json').read_text())['agents']
    agents,_=cal.load_agents('/app/config/agents.yaml')
    if params is not None:assert cal._valid_params(params,agents)
    fixture=timing_fixture(variant)
    # Research-only cache epoch. No cache load/write or production promotion occurs.
    cal.CACHE_VERSION=20
    source_hash=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    metadata={'state':state,'variant':variant,'window':window,'base_engine_cache_version':19,
        'experimental_cache_version':20,'candidate_source_hash':source_hash,
        'production_eligible':False,'timing_fixture':fixture,'params_hash':cal.snapshot_hash(params or cal._agent_state_snapshot(agents)),
        'baseline_hash':hashlib.sha256(baseline.read_bytes()).hexdigest()}
    summaries=[];windows=[]
    for seed in acceptance.SEEDS:
        trace=[];cal.MacroSimModel=make_model(variant,trace)
        cal.PROBE_PATH=out/f'calib_probe_seed{seed}_{acceptance.ARTIFACT_TAG}.json'
        with sandbox():probe=cal.run_probe(seed=seed,probe_steps=50,calibrated_agent_params=params)
        assert probe['n_delta_steps']==49 and len(trace)==100
        windows.append(probe['training_rows_hash'])
        steps=probe['steps'];main_trace=trace[:50]
        decisions=[(step['i'],step['a2_action']) for step in steps]
        flips=sum(action=='TIGHTEN_CREDIT' and any(0<i-j<=2 and a=='EASE_CREDIT' for j,a in decisions)
                  for i,action in decisions)
        pv=probe['per_var']['bank_credit_tightening']
        summaries.append({'seed':seed,'weighted':probe['weighted_consistency_exact'],
            'credit_active':pv['active_rate'],'credit_silence':pv['silence_frac'],'credit_n':pv['n_active'],
            'credit_consistency':pv['consistency_rate_exact'],'ease_gate':probe['ease_probe']['gate'],
            'ease_to_tighten_within_two_months':flips,
            'ease_stalled_while_inactive':sum(r['ease']>0 and not r['decided'] and r['after_ease']==r['ease'] for r in main_trace)})
        (out/f'timing_trace_seed{seed}.json').write_text(json.dumps(main_trace,indent=2),encoding='utf-8')
    assert len(set(windows))==1
    metadata['training_rows_hash']=windows[0]
    history=cal.load_monthly_history('/app/macro_data/grv_history.jsonl','/app/macro_data/fred_history',months=56)[-50:]
    metadata['training_window']={'start':history[0]['date'],'end':history[-1]['date'],'steps':len(history)}
    # Existing CLI reads these artifacts and the real frozen baseline unchanged.
    sys.argv=['run_probe_acceptance','--read-only','--out-dir',str(out)]
    status=acceptance.main()
    verdict=json.loads((out/'acceptance_v2033.json').read_text())
    metadata.update(r4_verdict=verdict['verdict'],acceptance_exit=status,
        acceptance_hash=hashlib.sha256((out/'acceptance_v2033.json').read_bytes()).hexdigest(),
        merged=verdict['merged'],failures=verdict['failures'],r4d_rollback=verdict['r4d_rollback'],per_seed=summaries)
    (out/'experiment_summary.json').write_text(json.dumps(metadata,ensure_ascii=False,indent=2),encoding='utf-8')
    print('[EXPERIMENT_COMPLETE] '+json.dumps({'state':state,'variant':variant,'window':window,
        'verdict':verdict['verdict'],'per_seed':summaries},ensure_ascii=False))
    return 0

if __name__=='__main__':raise SystemExit(main())

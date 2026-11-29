import json
import sys
from pathlib import Path
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'核心代码'))
import rag_engine as rag
import llm_usage

class Response:
    def __init__(self,items):self.items=items
    def __enter__(self):return self
    def __exit__(self,*a):return False
    def read(self):return json.dumps({'data':self.items}).encode()

def response(monkeypatch,items):
    monkeypatch.setattr(llm_usage,'get_secret',lambda *a:'test-key')
    monkeypatch.setattr(llm_usage,'resolve_embedding',lambda:None)
    monkeypatch.setattr(rag,'fallback_embedding_model',lambda:'test-model')
    monkeypatch.setattr(rag.urllib.request,'urlopen',lambda *a,**kw:Response(items))

def test_embedding_order_matches_document_order(monkeypatch):
    response(monkeypatch,[{'index':1,'embedding':[2.]},{'index':0,'embedding':[1.]}])
    assert rag._get_embeddings_batch(['first','second'])==[[1.],[2.]]

@pytest.mark.parametrize('items',[
    [{'index':0,'embedding':[1.]},{'index':0,'embedding':[2.]}],
    [{'index':0,'embedding':[1.]}],
    [{'index':0,'embedding':[1.]},{'index':2,'embedding':[2.]}],
])
def test_incomplete_or_duplicate_embedding_response_is_failure(monkeypatch,items):
    response(monkeypatch,items)
    assert rag._get_embeddings_batch(['first','second'])==[]

@pytest.mark.parametrize('chunks,metas',[( [], [] ),(['text'],[]),(['one','two'],[{}])])
def test_invalid_input_preserves_index_without_opening_database(monkeypatch,chunks,metas):
    monkeypatch.setattr(rag,'_get_pg_conn',lambda:pytest.fail('must preserve existing index without opening PG'))
    assert rag._build_index_pg(chunks,metas)==0

def test_monthly_china_data_uses_existing_adapter_and_extracts_numeric_values(monkeypatch):
    import fetch_china_data_akshare as adapter
    import update_kb_numbers as updater
    values={'pmi_mfg':51.,'cpi':0.,'ppi':None,'gdp_growth':3.2,'m2_growth':8.}
    calls=[]
    def fetch(key):
        calls.append(key)
        return '2026-10-01',values[key]
    monkeypatch.setattr(adapter,'fetch_china_akshare',fetch)
    assert updater.fetch_china_data()==values
    assert calls==list(values)

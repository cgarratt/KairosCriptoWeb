"""Synthetic tests; no account data, no orders, no network."""
import pytest
from test_google_sheets_master import fake_master
from google_sheets_master import SHEETS, parse_master, SheetDataError
from unified_balancer import consolidate
from portfolio_unrealized import portfolio_allocation
from custody_balancer import compare_custody
from pathlib import Path
from jinja2 import Environment, FileSystemLoader

TARGETS={'BTC':.30,'ETH':.15,'SOL':.15,'LINK':.10,'HYPE':.10,'ONDO':.10,'PUMPFUN':.10}
def portfolio7():
    raw=fake_master()
    for r in raw[SHEETS['positions']][1:]:
        t=r[0]
        if t in TARGETS:
            r[2]='T1' if t in ('BTC','ETH','SOL') else 'T2'
            r[3]=TARGETS[t]
            if t=='BTC': r[4:7]=[1,0,0]
        else:
            r[2]='RETIRADO'; r[3:10]=[0]*7; r[13]=0
    for r in raw[SHEETS['control']]:
        if r[0]=='Costo abierto cripto': r[1]=7
    for r in raw[SHEETS['validation']]:
        if r[0]=='12 tokens Kairos presentes': r[0]='7 tokens activos y 5 retirados'
    for r in raw[SHEETS['custody']]:
        if r[0]=='T2': r[1:4]=[0,.7,.3]
    for k,v in [('ACTIVE_TOKEN_COUNT',7),('TIER_1_TARGET',.6),('TIER_2_TARGET',.4)]:
        raw[SHEETS['parameters']].append(['PORTAFOLIO',k,v,'number','','APROBADO','OPERATIVO','TEST'])
    return raw

def test_master_7_and_archive():
    s=parse_master(portfolio7())
    assert s['portfolio7'] and set(s['active_tokens'])==set(TARGETS)
    assert len(s['tokens'])==12
    assert s['custody_policy']['T2']==[0,.7,.3]

def test_invalid_and_draft():
    raw=portfolio7()
    for r in raw[SHEETS['control']]:
        if r[0]=='estado_publicacion': r[1]='BORRADOR'
    with pytest.raises(SheetDataError,match='PUBLICADO'): parse_master(raw)
    raw=portfolio7()
    for r in raw[SHEETS['positions']]:
        if r[0]=='BTC': r[4:7]=[.7,0,.3]
    with pytest.raises(SheetDataError,match='100% HODL'): parse_master(raw)

def scenario(cash):
    rows=[]
    for token,val in zip(('BTC','ETH','SOL','LINK','HYPE','ONDO','PUMP'),(30,15,15,5,20,1,14)):
        target=TARGETS['PUMPFUN' if token=='PUMP' else token]
        rows.append(dict(token=token,tier='T1' if token in ('BTC','ETH','SOL') else 'T2',price=1,units=val,value=val,target=target,weight=val/100,drift_pp=val-target*100,exchange_units=0 if token=='BTC' else val*.5,hodl_units=val if token=='BTC' else 0,core_units=0 if token=='BTC' else val*.5,reserved_sell_units=0))
    state={'portfolio7':True,'parameters':{},'custody_policy':{'T1':[.4,.3,.3],'T2':[0,.7,.3]},'snapshot':{'liquidity_venues_USDT':{'Binance':cash,'KuCoin':90,'Quantfury':10},'trading_real_fixed_USDT':10}}
    return rows, state

def test_binance_only_and_custody_cap():
    rows,state=scenario(3)
    p=consolidate(rows,10,1,state)
    assert p['reserve']==3
    assert not any(s['token'] in ('BTC','HYPE') for s in p['sells'])
    assert all(s['units']<=14*.3 for s in p['sells'])
    assert all(s['venue']=='Binance' for s in p['sells']+p['buys']+p['conditional_buys'])
    rows,state=scenario(0)
    assert not consolidate(rows,10,1,state)['buys']
    expected={r['token'] for r in rows}
    assert len(portfolio_allocation(rows,0,expected_tokens=expected)['items'])==8
    with pytest.raises(ValueError): portfolio_allocation(rows[:-1],0,expected_tokens=expected)

def test_web_pwa_same_policy():
    rows,state=scenario(3)
    p=consolidate(rows,10,1,state)
    env=Environment(loader=FileSystemLoader(Path(__file__).resolve().parents[1]/'templates'),autoescape=True)
    env.globals.update(url_for=lambda *a,**k:'/', request=type('Request',(),{'path':'/pwa/balancer'}))
    for name in ('balancer.html','pwa/balancer.html'):
        html=env.get_template(name).render(payload=p)
        assert 'Portfolio 7' in html and 'Binance como Exchange' in html

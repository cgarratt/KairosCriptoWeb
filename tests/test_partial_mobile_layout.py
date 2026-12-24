from pathlib import Path
from jinja2 import Environment, DictLoader, StrictUndefined

ROOT=Path(__file__).resolve().parents[1]

def template():
    source=(ROOT/'templates/partial_portfolio.html').read_text()
    base='{% block head %}{% endblock %}{% block content %}{% endblock %}'
    return source,Environment(loader=DictLoader({'base.html':base,'partial_portfolio.html':source}),autoescape=True).get_template('partial_portfolio.html')

def sample(valued=True):
    rows=[dict(token=t,tier='T1' if i<3 else 'T2',units=1,weight=w,target=w,status='NEUTRAL',price=w*100000,value=w*100000,as_of='2026-12-24',hodl_units=1 if i==0 else 0,core_units=0 if i==0 else .7,exchange_units=0 if i==0 else .3) for i,(t,w) in enumerate(zip(('BTC','ETH','SOL','LINK','HYPE','ONDO','PUMP'),(.3,.15,.15,.1,.1,.1,.1)))]
    if not valued:
        for r in rows:
            for key in ('price','value','weight','status'):r.pop(key)
    return rows

def render(balance=False,valued=True,plan=None):
    return template()[1].render(balance=balance,preview=dict(case='TEST',comment='TEST',cost=80000,cash=0),rows=sample(valued),total=100000 if valued else None,observed='2026-12-24T15:40:21+00:00' if valued else None,request=dict(path='/pwa/balancer' if balance else '/pwa/portafolio'),plan=plan,custody=None)

def test_mobile_grid_privacy_and_collapsed_details():
    source,_=template()
    assert 'grid-template-columns:minmax(0,1fr)' in source
    assert '@media(max-width:820px)' in source and 'td[data-label]::before' in source
    assert 'data-private="units"' in source and 'data-private="money"' in source
    html=render()
    assert 'NO CERTIFICADO' in html and 'data-publication="BORRADOR"' in html
    assert html.count('data-summary-token=')==7
    assert 'data-allocation-chart' in html and 'data-custody-chart' in html
    assert 'conic-gradient(' in html and 'data-partial-balancer' not in html
    assert '<details class="panel partial-detail">' in html and '<details open' not in html
    assert 'data-label="Unidades"' in html and 'data-label="HODL"' in html

def test_missing_spot_no_fabricated_chart():
    html=render(valued=False)
    assert 'Distribución actual N/D' in html and 'conic-gradient(' not in html
    assert html.count('data-summary-token=')==7

def test_balancer_separate_and_protected():
    plan=dict(sells=[],conditional_buys=[],sale_total=0,buy_total=0,remaining_budget=0,final_weights=[dict(token=r['token'],post=r['weight']) for r in sample()])
    html=render(balance=True,plan=plan)
    assert 'data-partial-balancer' in html and 'data-weight-chart' in html
    assert 'data-allocation-chart' not in html and 'Sin movimientos elegibles.' in html
    assert 'Acumulación BTC: N/D' in html and 'HYPE: venta/rotación bloqueada' in html
    assert 'Posterior 30.00%' in html and 'NO CERTIFICADO' in html

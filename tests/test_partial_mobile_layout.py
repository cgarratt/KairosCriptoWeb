from pathlib import Path
from jinja2 import Environment, DictLoader

ROOT=Path(__file__).resolve().parents[1]

def test_mobile_grid_and_labels():
    source=(ROOT/'templates/partial_portfolio.html').read_text()
    assert 'grid-template-columns:minmax(0,1fr)' in source
    assert '.partial-page>*{min-width:0;max-width:100%}' in source
    assert '@media(max-width:820px)' in source
    assert 'td[data-label]::before' in source
    for field in ('Tier','Unidades','Spot USDT','Valor USDT','Peso','Meta','Estado','Corte declarado','HODL','Core','Exchange','Meta H/C/E','Lado','Unidades hipotéticas','USDT brutos','Peso actual','Objetivo','Peso simulado','Origen','Destino'):
        assert 'data-label="'+field+'"' in source
    assert 'data-private="units"' in source
    assert 'data-private="money"' in source

def test_partial_render_keeps_inventory_and_no_certification():
    source=(ROOT/'templates/partial_portfolio.html').read_text()
    base='{% block head %}{% endblock %}{% block content %}{% endblock %}'
    env=Environment(loader=DictLoader({'base.html':base,'partial_portfolio.html':source}),autoescape=True)
    rows=[dict(token='BTC',tier='T1',units=1,price=50000,value=50000,weight=.30,target=.30,status='NEUTRAL',as_of='2026-12-24',hodl_units=1,core_units=0,exchange_units=0)]
    html=env.get_template('partial_portfolio.html').render(balance=True,preview=dict(case='TEST',comment='TEST',cost=1,cash=0),rows=rows,total=50000,observed='TEST',request=dict(path='/pwa/balancer'),plan=None,custody=None)
    assert 'NO CERTIFICADO' in html and 'data-publication="BORRADOR"' in html
    assert 'data-label="Unidades"' in html and 'data-label="HODL"' in html
    assert 'data-private="units"' in html and 'data-private="money"' in html
    assert 'Acumulación BTC: N/D' in html

"""Synthetic numerical and HTML regression tests: never screenshot-derived balances."""
import math
from pathlib import Path
import sys
from jinja2 import Environment, FileSystemLoader
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from portfolio_unrealized import summarize_unrealized

ROOT=Path(__file__).resolve().parents[1]


def synthetic_rows():
    return [
        {'token': 'BTC', 'units': 2.0, 'price': 120, 'avg_cost': 100},
        {'token': 'ETH', 'units': 4.0, 'price': 40, 'avg_cost': 50},
        {'token': 'SOL', 'units': 0.0, 'price': 80, 'avg_cost': None},
    ]


def test_unrealized_signs_and_cash_not_counted():
    report=summarize_unrealized(synthetic_rows())
    assert report['status']=='OK'
    assert [x['token'] for x in report['items']]==['BTC','ETH','SOL']
    assert [x['pnl_usdt'] for x in report['items']]==[40.0,-40.0,0.0]
    assert report['cost_open_usdt']==400.0
    assert report['total_usdt']==0.0
    assert report['total_pct']==0.0
    assert report['items'][0]['bar_pct']==100
    assert report['items'][1]['bar_pct']==100
    assert report['items'][2]['status']=='ZERO'


def test_unrealized_total_not_sum_of_rounded_token_rows():
    rows=[{'token':'A', 'units':.01, 'price':1.2, 'avg_cost':1},
          {'token':'B', 'units':.01, 'price':1.2, 'avg_cost':1},
          {'token':'C', 'units':.01, 'price':1.2, 'avg_cost':1}]
    summary=summarize_unrealized(rows)
    assert summary['total_usdt']==0.01  # Accumulate precise P&L then round once
    assert all(x['pnl_usdt']==0.0 for x in summary['items'])


def test_missing_cost_is_not_interpreted_as_zero_pnl():
    rows=synthetic_rows()
    rows[1]['avg_cost']=None
    report=summarize_unrealized(rows)
    assert report['status']=='PARCIAL'
    assert report['total_usdt'] is None
    assert report['total_pct'] is None
    assert report['items'][1]['pnl_usdt'] is None
    assert report['missing_tokens']==['ETH']


def test_invalid_nonfinite_quotes_do_not_create_bars():
    rows=synthetic_rows()
    rows[0]['price']=math.inf
    rows[1]['avg_cost']=float('nan')
    rows[2]['units']=-1
    report=summarize_unrealized(rows)
    assert report['status']=='PARCIAL'
    assert report['missing_tokens']==['BTC','ETH','SOL']
    assert not any(x['bar_pct'] for x in report['items'])


def test_all_twelve_tokens_represented_in_master_order():
    tokens='BTC ETH SOL LINK HYPE HBAR SUI ONDO PUMP PLUME VIRTUAL PEPE'.split()
    report=summarize_unrealized([
        {'token':t, 'units':1, 'price':i+2., 'avg_cost':i+1.} for i,t in enumerate(tokens)])
    assert report['status']=='OK'
    assert len(report['items'])==12
    assert [x['token'] for x in report['items']]==tokens
    assert report['total_usdt']==12


def chart_section():
    source=(ROOT/'templates/portfolio_integral.html').read_text()
    start=source.index('<section class="port-card" data-portfolio-chart="unrealized">')
    end=source.index('</section>',start)+len('</section>')
    macro=source[source.index('{% macro coin_tag'):source.index('<div class="port-page">')]
    return Environment(loader=FileSystemLoader(ROOT/'templates')).from_string(macro+source[start:end])


def test_chart_template_positive_negative_zero_and_fallback():
    t=chart_section()
    rendered=t.render(pnl_report=summarize_unrealized(synthetic_rows()),spot_observed='2026-10-20T12:00:00Z')
    assert rendered.count('data-pnl-token=')==3
    assert 'Resultado no realizado por token' in rendered
    assert 'integral-pnl-bar gain' in rendered and 'integral-pnl-bar loss' in rendered
    assert '>+40<' in rendered and '>-40<' in rendered
    assert 'Ganancia no realizada' in rendered and 'Pérdida no realizada' in rendered
    assert '02_POSICIONES' in rendered and 'Binance MCP' in rendered
    fallback=t.render(pnl_report=None,spot_observed=None)
    assert 'Datos MCP no disponibles' in fallback
    assert 'data-pnl-token=' not in fallback


def test_chart_missing_cost_displays_nd_not_total():
    rows=synthetic_rows();rows[0]['avg_cost']=None
    html=chart_section().render(pnl_report=summarize_unrealized(rows),spot_observed='OBSERVED')
    assert 'Costos incompletos: total no verificable' in html
    assert 'Sin costo/precio verificable: BTC' in html
    assert 'data-pnl-token="BTC"' in html


def test_portfolio_route_wired_to_live_dashboard_and_health():
    script=(ROOT/'app.py').read_text()
    assert "candidate_pnl = summarize_unrealized(candidate_rows)" in script
    assert 'pnl_report=pnl_report' in script
    assert "'portfolio_unrealized_chart':" in script
    assert "'portfolio_unrealized_calc':" in script


from portfolio_unrealized import portfolio_allocation, category_allocation, pri_valuation_history, current_capital_distribution


def test_allocation_13_components_cash_once_sorted():
    tokens='BTC ETH SOL LINK HYPE HBAR SUI ONDO PUMP PLUME VIRTUAL PEPE'.split()
    rows=[{'token':token,'value':(i+1)*10,'tier':('T1' if i<5 else 'T2' if i<10 else 'T3'),
           'target':(.1 if i<5 else .05 if i<10 else .125)} for i,token in enumerate(tokens)]
    out=portfolio_allocation(rows,100)
    assert len(out['items'])==13
    assert {x['token'] for x in out['items']}==set(tokens)|{'USDT'}
    assert sum(x['value'] for x in out['items'])==out['total']
    assert sum(x['pct'] for x in out['items'])==100
    assert out['items']==sorted(out['items'],key=lambda x:(-x['value'],x['token']))
    assert len({x['color'] for x in out['items']})==13
    categories=category_allocation(rows)
    assert len(categories)==3
    assert abs(sum(c['actual'] for c in categories)-100)<1e-9


def test_pri_only_validated_flow_unadjusted_history():
    heading=['Spot UTC','Estado','Patrimonio USD','USDT físico','Valor cripto USD']
    data=[heading,
          ['2026-10-18T15:00:00Z','DATA_ERROR_PARCIAL',1000,250,750],
          ['2026-10-19T15:00:00Z','OK',1000,250,750],
          ['2026-10-19T17:00:00Z','OK',1100,275,825],
          ['2026-10-20T17:00:00Z','OK',1120,300,820],
          ['2026-10-21T15:00:00Z','OK',1400,250,700]]
    result=pri_valuation_history(data)
    assert [p['day'] for p in result]==['2026-10-19','2026-10-20']
    assert result[0]['total']==1100
    assert not pri_valuation_history([heading,['2026-10-21T12:00:00Z','DATA_ERROR_PARCIAL',800,200,600]])


def test_portfolio_approved_four_row_layout():
    html=(ROOT/'templates/portfolio_integral.html').read_text()
    rows=[html.index('data-layout-row="'+str(i)+'"') for i in range(1,5)]
    assert rows==sorted(rows)
    first=html[rows[0]:rows[1]]
    assert first.index('data-capital-chart="donut"')<first.index('data-allocation-chart=')
    second=html[rows[1]:rows[2]]
    assert second.index('data-bsi-chart="archived"')<second.index('data-portfolio-chart="unrealized"')
    third=html[rows[2]:rows[3]]
    assert third.index('data-category-chart="tier"')<third.index('data-composition-chart="tokens"')
    assert 'data-portfolio-executive="{{ active_count' in html[rows[3]:]
    assert 'data-tracking-chart="portfolio"' not in html
    assert 'data-history-chart' not in html
    assert '/api/portfolio-repricing' not in html
    assert 'data-bsi-summary="informative"' not in html
    assert '<details' not in html


def test_template_full_render_with_certified_sample_and_missing_values():
    from types import SimpleNamespace
    tokens='BTC ETH SOL LINK HYPE HBAR SUI ONDO PUMP PLUME VIRTUAL PEPE'.split()
    rows=[{'token':t,'units':1.0,'price':i+1.0,'avg_cost':i+.5,
           'value':i+1.0,'weight':(i+1)/78,'target':.05,'tier':('T1' if i<5 else 'T2' if i<10 else 'T3'),
           'hodl_units':0.,'core_units':0.,'exchange_units':1.,'drift_pp':([-2.0,0.0,4.0][i%3]),'status':(['INFRA','NEUTRAL','SOBRE'][i%3])} for i,t in enumerate(tokens)]
    ctx={'g':SimpleNamespace(kairos_state={'control':{'fecha_corte':'2026-10-19'}}),
         'capital_distribution':current_capital_distribution(rows, 200, 100, portfolio_total=sum(r['value'] for r in rows)+200),
         'spot':{'total':sum(r['value'] for r in rows)+200,'liquidity':100,'trading':100},
         'spot_observed':'2026-10-21T11:00:00Z','pnl_report':summarize_unrealized(rows),
         'allocation':portfolio_allocation(rows,200),'categories':category_allocation(rows),
         'portfolio_rows':rows,'btc_total':278.,'btc_reference_price':1.,
         'bsi_archive':{'rows':[{'token':'SOL','bsi':-8.92},{'token':'PLUME','bsi':6.36}], 'sample_close_utc':'2026-10-18T00:00:00Z'},'source_note':'Master publicado'}
    env=Environment(loader=FileSystemLoader(ROOT/'templates'))
    template=(ROOT/'templates/portfolio_integral.html').read_text()
    region=template[template.index('<div class="port-page">'):template.index('{% endblock %}',template.index('<div class="port-page">'))]
    macro=template[template.index('{% macro coin_tag'):template.index('<div class="port-page">')]
    markup=env.from_string(macro+region).render(**ctx)
    assert 'data-allocation-token="USDT"' in markup
    assert markup.count('data-allocation-token=')==13
    assert markup.count('data-pnl-token=')==12
    assert markup.count('data-status=')==12
    assert all(f'data-status="{x}"' in markup for x in ('SOBRE','INFRA','NEUTRAL'))
    assert markup.count('data-bsi-token=')==2
    assert markup.count('class="port-coin"')>=25
    assert '<details' not in markup
    assert 'Seguimiento del portafolio' in markup
    assert 'Distribución actual del capital' in markup
    assert markup.count('data-capital-legend=')==4
    assert '08_INTEGRAL' not in markup
    assert 'Lost · realizado' not in markup
    assert 'id="btc-portfolio-total"' in markup
    assert '₿ 278.00000000' in markup
    assert markup.count('<td data-private="money">') >= 12

# Daily Binance Spot repricing with the published CURRENT basket, NOT its
# actual historical holdings or a certified PRI equity curve.
from portfolio_unrealized import build_fixed_basket_history, RepricingError, EXPECTED
from datetime import date,timedelta
import pytest


def fixed_basket_fixture():
    days=[(date(2026,10,1)+timedelta(days=i)) for i in range(3)]
    holdings=[{'token':x,'units':1.0} for x in EXPECTED]
    prices={token:{'status':'OK','symbol':token+'USDT','closed_only':True,'interval':'1d',
                   'records':[{'close_utc':(day+timedelta(days=1)).isoformat()+'T00:00:00+00:00',
                               'close':str(1+i)} for i,day in enumerate(days)]}
            for token in EXPECTED}
    return holdings,prices


def test_fixed_basket_reprices_all_twelve_plus_cash_exactly_once():
    holdings,prices=fixed_basket_fixture()
    result=build_fixed_basket_history(holdings,100,prices)
    assert result['status']=='OK' and result['mode']=='SIMULACION_CARTERA_FIJA'
    assert [p['total'] for p in result['points']]==[112,124,136]
    assert [p['cash'] for p in result['points']]==[100,100,100]
    assert result['points'][0]['change_pct']==0
    assert result['points'][-1]['change_pct']==round((136/112-1)*100,4)
    assert result['last_closed_day']=='2026-10-03'


def test_fixed_basket_does_not_fabricate_missing_or_incoherent_candles():
    holdings,prices=fixed_basket_fixture()
    prices['SOL']['records'].pop(1)
    with pytest.raises(RepricingError,match='Brecha'):
        build_fixed_basket_history(holdings,100,prices)
    holdings,prices=fixed_basket_fixture()
    prices['HYPE']['status']='DATA_ERROR'
    with pytest.raises(RepricingError,match='HYPE'):
        build_fixed_basket_history(holdings,100,prices)


def test_historical_scenario_not_written_to_pri_and_orders_source_separated():
    source=(ROOT/'app.py').read_text()
    assert "@app.route('/api/portfolio-repricing')" not in source
    assert "'_REPRICING_CACHE'" not in source  # no disk cache or synthetic database
    assert 'build_fixed_basket_history' not in source
    assert "stage='Estructura semanal MCP'" in source
    assert 'structural_note=' in source
    assert "stage='Balance de portafolio'" in source
    assert 'No se pudo verificar '+'' in 'No se pudo verificar '


def test_portfolio_render_failure_discards_partial_market_values():
    import ast, copy, logging, uuid
    from datetime import datetime,timezone
    from types import SimpleNamespace
    src=ast.parse((ROOT/'app.py').read_text())
    node=copy.deepcopy(next(n for n in src.body if isinstance(n,ast.FunctionDef) and n.name=='integral_portfolio_page'))
    node.decorator_list=[]
    ns={
        'INTEGRAL':{'historical_capital_usdt':150,'segments':[{'key':'hodl_core','actual_usdt':80,'target_usdt':60},{'key':'lost','actual_usdt':20,'target_usdt':0}],
                    'source_note':'08_INTEGRAL HISTORICO','reference_date_label':'16/10 (año no indicado en la hoja)'},
        'load_live_dashboard':lambda:('2026-10-22T00:00:00Z',{'rows':[{'token':'BTC'}]}),
        'summarize_unrealized':lambda r:(_ for _ in ()).throw(ValueError('hidden raw exception with a secret')),
        'render_template':lambda name,**context:context,
        'g':SimpleNamespace(kairos_state={'control':{'snapshot_id':'TEST-001','fecha_corte':'2026-10-19'},
                                         'homologation':{'status':'STALE'}}),
        'market_cache_status':lambda:{'last_valid_observed_at':'2026-10-21T22:00:00Z'},
        'uuid':uuid,'datetime':datetime,'timezone':timezone,
        'app':SimpleNamespace(logger=logging.getLogger('kairos.tests')),
        'APP_VERSION':'2.0.32',
    }
    exec(compile(ast.fix_missing_locations(ast.Module(body=[node],type_ignores=[])), '<portfolio>', 'exec'),ns)
    output=ns['integral_portfolio_page']()
    assert output['spot'] is None
    assert output['pnl_report'] is None
    assert output['portfolio_rows']==[]
    assert output['btc_total'] is None
    diagnostic=output['portfolio_diagnostic']
    assert diagnostic['origin']=='PORTFOLIO_CALCULATION'
    assert diagnostic['status']=='DATA_ERROR'
    assert diagnostic['snapshot_id']=='TEST-001'
    assert 'secret' not in str(diagnostic)

# v2.0.32: USDT must remain a 13th component while crypto legend uses 6+6.
def test_v2032_allocation_legend_twelve_crypto_six_per_column_and_usdt_once():
    from types import SimpleNamespace
    import re
    template=(ROOT/'templates/portfolio_integral.html').read_text()
    html=template[template.index('{% macro coin_tag'):template.index('<div class="port-page">')]
    part=template[template.index('<article class="port-card" data-allocation-chart='):template.index('<!-- Fila 2:',template.index('data-allocation-chart='))]
    amounts={'BTC':130,'ETH':120,'SOL':110,'LINK':100,'HYPE':90,'HBAR':80,
             'SUI':70,'ONDO':60,'PUMP':50,'PLUME':40,'VIRTUAL':30,'PEPE':20}
    rows=[{'token':t,'value':v} for t,v in amounts.items()]
    allocations=portfolio_allocation(rows,200)
    env=Environment(loader=FileSystemLoader(ROOT/'templates'))
    fragment=env.from_string(html+part).render(allocation=allocations,circumference=452.389342,
                                              g=SimpleNamespace(),active_count=12,portfolio_rows=rows)
    assert 'data-allocation-chart="13"' in fragment
    assert fragment.count('data-allocation-token=')==13
    assert fragment.count('data-allocation-cash="USDT"')==1
    assert fragment.count('data-allocation-legend-token=')==12
    assert 'data-token-columns="6+6"' in fragment
    assert fragment.count('class="port-alloc-column"')==2
    left=fragment.index('data-allocation-column="1"')
    right=fragment.index('data-allocation-column="2"')
    assert fragment[left:right].count('data-allocation-legend-token=')==6
    assert fragment[right:].count('data-allocation-legend-token=')==6
    assert 'class="port-legend port-legend-scroll"' not in fragment
    css=template[template.index('<style>'):template.index('</style>')]
    assert '.port-alloc-columns{display:grid;grid-template-columns:repeat(2,minmax(0,1fr))' in css
    assert not re.search(r'\.port-allocation-legend[^}]*overflow\s*:\s*auto',css)
    assert abs(sum(x['pct'] for x in allocations['items'])-100)<1e-8


def test_current_capital_distribution_spot_cash_qf_once_and_fail_closed():
    rows=[{'token':str(i),'hodl_units':2.,'core_units':3.,'exchange_units':5.,
           'units':10.,'price':i+1.,'value':10.*(i+1.)} for i in range(12)]
    result=current_capital_distribution(rows,physical_usdt=22545.,qf_real=4225.,portfolio_total=23325.)
    assert [x['key'] for x in result['items']]==['hodl_core','exchange','liquidity','trading']
    assert [x['value'] for x in result['items']]==[390.,390.,18320.,4225.]
    assert result['total']==23325.
    assert sum(x['pct'] for x in result['items'])==pytest.approx(100)
    assert result['qf_included_once']
    for qf in (-1.,22546.,float('nan')):
        with pytest.raises(ValueError):
            current_capital_distribution(rows,22545.,qf)
    with pytest.raises(ValueError,match='concilia'):
        current_capital_distribution(rows,22545.,4225.,portfolio_total=24000.)
    broken=[dict(r) for r in rows]
    broken[0]['exchange_units']=6.
    with pytest.raises(ValueError,match='Custodia'):
        current_capital_distribution(broken,22545.,4225.)


def test_current_donut_not_historical_or_rendered_on_missing_spot():
    html=(ROOT/'templates/portfolio_integral.html').read_text()
    assert '08_INTEGRAL_HISTORICO' not in html
    assert 'HISTÓRICO NO SPOT' not in html
    assert 'data-source="02_POSICIONES_03_LIQUIDEZ_BINANCE_SPOT"' in html
    assert 'capital_distribution and spot' in html
    assert 'Distribución actual N/D' in html

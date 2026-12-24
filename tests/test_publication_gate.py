from pathlib import Path
from jinja2 import Environment, DictLoader
from types import SimpleNamespace

ROOT=Path(__file__).resolve().parents[1]

def render(path,history=False):
    t=(ROOT/'templates/publication_gate.html').read_text()
    env=Environment(loader=DictLoader({'base.html':'{% block title %}{% endblock %}{% block head %}{% endblock %}{% block content %}{% endblock %}','publication_gate.html':t}),autoescape=True)
    return env.get_template('publication_gate.html').render(history=history,request=SimpleNamespace(path=path),error_id='TEST')

def test_blocked_orders_pwa_navigation():
    html=render('/pwa/ordenes')
    assert 'MASTER en BORRADOR' in html
    assert 'La gestión de órdenes está temporalmente bloqueada' in html
    assert 'href="/pwa/balancer"' in html and 'href="/pwa/portafolio"' in html
    assert 'data-report-notice' not in html and '<form' not in html

def test_blocked_history_web_navigation():
    html=render('/mode/historial',True)
    assert 'historial certificado' in html
    assert 'href="/mode/balancer"' in html and 'href="/mode/portafolio"' in html
    assert 'Los registros existentes se conservan' in html

def test_gate_only_authenticated_get_and_http_503():
    source=(ROOT/'app.py').read_text()
    block=source[source.index("        if (public_failure_code(exc)=='SHEET_NOT_PUBLISHED'"):source.index("        msg=('El MASTER permanece en BORRADOR.")]
    assert "request.method=='GET' and _portfolio_authorized()" in block
    assert "request.path in ('/mode/ordenes','/pwa/ordenes','/mode/historial','/pwa/historial')" in block
    assert 'error_id=incident),503' in block
    assert 'g.kairos_state' not in block and 'write_event(' not in block

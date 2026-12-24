"""Regression for the worker lifecycle hotfix."""
import ast
from pathlib import Path
from threading import Lock

ROOT=Path(__file__).resolve().parents[1]
def test_worker_lifecycle_and_safe_label():
    source=(ROOT/'app.py').read_text()
    tree=ast.parse(source)
    assert "APP_VERSION = '4.13.1'" in source
    assert "threading.Thread(target=_qualified_release_preflight" not in source
    conf=(ROOT/'gunicorn.conf.py').read_text()
    assert 'def post_worker_init(worker)' in conf
    assert 'target=_qualified_release_preflight' in conf
    market=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='market_source')
    g={'_BINANCE_SNAPSHOT_LOCK':Lock()}
    exec(compile(ast.Module(body=[market],type_ignores=[]),'<test>','exec'),g)
    for data,label in [(None,'KuCoin Spot'),({'spot':None},'KuCoin Spot'),({'spot':{}},'KuCoin Spot'),({'spot':{'source':'Binance Spot'}},'Binance Spot')]:
        g['_BINANCE_SNAPSHOT']=data
        assert g['market_source']()==label
def test_live_publication_guard_and_smoke():
    source=(ROOT/'app.py').read_text()
    assert 'parse_master(raw,valuation_only=True)' in source
    assert "get('homologation') or {}).get('status')!='CURRENT'" in source
    assert 'prepare_preview(raw,SHEETS,certified=True)' in source
    assert "for prefix in ('/pwa','/mode')" in source
    assert "client.get(path,base_url='https://localhost')" in source
    assert "location=%s" in source

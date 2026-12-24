from drift_policy import relative_band, relative_drift, classify as classify_relative
"""KairosWeb: Google Sheets published state + Binance/Hyperliquid MCP only."""
import asyncio
import json
import math
import os
import secrets
import time
import threading
import uuid
import logging
import hashlib
import hmac
import requests
from concurrent.futures import ThreadPoolExecutor
import httpx
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from admin_origin import same_origin_allowed, valid_logout_csrf

from flask import Flask, Response, jsonify, render_template, request, abort, redirect, g, session, url_for, has_app_context
from fastmcp import Client
from wave_macro_context import resolve as resolve_weekly_wave_context, resolve_long_term_buy
from forecast_fibo_policy import defaults_from_master
from werkzeug.local import LocalProxy
from werkzeug.exceptions import HTTPException
from google_sheets_master import get_state, SheetDataError, public_failure_code, cache_status as sheet_cache_status
from hype_weekly import aggregate_weeks, HypeHistoryError
from portfolio_unrealized import summarize_unrealized, portfolio_allocation, category_allocation, pri_valuation_history, btc_equivalent, current_capital_distribution
from venue_allocation import cash_from_snapshot, TOKEN_VENUES
from liquidity_reserves import budgets_from_master
from orders_inbox import drift_tone, sell_capacity_units, tradingbot_tokens
from orders_fibo_allocation import OrderAllocationError, published_allocation, whole_percentages
from kairos_sheets_features import (
    unread_alerts, mark_alert_read, mark_all_alerts_read, settings_data, prepare_changes,
    save_changes, homologate_current_snapshot, homologation_readiness, HomologationWorkflowError, SettingsError, _remote_data as _unused_remote_marker
)

BASE = Path(__file__).parent
APP_VERSION = '4.13.1'  # product release; distinct from Sheets schema_version=5.0.0
app = Flask(__name__)
# A dedicated administrator login is required; NEVER fall back to the Basic web password.
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Strict',
                  SESSION_COOKIE_SECURE=True, SESSION_REFRESH_EACH_REQUEST=True,
                  PERMANENT_SESSION_LIFETIME=timedelta(days=30))
app.secret_key = os.getenv('KAIROS_SESSION_SECRET', '') or None

# Bound to validated Google Sheets state, once per request.  No disk JSON source.
SNAPSHOT=LocalProxy(lambda:g.kairos_state['snapshot'])
COST_BASIS=LocalProxy(lambda:g.kairos_state['cost_basis'])
O2_LEVELS=LocalProxy(lambda:g.kairos_state['o2_levels'])
TOKENS=LocalProxy(lambda:g.kairos_state['tokens'])
# Protocol coverage only: no balances, policy, targets or portfolio state.
MCP_MARKET_TOKENS=('BTC','ETH','SOL','LINK','HYPE','HBAR','SUI','ONDO','PUMP','PLUME','PEPE','VIRTUAL')
TARGETS=LocalProxy(lambda:g.kairos_state['targets'])
TIERS=LocalProxy(lambda:g.kairos_state['tiers'])
PARAMETERS=LocalProxy(lambda:g.kairos_state['parameters'])
BSI_ARCHIVE=LocalProxy(lambda:g.kairos_state['bsi_archive'])
INTEGRAL=LocalProxy(lambda:g.kairos_state['integral'])

def approved_numeric(key):
    row=PARAMETERS.get(key)
    if not row or row['status'] not in ('APROBADO','APROBADO_CONDICIONAL'):
        raise SheetDataError(f'12_PARAMETROS_KAIROS: {key} no aprobado')
    return float(row['value'])

def policy_numeric(key, allowed):
    row=PARAMETERS.get(key)
    if not row or row['status'] not in allowed:
        raise SheetDataError(f'12_PARAMETROS_KAIROS: {key} not permitted')
    return float(row['value'])

MODE_DEFS = [
    {'slug':'portafolio','name':'Portafolio','subtitle':'Visión ejecutiva y valoración en BTC','description':'Única página principal: distribución, balance, rentabilidad y custodia.'},
    {'slug':'balancer','name':'Balancer','subtitle':'Rebalanceo y liquidez','description':'Propuestas de rebalanceo, control de piso de liquidez y protección de Core.'},
    {'slug':'ordenes','name':'Órdenes','subtitle':'Compras, ventas y seguimiento','description':'Pivotes semanales, simulación Fibonacci y seguimiento por token.'},
    {'slug':'historial','name':'Historial','subtitle':'Órdenes confirmadas y ejecutadas','description':'Historial de órdenes por token y fecha.'},
    {'slug':'forecast','name':'Forecast','subtitle':'Cycle Low → O5','description':'Tabla de niveles O2C1–O2C4 y ondas/pivotes proyectados; todo es simulación.'},
]
# Future mode enablement is centralized: disabled modes do not appear in any global nav.
ENABLED_MODE_SLUGS = tuple(x['slug'] for x in MODE_DEFS)

MODES_BY_SLUG = {m['slug']: m for m in MODE_DEFS}
# Short TTL protects the MCP service from 10 simultaneous page loads, without
# ever labeling cached observations as real-time without their original time.
_MARKET_CACHE = {'stored': 0.0, 'observed': None, 'prices': None}
_MARKET_LOCK = threading.Lock()
_FETCH_LOCK = threading.Lock()
CACHE_TTL_SECONDS = None  # Spot snapshot remains until explicit refresh or worker restart
RETRY_HTTP_CODES = frozenset((429, 500, 502, 503, 504))
MCP_RETRY_DELAYS = (2, 5, 10)
MCP_TIMEOUT_SECONDS = 150

# In-process login throttling (one Render Gunicorn worker). Deploy a shared edge
# limiter if scaling to multiple workers/instances.
_LOGIN_ATTEMPTS = {}
_LOGIN_ATTEMPTS_LOCK = threading.Lock()
LOGIN_WINDOW_SECONDS = 15 * 60
LOGIN_MAX_FAILURES = 5


def _login_rate_check(ip):
    now = time.monotonic()
    with _LOGIN_ATTEMPTS_LOCK:
        # Prune entries to prevent indefinite growth.
        if len(_LOGIN_ATTEMPTS) > 1024:
            for key, values in list(_LOGIN_ATTEMPTS.items()):
                updated = [v for v in values if now - v < LOGIN_WINDOW_SECONDS]
                if updated: _LOGIN_ATTEMPTS[key] = updated
                else: _LOGIN_ATTEMPTS.pop(key, None)
        recent = [v for v in _LOGIN_ATTEMPTS.get(ip, []) if now-v < LOGIN_WINDOW_SECONDS]
        _LOGIN_ATTEMPTS[ip] = recent
        return len(recent) < LOGIN_MAX_FAILURES


def _login_rate_fail(ip):
    with _LOGIN_ATTEMPTS_LOCK:
        _LOGIN_ATTEMPTS.setdefault(ip, []).append(time.monotonic())


def _login_rate_reset(ip):
    with _LOGIN_ATTEMPTS_LOCK:
        _LOGIN_ATTEMPTS.pop(ip, None)


# Persistent login: the signed cookie lasts 30 days since the last active visit.
# Regular visits renew it; only inactivity, manual logout or signing-key rotation
# requires another portfolio login. Admin elevation stays short lived.
PORTFOLIO_IDLE_SECONDS = 30 * 24 * 3600
PORTFOLIO_SESSION_ONLY_IDLE_SECONDS = 12 * 3600
ADMIN_ELEVATION_SECONDS = 30 * 60
SESSION_ACTIVITY_WRITE_SECONDS = 60 * 60


def _credential_tag(scope):
    """Invalidate remembered sessions when the matching password changes.

    The cookie carries a keyed digest, NEVER credentials or a plain password hash.
    """
    if not app.secret_key:
        return ''
    if scope == 'admin':
        material = os.getenv('KAIROS_SETTINGS_ADMIN_KEY', '')
    else:
        material = os.getenv('KAIROS_WEB_USER', '') + '\0' + os.getenv('KAIROS_WEB_PASSWORD', '')
    payload = ('kairos:' + scope + ':').encode('utf-8') + material.encode('utf-8')
    return hmac.new(app.secret_key.encode('utf-8'), payload, hashlib.sha256).hexdigest()


def _session_time_valid(value, now, max_age):
    return (type(value) in (int, float) and 0 <= now - value <= max_age
            and math.isfinite(value))


# Guest access is server-side REDACTED. A browser-only balance toggle is never a security boundary.
def _portfolio_authorized():
    if not (app.secret_key and os.getenv('KAIROS_WEB_PASSWORD') and
            session.get('kairos_portfolio') is True):
        return False
    if not hmac.compare_digest(str(session.get('portfolio_credential_tag', '')),
                               _credential_tag('portfolio')):
        session.clear()
        return False
    now = time.time()
    issued = session.get('portfolio_login_at')
    seen = session.get('portfolio_seen_at')
    # Old cookies from releases without explicit issuance and idle time are
    # not silently promoted to a 30-day authorization.
    idle_seconds = (PORTFOLIO_IDLE_SECONDS if session.get('portfolio_remember_me') is True
                    else PORTFOLIO_SESSION_ONLY_IDLE_SECONDS)
    if (type(issued) not in (int, float) or not math.isfinite(issued) or
            issued > now or not _session_time_valid(seen, now, idle_seconds)):
        session.clear()
        return False
    # Bound cookie writes. Flask renews permanent cookies on each response,
    # but signed session activity needs recording at most hourly.
    if now - seen >= SESSION_ACTIVITY_WRITE_SECONDS:
        session['portfolio_seen_at'] = now
    return True


@app.before_request
def authenticate():
    path = request.path
    # Static assets and Render liveness are public. API values remain private.
    if request.endpoint in ('legacy_trade_page', 'pwa_launch') or path == '/health' or path.startswith('/static/') or path in ('/login', '/logout', '/api/modes', '/pwa/sw.js'):
        return None
    if not _portfolio_authorized():
        if path == '/pwa' or path.startswith('/pwa/'):
            return redirect(url_for('portfolio_login', next='pwa'))
        if path in ('/', '/mode/portafolio'):
            return render_template('guest_portfolio.html', master=APP_VERSION)
        if path.startswith('/mode/'):
            slug = path.partition('/mode/')[2]
            if slug in ENABLED_MODE_SLUGS:
                return render_template('guest_portfolio.html', master=APP_VERSION, guest_mode=MODES_BY_SLUG[slug])
            abort(404)
        if path in ('/settings', '/admin/login'):
            return redirect(url_for('portfolio_login', next='settings'))
        if path == '/api/admin/session':
            return jsonify({'status':'AUTH_REQUIRED','is_admin':False,'csrf_token':None}), 401
        # Do not leak inventory, P&L, alerts, market valuation or raw reports to guests.
        return jsonify({'status':'PORTFOLIO_AUTH_REQUIRED', 'message':'Inicia sesión para consultar información privada.'}), 401
    return None


@app.route('/login', methods=['GET', 'POST'])
def portfolio_login():
    destinations = {'settings': 'admin_login', 'pwa': 'pwa_home', 'portfolio': 'integral_portfolio_page'}
    destination = request.args.get('next', 'portfolio')
    target = url_for(destinations.get(destination, 'integral_portfolio_page'))
    if _portfolio_authorized():
        return redirect(target)
    if not app.secret_key or not os.getenv('KAIROS_WEB_PASSWORD') or not os.getenv('KAIROS_WEB_USER'):
        return render_template('portfolio_login.html', master=APP_VERSION, not_configured=True,
                               error='Acceso de usuario no configurado. Revisa las variables seguras en Render.',
                               login_csrf='', destination=destination), 503
    if request.method == 'POST':
        ip = request.remote_addr or 'unknown'
        if not _login_rate_check(ip):
            return render_template('portfolio_login.html', master=APP_VERSION, not_configured=False,
                                   login_csrf=session.get('portfolio_login_csrf',''), destination=destination,
                                   error='Demasiados intentos. Intenta más tarde.'), 429
        token = request.form.get('login_csrf','')
        saved = session.pop('portfolio_login_csrf', '')
        if not token or not saved or not secrets.compare_digest(token, saved) or not _same_origin(csrf_protected_login=True):
            error = 'La solicitud de acceso no es válida. Recarga e inténtalo nuevamente.'
        else:
            user = request.form.get('username','')
            password = request.form.get('password','')
            expected_user = os.getenv('KAIROS_WEB_USER','')
            expected_password = os.getenv('KAIROS_WEB_PASSWORD','')
            # Compare both credentials with constant-time checks; do not log them.
            if secrets.compare_digest(user, expected_user) and secrets.compare_digest(password, expected_password):
                _login_rate_reset(ip)
                remember = request.form.get('remember_me') == 'on'
                _start_portfolio_session(remember)
                return redirect(target)
            error = 'Usuario o contraseña incorrectos.'
        _login_rate_fail(ip)
        token = secrets.token_urlsafe(32)
        session['portfolio_login_csrf'] = token
        return render_template('portfolio_login.html', master=APP_VERSION, not_configured=False,
                               login_csrf=token, destination=destination, error=error), 403
    token = secrets.token_urlsafe(32)
    session['portfolio_login_csrf'] = token
    return render_template('portfolio_login.html', master=APP_VERSION, not_configured=False,
                           login_csrf=token, destination=destination, error=None)


def _start_portfolio_session(remember):
    session.clear()
    session.permanent = remember
    session['kairos_portfolio'] = True
    session['portfolio_remember_me'] = remember
    session['portfolio_credential_tag'] = _credential_tag('portfolio')
    session['portfolio_login_at'] = session['portfolio_seen_at'] = time.time()
    session['csrf_token'] = secrets.token_urlsafe(32)
    session['logout_csrf'] = secrets.token_urlsafe(32)


@app.route('/logout', methods=['GET', 'POST'])
def portfolio_logout():
    target = url_for('pwa_home' if request.args.get('next') == 'pwa' else 'integral_portfolio_page')
    # A GET never changes authentication state (prevents cross-site logout links).
    if request.method == 'GET':
        return redirect(target)
    # Guests or expired sessions have nothing to log out from.
    if not _portfolio_authorized():
        return redirect(target, code=303)
    # HTML forms send csrf as a POST field, not the X-Kairos-Csrf API header.
    # Keep a dedicated logout token to avoid stale tabs after admin CSRF rotation;
    # support existing v2.0.36 sessions during a rolling deployment.
    saved = session.get('logout_csrf') or session.get('csrf_token', '')
    given = request.form.get('csrf', '')
    if not _same_origin() or not valid_logout_csrf(saved, given):
        return jsonify({'status':'FORBIDDEN', 'reason':'LOGOUT_CSRF_OR_ORIGIN'}), 403
    session.clear()  # Both user and admin levels are invalidated.
    return redirect(target, code=303)

def render_partial_portfolio(raw, *, certified=False):
    # Only authenticated HTML GET routes enter this function. Never bind an
    # operational state to g, and never call a writer or a certified publisher.
    from partial_portfolio import prepare_preview, value_preview
    from google_sheets_master import SHEETS
    preview = prepare_preview(raw, SHEETS, certified=certified)
    rows, total, observed, plan, custody = preview['rows'], None, None, None, None
    orders_preview = request.path.endswith('/ordenes')
    balance = request.path.endswith('/balancer') or orders_preview
    try:
        pause = _active_mcp_pause('BINANCE_MCP_URL')
        if pause: raise pause
        symbols = [r['token']+'USDT' for r in rows]
        async def quote_preview():
            return await asyncio.wait_for(call_mcp('BINANCE_MCP_URL','get_kairos_spot_prices',{'symbols':symbols}),timeout=40)
        spot = _accept_mcp_response('BINANCE_MCP_URL',asyncio.run(quote_preview()))
        if spot.get('source') != 'Binance Spot':
            raise ValueError('Unexpected preview market source')
        stamp, prices = _validate_spot_payload(spot,required_tokens=[r['token'] for r in rows])
        rows, total = value_preview(preview, prices)
        observed = stamp
    except Exception as exc:
        app.logger.warning('Partial portfolio Spot unavailable: %s',type(exc).__name__)
    if balance:
        if observed is not None:
            try:
                from unified_balancer import consolidate
                plan = consolidate(rows,0.,5.,preview['state'])
            except Exception as exc:
                app.logger.warning('Partial Balancer simulation unavailable: %s',type(exc).__name__)
        try:
            from custody_balancer import compare_custody
            positions = {r['token']:dict(tier=r['tier'],hodl=r['hodl_units'],core=r['core_units'],exchange=r['exchange_units']) for r in rows}
            # Hyperliquid HYPE is not available for Binance movements.
            locked = {r['token']:r['exchange_units'] for r in rows if r['token']=='HYPE'}
            custody = compare_custody(positions,preview['policy'],reserved_exchange=locked,min_transfer_fraction=.05,btc_hodl_only=True)
        except Exception as exc:
            app.logger.warning('Partial custody simulation unavailable: %s',type(exc).__name__)
    return render_template('partial_portfolio.html',master=APP_VERSION,partial_preview=True,
                           preview=preview,rows=rows,total=total,observed=observed,
                           balance=balance,plan=plan,custody=custody,certified=certified,orders_preview=orders_preview)


def _safe_failure_location(exc):
    # Static code locations only, never raw exception messages or locals.
    tb=exc.__traceback__
    frames=[]
    while tb is not None:
        code=tb.tb_frame.f_code
        name=Path(code.co_filename).name
        if name.endswith(('.py','.html')):
            frames.append(f'{name}:{tb.tb_lineno}:{code.co_name}')
        tb=tb.tb_next
    return '>'.join(frames[-5:]) or 'unknown'


def _request_failure_code(exc, stage):
    if isinstance(exc, SheetDataError):
        return public_failure_code(exc)
    if stage in ('remote','state_load'):
        if isinstance(exc, (requests.exceptions.RequestException, OSError)) or type(exc).__module__.startswith('google.auth.exceptions'):
            return 'GOOGLE_TRANSPORT_OR_AUTH_ERROR'
        return 'GOOGLE_READER_INTERNAL_ERROR'
    return 'PORTFOLIO_RENDER_INTERNAL_ERROR' if stage == 'render' else 'GOOGLE_READER_INTERNAL_ERROR'


@app.before_request
def bind_published_sheet():
    # The health and diagnostics endpoints remain reachable during source outages.
    independent={'/health','/api/mcp-status','/api/mcp-config-check','/api/mcp-diagnostics',
                 '/api/alerts/unread','/api/alerts/read','/api/alerts/read-all',
                 '/api/history/refresh','/api/market-status','/api/modes','/api/hype-macro','/api/sheets-status', '/api/mcp-refresh', '/api/health/diagnostics'}
    if request.endpoint in ('legacy_trade_page', 'pwa_forecast_redirect', 'pwa_launch') or request.path in independent or request.path in ('/','/login','/logout','/admin/login','/api/admin/session','/pwa','/pwa/sw.js') or request.path=='/settings' or request.path.startswith('/static/'):
        return None
    stage='route'
    try:
        valuation_only = request.endpoint in ('pwa_home', 'integral_portfolio_page', 'portfolio', 'spot_refresh')
        from partial_portfolio import PATHS
        if request.method == 'GET' and request.path in PATHS.union(('/mode/ordenes','/pwa/ordenes')) and _portfolio_authorized():
            from google_sheets_master import _remote_data, parse_master
            stage='remote'
            raw = _remote_data()
            stage='parse'
            try:
                state = parse_master(raw,valuation_only=valuation_only)
                if state.get('accounting_qualification'):
                    stage='render'
                    return render_partial_portfolio(raw,certified=True)
                g.kairos_state = state
            except SheetDataError as exc:
                if public_failure_code(exc) != 'SHEET_NOT_PUBLISHED' or request.path not in PATHS:
                    raise
                stage='render'
                return render_partial_portfolio(raw)
        else:
            stage='state_load'
            g.kairos_state=get_state(force=request.method != 'GET', valuation_only=valuation_only)
            if g.kairos_state.get('accounting_qualification') and request.method!='GET' and request.path.startswith(('/api/orders/','/api/settings/')):
                return jsonify({'status':'READ_ONLY_QUALIFIED','reason':'Certificación contable con salvedades; gestión y cambios operativos bloqueados.'}),409
        return None
    except Exception as exc:
        incident=uuid.uuid4().hex[:10]
        category=_request_failure_code(exc,stage)
        app.logger.error('Kairos Sheets DATA_ERROR id=%s category=%s class=%s stage=%s location=%s',incident,category,type(exc).__name__,stage,_safe_failure_location(exc))
        if (public_failure_code(exc)=='SHEET_NOT_PUBLISHED'
                and request.method=='GET' and _portfolio_authorized()
                and request.path in ('/mode/ordenes','/pwa/ordenes','/mode/historial','/pwa/historial')):
            # Explain an expected publication gate in the requested HTML page.
            # Never bind a draft to g, expose order candidates or bypass API gates.
            return render_template('publication_gate.html', master=APP_VERSION,
                                   partial_preview=True, history=request.path.endswith('/historial'),
                                   error_id=incident),503
        msg=('El MASTER permanece en BORRADOR. Las funciones que requieren un snapshot PUBLICADO y conciliado están bloqueadas; no se usan datos locales.'
             if public_failure_code(exc)=='SHEET_NOT_PUBLISHED' else
             'Google Sheets Master no disponible o no cumple el esquema PUBLICADO 5.0.0. No se utilizan snapshots locales.')
        if category=='PORTFOLIO_RENDER_INTERNAL_ERROR':
            msg='Error interno de presentación. El inventario no se sustituye ni se modifica.'
        elif category=='GOOGLE_READER_INTERNAL_ERROR':
            msg='Error interno del lector del MASTER. No se utilizan snapshots locales.'
        if request.path.startswith('/api/'):
            return jsonify({'status':'DATA_ERROR','origin':'GOOGLE_SHEETS','reason':msg,'category':category,'error_id':incident}),503
        return render_template('sheet_error.html',master=APP_VERSION,error_id=incident,message=msg,error_category=category),503

@app.after_request
def headers(resp):
    resp.headers['Cache-Control'] = 'no-store'
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    resp.headers['X-Frame-Options'] = 'DENY'
    resp.headers['Referrer-Policy'] = 'same-origin'
    return resp

def _mcp_timeout(env_name, tool):
    # Quotes should fail over promptly. History is an independent explicit action.
    if tool == 'get_kairos_kucoin_spot_prices':
        return max(3, min(90, float(os.getenv('KAIROS_PRIMARY_SPOT_TIMEOUT_SECONDS', '45'))))
    if tool == 'get_kairos_spot_prices':
        return max(3, min(45, float(os.getenv('KAIROS_BACKUP_SPOT_TIMEOUT_SECONDS', '10'))))
    return MCP_TIMEOUT_SECONDS

async def call_mcp(env_name, tool, args=None):
    endpoint = os.getenv(env_name, '').strip()
    if not endpoint:
        raise RuntimeError(f'{env_name} no configurada')
    parsed = urlsplit(endpoint)
    if parsed.scheme != 'https' and not (parsed.scheme == 'http' and parsed.hostname in ('localhost', '127.0.0.1')):
        raise RuntimeError(f'{env_name}: URL debe usar HTTPS')
    token = os.getenv(env_name.replace('_URL', '_TOKEN'), '').strip()
    from fastmcp.client.transports import StreamableHttpTransport
    transport = StreamableHttpTransport(endpoint, headers={'Authorization': f'Bearer {token}'} if token else None)
    async with Client(transport, timeout=_mcp_timeout(env_name, tool)) as client:
        result = await client.call_tool(tool, args or {})
    if result.is_error:
        raise RuntimeError(f'{tool}: error remoto')
    if isinstance(result.data, dict):
        payload = result.data
        # Some MCP providers wrap the application payload in structuredContent.
        if 'structuredContent' in payload and isinstance(payload['structuredContent'], dict):
            return payload['structuredContent']
        return payload
    for block in result.content:
        if getattr(block, 'type', None) == 'text':
            value = json.loads(block.text)
            if isinstance(value, dict):
                return value
    raise RuntimeError(f'{tool}: respuesta MCP no reconocida')

# Historical closed-day candles are shared by Compras and Forecast. This is
# separate from the Spot cache: the key includes the UTC date so a new daily
# close cannot silently reuse the previous day's candle set. No disk cache.
_HIST_LOCK = threading.RLock()
_HIST_CACHE = {}
_HIST_KEY_LOCKS = {}
_HIST_MAX_KEYS = 80

def _historical_key(env_name, tool, args):
    if tool not in ('get_kairos_ohlcv', 'get_hype_spot_ohlcv'):
        return None
    if str((args or {}).get('interval', '')).lower() not in ('1d', '1D'):
        return None
    return (datetime.now(timezone.utc).date().isoformat(), env_name, tool,
            json.dumps(args or {}, sort_keys=True, separators=(',', ':')))

def historical_cache_status():
    with _HIST_LOCK:
        return {'daily_series_cached':len(_HIST_CACHE),
                'cache_day_utc':datetime.now(timezone.utc).date().isoformat(),
                'policy':'UTC_DAY_CLOSED_HISTORY', 'is_spot':False}

def _invalidate_historical_cache():
    with _HIST_LOCK:
        _HIST_CACHE.clear()

# Spot and historical data share the last validated market snapshot.
_BINANCE_SNAPSHOT = None
_BINANCE_SNAPSHOT_LOCK = threading.RLock()
_BINANCE_SNAPSHOT_PATH = Path(os.getenv('KAIROS_MARKET_SNAPSHOT_FILE','/tmp/kairos-market-snapshot.json'))

class SpotRefreshRequired(RuntimeError):
    pass

def _read_binance_snapshot():
    global _BINANCE_SNAPSHOT
    with _BINANCE_SNAPSHOT_LOCK:
        if _BINANCE_SNAPSHOT is None:
            try:
                candidate=json.loads(_BINANCE_SNAPSHOT_PATH.read_text())
                if candidate.get('status')=='OK' and candidate.get('policy')=='MANUAL_SNAPSHOT':
                    _BINANCE_SNAPSHOT=candidate
            except (OSError,ValueError,AttributeError):pass
        if _BINANCE_SNAPSHOT is None:
            raise SpotRefreshRequired('Pulsa Actualizar Spot: KuCoin primario y Binance de respaldo.')
        return _BINANCE_SNAPSHOT

def _snapshot_response(tool,args=None):
    snapshot=_read_binance_snapshot()
    args=args or {}
    if tool=='get_kairos_spot_prices':
        if not snapshot.get('spot'):raise SpotRefreshRequired('Pulsa Actualizar Spot para cargar precios.')
        return json.loads(json.dumps(snapshot['spot']))
    if snapshot.get('history_day_utc') != datetime.now(timezone.utc).date().isoformat():
        raise SpotRefreshRequired('Históricos pendientes del último cierre UTC. Pulsa Actualizar históricos.')
    symbol=args.get('symbol','BTCUSDT');interval=args.get('interval','4h')
    key=symbol+':'+interval
    if tool=='get_kairos_ohlcv':
        value=json.loads(json.dumps(snapshot.get('histories',{}).get(key,{})))
        if value.get('status')=='DATA_ERROR':return value
        limit=args.get('limit',200)
        records=value.get('records',[])
        if value.get('status')=='OK' and isinstance(limit,int) and 1<=limit<=999:
            if len(records)<limit:
                return dict(value,status='DATA_ERROR',records=[],reason=f'Insufficient closed candles: {len(records)}/{limit}')
            value.update(records=records[-limit:],count=limit,snapshot_observed_utc=snapshot.get('history_observed_utc'))
            return value
    elif tool=='get_kairos_indicators':
        value=snapshot.get('indicators',{}).get(key)
        if value and args.get('history',300)==value.get('history_candles'):return json.loads(json.dumps(value))
    elif tool=='get_kairos_cycle_phase' and set(args)<= {'symbol'}:
        value=snapshot.get('cycles',{}).get(symbol)
        if value:return json.loads(json.dumps(value))
    raise SpotRefreshRequired('Series no disponibles en esta carga. Pulsa Actualizar históricos.')

MARKET_PROVIDERS=(('KUCOIN_MCP_URL','KuCoin Spot','get_kairos_kucoin_spot_prices','get_kairos_kucoin_history_snapshot'),
                  ('BINANCE_MCP_URL','Binance Spot','get_kairos_spot_prices','get_kairos_dashboard_snapshot'))

class PrimaryUnavailable(RuntimeError):
    def __init__(self,status):
        self.http_status=status
        super().__init__('Binance market service unavailable')

class KuCoinSpotUnavailable(RuntimeError):
    pass


class BackupUnavailable(RuntimeError):
    pass

def _backup_allowed(exc):
    if isinstance(exc, KuCoinSpotUnavailable):return True
    status=_http_status(exc)
    if status is not None:return status in (418,429,500,502,503,504)
    pending=[exc];seen=set()
    while pending:
        current=pending.pop()
        if id(current) in seen:continue
        seen.add(id(current))
        if isinstance(current,(TimeoutError,httpx.TimeoutException,httpx.NetworkError,ConnectionError)):return True
        # MCP transports may wrap timeout/connection failures in exception groups.
        name=type(current).__name__.lower()
        msg=str(current).lower()
        if 'timeout' in name or 'timed out' in msg or 'connection refused' in msg or 'connection reset' in msg or 'all connection attempts failed' in msg or 'failed to connect' in msg:return True
        pending.extend(getattr(current,'exceptions',()) or ())
        pending.extend(e for e in (getattr(current,'__cause__',None),getattr(current,'__context__',None)) if e)
    return False

def market_source():
    # Label only; missing observations never substitute prices.
    with _BINANCE_SNAPSHOT_LOCK:
        snapshot = _BINANCE_SNAPSHOT
        spot = snapshot.get('spot') if isinstance(snapshot, dict) else None
        return (spot.get('source') or 'KuCoin Spot') if isinstance(spot, dict) else 'KuCoin Spot'

def _save_snapshot(result):
    # Called under the snapshot lock; no remote requests while holding it.
    global _BINANCE_SNAPSHOT
    target=_BINANCE_SNAPSHOT_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary=target.with_name(target.name+'.'+uuid.uuid4().hex+'.tmp')
    try:
        temporary.write_text(json.dumps(result))
        os.chmod(temporary,0o600)
        os.replace(temporary,target)
    finally:
        temporary.unlink(missing_ok=True)
    _BINANCE_SNAPSHOT=result


async def _spot_call(env_name, tool):
    # Bound connection, MCP handshake and tool invocation together.
    state = getattr(g, 'kairos_state', {}) if has_app_context() else {}
    args = {'symbols': [('PUMP' if t=='PUMPFUN' else t)+'USDT' for t in state['active_tokens']]} if state.get('portfolio7') else {}
    return await asyncio.wait_for(call_mcp(env_name, tool, args), timeout=_mcp_timeout(env_name, tool))


def _refresh_binance_snapshot():
    # load_live_dashboard serializes callers. Preserve provider observation time.
    try:
        previous=_read_binance_snapshot()
        cached=previous.get('spot',{})
        observed,_=_validate_spot_payload(cached)
        age=(datetime.now(timezone.utc)-datetime.fromisoformat(observed.replace('Z','+00:00'))).total_seconds()
        if 0 <= age < 60:
            return json.loads(json.dumps(cached))
    except (RuntimeError, ValueError, KeyError, TypeError):
        pass
    fallback=None
    for i,(env,source,tool,_) in enumerate(MARKET_PROVIDERS):
        try:
            if not os.getenv(env,'').strip():raise RuntimeError(env+' no configurada')
            pause=_active_mcp_pause(env)
            if pause:raise pause
            spot=_accept_mcp_response(env,asyncio.run(_spot_call(env,tool)))
            if spot.get('status')!='OK':
                if (env == 'KUCOIN_MCP_URL' and spot.get('status') == 'DATA_ERROR'
                        and spot.get('source') == source and spot.get('provider') == 'KUCOIN'
                        and spot.get('reason') == 'KuCoin API status not OK'
                        and spot.get('records') == []):
                    raise KuCoinSpotUnavailable('KuCoin API returned no Spot quotes')
                status=spot.get('http_status')
                if status in (500,502,503,504):raise PrimaryUnavailable(status)
                if spot.get('error_category')=='NETWORK' or any(t in str(spot.get('reason','')).lower() for t in ('timeout','timed out','network unavailable','connection refused','connection reset')):
                    raise TimeoutError('Market provider network unavailable')
                raise ValueError('Invalid Spot response from '+source)
            if spot.get('source')!=source:raise ValueError('Unexpected Spot source')
            _validate_spot_payload(spot)
            if i:fallback={'active':True,'primary':'KuCoin Spot','provider':source,'reason':'PRIMARY_UNAVAILABLE'}
            break
        except Exception as exc:
            if i:raise BackupUnavailable('Binance de respaldo no devolvió una valoración completa y vigente.') from exc
            if not _backup_allowed(exc):raise
    with _BINANCE_SNAPSHOT_LOCK:
        try: result=json.loads(json.dumps(_read_binance_snapshot()))
        except SpotRefreshRequired: result={}
        result.update(status='OK',policy='MANUAL_SNAPSHOT',source=spot['source'],
                      as_observed_utc=spot['as_observed_utc'],spot=spot, fallback=fallback)
        _save_snapshot(result)
    return spot


_HISTORY_FETCH_LOCK=threading.Lock()

def _validate_history_bundle(result,source,day):
    if result.get('status')!='OK' or result.get('policy')!='MANUAL_SNAPSHOT' or result.get('source')!=source:
        raise ValueError('Historical provider response invalid')
    histories=result.get('histories',{})
    expected={t+'USDT:1d' for t in MCP_MARKET_TOKENS}
    if set(histories)!=expected:raise ValueError('Historical token coverage incomplete')
    for key,value in histories.items():
        if value.get('status')!='OK' or value.get('source')!=source or not value.get('records'):
            raise ValueError('Historical series incomplete or mixed provider')
        if value.get('symbol')+':1d'!=key or value.get('interval')!='1d' or value.get('closed_only') is not True:
            raise ValueError('Invalid historical series identity')
        last=value['records'][-1]
        if datetime.fromisoformat(last['close_utc'].replace('Z','+00:00'))!=datetime.fromisoformat(day+'T00:00:00+00:00'):
            raise ValueError('Historical data missing last UTC close')
        # All actual daily records are strictly consecutive; never join providers or fill gaps.
        previous=None
        for bar in value['records']:
            opening=datetime.fromisoformat(bar['open_utc'].replace('Z','+00:00'))
            closing=datetime.fromisoformat(bar['close_utc'].replace('Z','+00:00'))
            from datetime import timedelta
            if opening.utcoffset()!=timedelta(0) or opening.time()!=datetime.min.time() or closing-opening!=timedelta(days=1) or (previous is not None and opening!=previous):
                raise ValueError('Invalid or discontinuous UTC historical bars')
            previous=closing
            if bar.get('source',source)!=source or any(isinstance(bar[k],bool) for k in ('open','high','low','close')):raise ValueError('Invalid historical bar source/number')
            nums=[float(bar[k]) for k in ('open','high','low','close')]
            if any(not math.isfinite(n) or n<=0 for n in nums) or not nums[2]<=min(nums[0],nums[3])<=max(nums[0],nums[3])<=nums[1]:
                raise ValueError('Invalid historical OHLC')
    for key,value in result.get('indicators',{}).items():
        if key not in expected or value.get('source')!=source or value.get('interval')!='1d' or value.get('closed_only') is not True:
            raise ValueError('Invalid or mixed historical indicators')
    return histories


def _refresh_history_snapshot():
    with _HISTORY_FETCH_LOCK:
        day=datetime.now(timezone.utc).date().isoformat()
        try:previous=_read_binance_snapshot()
        except SpotRefreshRequired:previous={}
        if previous.get('history_day_utc')==day:
            return {'status':'OK','cached':True,'source':previous.get('history_source','Binance Spot'),'day_utc':day}
        for i,(env,source,_,tool) in enumerate(MARKET_PROVIDERS):
            try:
                if not os.getenv(env,'').strip():raise RuntimeError(env+' no configurada')
                pause=_active_mcp_pause(env)
                if pause:raise pause
                result=_accept_mcp_response(env,asyncio.run(call_mcp(env,tool,{})))
                if result.get('status')!='OK':
                    status=result.get('http_status')
                    if status in (500,502,503,504):raise PrimaryUnavailable(status)
                    if result.get('error_category')=='NETWORK':raise TimeoutError('Historical provider network unavailable')
                    raise ValueError('Historical response incomplete: '+str(result.get('reason',''))[:120])
                histories=_validate_history_bundle(result,source,day)
                break
            except Exception as exc:
                if i or not _backup_allowed(exc):raise
        if datetime.now(timezone.utc).date().isoformat()!=day:raise RuntimeError('UTC day changed during history load')
        with _BINANCE_SNAPSHOT_LOCK:
            try:current=json.loads(json.dumps(_read_binance_snapshot()))
            except SpotRefreshRequired:current={'status':'OK','policy':'MANUAL_SNAPSHOT'}
            archives=current.setdefault('history_by_source',{})
            if current.get('histories'):
                old_source=current.get('history_source','Binance Spot')
                archives[old_source]={k:current.get(k) for k in ('histories','indicators','cycles','history_day_utc','history_observed_utc')}
            for key in ('histories','indicators','cycles'):current[key]=result.get(key,{})
            current.update(history_source=source,history_day_utc=day,history_observed_utc=datetime.now(timezone.utc).isoformat())
            archives[source]={k:current.get(k) for k in ('histories','indicators','cycles','history_day_utc','history_observed_utc')}
            _save_snapshot(current)
        _invalidate_historical_cache()
        return {'status':'OK','cached':False,'source':source,'day_utc':day,'fallback_active':i==1}


def call_mcp_resilient(env_name, tool, args=None):
    """Fresh MCP sessions each attempt; retry only gateway errors/timeouts.

    Keep diagnostics/HTML and the live market loader on a shared retry policy.
    Never retry authorization, application errors, or malformed URLs.
    """
    if env_name == 'BINANCE_MCP_URL':
        return _snapshot_response(tool,args)
    key = _historical_key(env_name, tool, args)
    if key is not None:
        with _HIST_LOCK:
            if key in _HIST_CACHE:
                return json.loads(json.dumps(_HIST_CACHE[key]))
            key_lock = _HIST_KEY_LOCKS.setdefault(key, threading.Lock())
        with key_lock:
            with _HIST_LOCK:
                if key in _HIST_CACHE:
                    return json.loads(json.dumps(_HIST_CACHE[key]))
            result = _call_mcp_with_retries(env_name, tool, args)
            if isinstance(result, dict) and result.get('status') != 'DATA_ERROR':
                with _HIST_LOCK:
                    # Bounded memory; retain only today's closed daily history.
                    if len(_HIST_CACHE) >= _HIST_MAX_KEYS:
                        _HIST_CACHE.clear()
                    _HIST_CACHE[key] = json.loads(json.dumps(result))
            return result
    return _call_mcp_with_retries(env_name, tool, args)

_MCP_PAUSE_LOCK=threading.Lock()
_MCP_PAUSES={}

class MCPRateLimitError(RuntimeError):
    def __init__(self,status,until):
        self.http_status=status
        self.retry_at_utc=until.astimezone(timezone.utc).isoformat()
        self.retry_after_seconds=max(0,math.ceil((until-datetime.now(timezone.utc)).total_seconds()))
        super().__init__('Proveedor temporalmente limitado; consultas en pausa')

def _active_mcp_pause(env_name):
    with _MCP_PAUSE_LOCK:pause=_MCP_PAUSES.get(env_name)
    if pause and pause[1]>datetime.now(timezone.utc):
        error=MCPRateLimitError(*pause)
        error.provider='KUCOIN' if env_name=='KUCOIN_MCP_URL' else 'BINANCE'
        return error
    return None

def _accept_mcp_response(env_name,data):
    if env_name not in ('BINANCE_MCP_URL','KUCOIN_MCP_URL') or not isinstance(data,dict) or data.get('http_status') not in (418,429):return data
    now=datetime.now(timezone.utc)
    try:
        raw=data.get('retry_at_utc','')
        until=datetime.fromisoformat(raw.replace('Z','+00:00'))
        if until.tzinfo is None or until<=now:raise ValueError('Invalid deadline')
    except (ValueError,TypeError,AttributeError):
        from datetime import timedelta
        until=now+timedelta(seconds=900 if data['http_status']==418 else 60)
    with _MCP_PAUSE_LOCK:_MCP_PAUSES[env_name]=(data['http_status'],until)
    error=MCPRateLimitError(data['http_status'],until)
    error.provider='KUCOIN' if env_name=='KUCOIN_MCP_URL' else 'BINANCE'
    raise error

def _call_mcp_with_retries(env_name, tool, args):
    pause=_active_mcp_pause(env_name)
    if pause:raise pause
    for attempt in range(len(MCP_RETRY_DELAYS) + 1):
        try:
            return _accept_mcp_response(env_name,asyncio.run(call_mcp(env_name, tool, args)))
        except Exception as exc:
            status = _http_status(exc)
            timeout = isinstance(exc, (TimeoutError, httpx.TimeoutException)) or 'timeout' in type(exc).__name__.lower()
            if isinstance(exc,MCPRateLimitError) or status in (418,429) or attempt >= len(MCP_RETRY_DELAYS) or (status not in RETRY_HTTP_CODES and not timeout):
                raise
            delay = MCP_RETRY_DELAYS[attempt]
            app.logger.warning('MCP transient retry provider=%s tool=%s attempt=%s http_status=%s wait_s=%s',
                               'binance' if env_name=='BINANCE_MCP_URL' else 'hyperliquid', tool,
                               attempt + 1, status if status is not None else 'timeout', delay)
            time.sleep(delay)


def market_cache_status():
    """Only metadata from last valid observation; stale valuations are never served."""
    with _MARKET_LOCK:
        observed = _MARKET_CACHE['observed']
        stored = _MARKET_CACHE['stored']
    age = round(max(0.0, time.monotonic() - stored), 1) if observed else None
    primary_pause=_active_mcp_pause('KUCOIN_MCP_URL')
    backup_pause=_active_mcp_pause('BINANCE_MCP_URL')
    pause=min((primary_pause,backup_pause),key=lambda p:p.retry_at_utc) if primary_pause and backup_pause else None
    try: history=_read_binance_snapshot()
    except SpotRefreshRequired: history={}
    history_day=history.get('history_day_utc')
    return {'source':market_source(),'fallback_active':market_source()=='Binance Spot','primary_provider':'KuCoin Spot',
            'backup_configured':bool(os.getenv('BINANCE_MCP_URL')),'primary_configured':bool(os.getenv('KUCOIN_MCP_URL')),
            'history_day_utc':history_day,
            'history_current':history_day==datetime.now(timezone.utc).date().isoformat(),
            'history_source':history.get('history_source','Binance Spot') if history_day else None,
            'retry_at_utc':pause.retry_at_utc if pause else None,
            'http_status':pause.http_status if pause else None,
            'last_valid_observed_at':observed, 'cache_age_seconds':age,
            'cache_state':'SNAPSHOT' if observed else 'EMPTY', 'refresh_policy':'PORTFOLIO_OR_MANUAL', 'spot_is_live':False}


def _http_status(exc):
    """Find real HTTP status through wrappers without logging URL or headers."""
    seen=set()
    pending=[exc]
    while pending:
        current=pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current,(MCPRateLimitError,PrimaryUnavailable)):return current.http_status
        if isinstance(current, httpx.HTTPStatusError):
            return current.response.status_code
        for nxt in (getattr(current, '__cause__', None), getattr(current,'__context__',None)):
            if nxt is not None:
                pending.append(nxt)
        group=getattr(current, 'exceptions', None)
        if group:
            pending.extend(group)
    return None

def diagnostic_error(exc, scope):
    error_id=uuid.uuid4().hex[:10]
    http_status=_http_status(exc)
    etype=type(exc).__name__
    msg=str(exc).lower()
    # Safe structured logging: never log exception text, headers, URLs or tokens.
    app.logger.error('Kairos MCP failure ID=%s scope=%s exception=%s http_status=%s',
                     error_id,scope,etype,http_status if http_status is not None else 'n/a')
    if isinstance(exc,BackupUnavailable):
        category='BACKUP_UNAVAILABLE';hint=str(exc)
    elif getattr(exc,'provider',None)=='KUCOIN':
        category='KUCOIN_RATE_LIMIT';hint='KuCoin está temporalmente en pausa. Respeta el próximo intento permitido.'
    elif isinstance(exc,SpotRefreshRequired):
        category='REFRESH_REQUIRED';hint=str(exc)
    elif http_status==418:
        category='BINANCE_IP_BLOCKED';hint='Binance bloqueó temporalmente la IP del servidor. Consultas en pausa.'
    elif http_status in (401,403):
        category='AUTH'; hint='El MCP respondió con un error de autorización.'
    elif http_status in (404,405,406,415):
        category='ENDPOINT'; hint='Revisa la ruta MCP o la negociación del protocolo HTTP.'
    elif http_status == 429:
        category='RATE_LIMIT'; hint='El MCP aplicó un límite de solicitudes.'
    elif http_status is not None and http_status >= 500:
        category='UPSTREAM_HTTP'; hint='El servicio MCP devolvió un error del servidor.'
    elif http_status is not None:
        category='UPSTREAM_HTTP'; hint='El servicio MCP devolvió una respuesta HTTP fallida.'
    elif 'no configurada' in msg:
        category='NOT_CONFIGURED'; hint='Falta configurar la URL MCP.'
    elif 'url debe usar https' in msg:
        category='INVALID_URL'; hint='La URL MCP debe usar HTTPS.'
    elif isinstance(exc,(TimeoutError,httpx.TimeoutException)) or 'timeout' in etype.lower():
        category='TIMEOUT';hint='Se agotó el tiempo de espera del servicio MCP.'
    elif 'stale' in msg or 'spot vencido' in msg:
        category='STALE_DATA';hint='Las cotizaciones no cumplen el límite de frescura.'
    elif 'missing one' in msg or 'invalid records' in msg:
        category='INCOMPLETE_DATA';hint='La respuesta no contiene todas las cotizaciones requeridas.'
    else:
        category='MCP_ERROR';hint='Consulta los logs privados usando el ID del error.'
    return {'code':category,'message':hint,'error_id':error_id,
            'exception_type':etype,'http_status':http_status,
            'retry_at_utc':getattr(exc,'retry_at_utc',None),
            'retry_after_seconds':getattr(exc,'retry_after_seconds',None)}

def pretty_error(exc):
    if isinstance(exc, RuntimeError) and ('no configurada' in str(exc) or 'debe usar HTTPS' in str(exc)):
        return str(exc)
    return 'MCP sin respuesta válida. Revisar conectividad y logs de Render.'

def fmt_money(v):
    return f"${v:,.0f}" if abs(v) >= 100 else f"${v:,.2f}"

def fmt_price(v):
    """Display token price with up to five decimals, retaining raw arithmetic precision."""
    if v is None or not math.isfinite(float(v)) or v <= 0:
        return 'N/D'
    if 0 < v < 0.00001:
        return '$<0.00001'
    return f'${v:,.5f}'.rstrip('0').rstrip('.')

def fmt_pct(v):
    return f"{v:.1f}%"

def tone_from_drift(d, band_pp=None, target=None):
    # The same MASTER-approved band drives classification and visual styling.
    band=relative_band(PARAMETERS) if band_pp is None else float(band_pp)
    if not math.isfinite(band) or band < 0:
        raise SheetDataError('DRIFT_BAND_PP: invalid band')
    return drift_tone(d,band*target if target is not None else band)

def custody_summary(prices):
    sums={'HODL_bloqueado':0.0,'Core_estrategico':0.0,'Exchange_declarado':0.0}
    for token, units in SNAPSHOT['custody_core_blocked__core_strategic__exchange'].items():
        price=prices.get('PUMP' if token=='PUMPFUN' else token)
        if price is None:
            continue
        for key,qty in zip(sums,units):
            sums[key]+=float(qty)*price
    return sums

def executive_risk_index(rows, physical_usdt):
    """PRI v1: transparent 0-100 exposure proxy; not VaR or a forecast."""
    crypto=sum(float(r['value']) for r in rows)
    total=crypto+float(physical_usdt)
    if total<=0 or crypto<=0 or not rows:return None
    weights=[float(r['value'])/crypto for r in rows]
    targets=[float(r['target']) for r in rows]
    liquidity_pct=100*float(physical_usdt)/total
    concentration=max(weights)*100
    drift=sum(abs(w-t) for w,t in zip(weights,targets))*50
    exposure=100*crypto/total
    # All components are dimensionless risk proxies with explicit caps.
    score=round(min(100,0.35*exposure+0.35*min(100,concentration*3)+0.30*min(100,drift*4)),1)
    label='elevado' if score>=70 else 'moderado' if score>=40 else 'bajo'
    largest=max(range(len(rows)),key=lambda i:weights[i])
    over=max(range(len(rows)),key=lambda i:weights[i]-targets[i])
    top=rows[largest]
    explanation=(f'Riesgo {label}: exposición a cripto de {exposure:.1f}% (${crypto:,.2f}). '
        f"{top['token']} concentra el {100*weights[largest]:.1f}% de la cartera cripto.")
    excess=max(0.,(weights[over]-targets[over])*crypto)
    if excess>0.005:
        explanation+=(f" {rows[over]['token']} es el token más sobreponderado: "
            f'{100*weights[over]:.1f}% frente a una meta de {100*targets[over]:.1f}%, '
            f'un exceso referencial de ${excess:,.2f} '
            f'({100*(weights[over]-targets[over]):.1f} pp).')
    else:explanation+=' No hay tokens por encima de su peso objetivo.'
    explanation+=f' La desviación agregada frente a metas es {drift:.1f} pp.'
    return {'explanation':explanation,'score':score,'exposure_pct':round(exposure,1),
            'concentration_pct':round(concentration,1),'drift_pct':round(drift,1),
            'liquidity_pct':round(liquidity_pct,1),
            'label':'Elevado' if score>=70 else 'Moderado' if score>=40 else 'Bajo',
            'model':'PRI v1 · proxy exposición 35% + concentración 35% + drift 30%; no VaR'}


def _btc_weekly_chart(weeks, daily_records, published_cl_date):
    """Chart from published BTC CL to last closed UTC week, with confirmed 5L/5R pivots.

    The source of the CL is MASTER, not a candidate from the market provider.
    No incomplete weeks, inferred OHLC, or automatic Elliott pivot edits.
    """
    from datetime import date, timedelta
    if not published_cl_date:
        return {'candles':[], 'pivots':[], 'reason':'BTC CL publicado no disponible'}
    try:
        cl_day=date.fromisoformat(str(published_cl_date)[:10])
    except ValueError:
        return {'candles':[], 'pivots':[], 'reason':'Fecha CL BTC inválida'}
    cl_monday=(cl_day-timedelta(days=cl_day.weekday())).isoformat()
    start=next((i for i,w in enumerate(weeks) if w['week_start']>=cl_monday),None)
    if start is None:
        return {'candles':[], 'pivots':[], 'reason':'Histórico 1W no cubre CL publicado'}
    # Strict 5L/5R uses the FULL history, including pre-CL weeks.
    # Never count the current UTC week as one of the five right-hand weeks.
    today=datetime.now(timezone.utc).date()
    weeks=[w for w in weeks if date.fromisoformat(w['week_end'])<today]
    start=next((i for i,w in enumerate(weeks) if w['week_start']==cl_monday),None)
    if start is None:return {'candles':[],'pivots':[],'reason':'Histórico 1W no cubre semana CL publicada'}
    swings=[]
    radius=5
    for i in range(radius,len(weeks)-radius):
        w=weeks[i];window=weeks[i-radius:i+radius+1]
        days=[date.fromisoformat(v['week_start']) for v in window]
        if any(days[j+1]-days[j]!=timedelta(days=7) for j in range(len(days)-1)):continue
        neighbors=window[:radius]+window[radius+1:]
        confirmed=(date.fromisoformat(weeks[i+radius]['week_end'])+timedelta(days=1)).isoformat()+'T00:00:00Z'
        if all(w['high']>v['high'] for v in neighbors):
            swings.append({'index':i,'kind':'H','price':float(w['high']),'date':w['high_date'],'confirmed_at_utc':confirmed})
        if all(w['low']<v['low'] for v in neighbors):
            swings.append({'index':i,'kind':'L','price':float(w['low']),'date':w['low_date'],'confirmed_at_utc':confirmed})
    # Show the last actual confirmed extrema; do not invent alternating points.
    chosen=[p for p in swings if p['index']>=start][-3:]
    # Weekly open is Monday's daily open; never synthesize it from previous close.
    daily_open={}
    for rec in daily_records or []:
        try:
            day=date.fromisoformat(str(rec['open_utc'])[:10])
            value=float(rec['open'])
            if math.isfinite(value) and value>0:daily_open[day.isoformat()]=value
        except (ValueError,TypeError,KeyError):continue
    candles=[]
    for w in weeks[start:]:
        opening=daily_open.get(w['week_start'])
        if opening is None or not w['low']<=opening<=w['high']:
            return {'candles':[],'pivots':[], 'reason':'OHLC semanal incompleto: apertura no verificable'}
        candles.append({'date':w['week_end'],'week_start':w['week_start'],'open':opening,
                        'high':float(w['high']),'low':float(w['low']),'close':float(w['close'])})
    return {'candles':candles,'pivots':[{**v,'index':v['index']-start} for v in chosen],
            'pivot_rule':'5L/5R · 1W UTC cerrado','cl_week':cl_monday,
            'reason':None if len(chosen)==3 else 'Menos de tres pivotes 5L/5R confirmados desde CL'}

def cached_btc_weekly_regime(published_cl_date=None):
    """Read the explicit full historical snapshot; never request market data here."""
    from wave_structure import full_utc_weeks
    from datetime import date, timedelta
    def unavailable(code,reason):
        return {'status':code,'regime':'N/D','source':None,'reason':reason,
                'candles':[],'pivots':[]}
    try:snapshot=_read_binance_snapshot()
    except SpotRefreshRequired:
        return unavailable('HISTORY_REQUIRED','Sin históricos BTC. Actualiza históricos en Configuración → Estado de conexiones MCP.')
    today=datetime.now(timezone.utc).date()
    if snapshot.get('history_day_utc')!=today.isoformat():
        return unavailable('HISTORY_REQUIRED','Históricos pendientes del último cierre UTC. Actualiza históricos en Configuración → Estado de conexiones MCP.')
    data=(snapshot.get('histories') or {}).get('BTCUSDT:1d') or {}
    if not(data.get('status')=='OK' and data.get('source') in ('KuCoin Spot','Binance Spot') and
           data.get('symbol')=='BTCUSDT' and data.get('interval')=='1d' and data.get('closed_only') is True):
        return unavailable('DATA_ERROR','Serie BTC diaria no disponible o inválida. Revisa los históricos en Configuración.')
    records=data.get('records') or []
    try:
        last_close=datetime.fromisoformat(records[-1]['close_utc'].replace('Z','+00:00'))
        if last_close!=datetime.combine(today,datetime.min.time(),timezone.utc):raise ValueError('Stale daily history')
        weeks=[w for w in full_utc_weeks(records) if date.fromisoformat(w['week_end'])<today]
    except (ValueError,KeyError,TypeError,IndexError):
        return unavailable('DATA_ERROR','Histórico BTC incompleto o sin el último cierre diario UTC.')
    if len(weeks)<21:
        return unavailable('INSUFFICIENT_HISTORY','Se requieren al menos 21 semanas BTC completas para calcular SMA20 y pendiente.')
    latest_sunday=today-timedelta(days=today.weekday()+1)
    dates=[date.fromisoformat(w['week_start']) for w in weeks[-21:]]
    if weeks[-1]['week_end']!=latest_sunday.isoformat() or any(b-a!=timedelta(days=7) for a,b in zip(dates,dates[1:])):
        return unavailable('INSUFFICIENT_HISTORY','Faltan semanas BTC consecutivas o el último cierre semanal UTC.')
    closes=[float(w['close']) for w in weeks]
    last=closes[-1];sma20=sum(closes[-20:])/20;prev=sum(closes[-21:-1])/20
    if last>sma20*1.02 and sma20>prev:regime='ALCISTA'
    elif last<sma20*.98 and sma20<prev:regime='BAJISTA'
    else:regime='LATERAL'
    return {'status':'OK','source':data['source'],'regime':regime,'btc_close':last,
            'sma20':sma20,'week':weeks[-1]['week_end'],
            **_btc_weekly_chart(weeks,records,published_cl_date)}

@app.route('/api/portfolio/btc-trend')
def portfolio_btc_trend_status():
    return jsonify(cached_btc_weekly_regime((g.kairos_state.get('wave_pivots',{}).get('BTC') or {}).get('cl_date')))


def historical_bsi(prices):
    # This is an archived 4H-synchronized MCP sample, NOT a live BSI signal.
    # Do NOT mix old TradingView anchors with current Binance quotes for trading.
    archive=list(BSI_ARCHIVE)
    out=[]
    for row in archive:
        if row['token']=='BTC':continue
        try: value=float(row['sample_bsi']) if row['sample_bsi'] is not None else None
        except (TypeError,ValueError): value=None
        out.append({'token':row['token'],'bsi':round(value,2) if value is not None else None,
                    'status':'MCP_ARCHIVE_INFO_ONLY'})
    return {'status':'INFORMATIVE_ONLY','anchor_date':'2026-10-05',
            'basis':'Muestra MCP histórica 4H archivada en Google Sheets (candidata, no homologada)',
            'sample_close_utc':archive[0]['sample_close_utc'] if archive else None,
            'signals_enabled':False,
            'note':'BSI SELL BLOQUEADO: anclas, baseline y HWM monetizado sin certificar.',
            'rows':sorted(out,key=lambda x:(x['bsi'] is None,-(x['bsi'] or 0)))}

def forecast_sensitivity(rows, usdt):
    btc_value=next((r['value'] for r in rows if r['token']=='BTC'),0.0)
    base=sum(r['value'] for r in rows)+usdt
    shocks=[-30,-15,0,15,30]
    return {'status':'ILLUSTRATIVE_ONLY','model':'BTC price shock, altcoins and USDT unchanged, no transactions',
            'base_portfolio':base,'btc_units':SNAPSHOT['holdings_total']['BTC'],
            'scenarios':[{'btc_change_pct':s,'portfolio_value':round(base+btc_value*s/100,2),
                          'portfolio_change_pct':round((btc_value*s/100)/base*100,2) if base else 0} for s in shocks],
            'official_forecast':'NOT_CONNECTED','note':'NO es Forecast O2-O5 ni predicción. Falta motor y precios hipotéticos por onda.'}

def portfolio_profitability(rows):
    """Rank indicative unrealized P&L by user-declared average acquisition cost. Missing != zero."""
    results=[]
    for row in rows:
        basis=COST_BASIS.get(row['token'])
        if not isinstance(basis,(int,float)) or isinstance(basis,bool) or basis <= 0 or row['units'] <= 0:
            continue
        pnl=row['units']*(row['price']-basis)
        results.append({'token':row['token'],'cost_basis_usdt':basis,'pnl_usdt':round(pnl,2),
                        'pnl_pct':round((row['price']/basis-1)*100,2)})
    return {'status':'PARTIAL' if len(results)<len(rows) else 'OK',
            'basis':'P&L no realizado estimado vs costo promedio declarado por usuario',
            'verified_count':len(results),'missing_count':len(rows)-len(results),
            'top5':sorted(results,key=lambda r:r['pnl_pct'],reverse=True)[:5]}

def core_dashboard(prices):
    rows=[]
    portfolio_crypto=0.0
    for token in g.kairos_state.get('active_tokens', TOKENS):
        key = 'PUMPFUN' if token == 'PUMPFUN' else token
        market_key = 'PUMP' if token == 'PUMPFUN' else token
        price = prices[market_key]
        units = float(SNAPSHOT['holdings_total'].get(key, 0))
        value = units*price
        portfolio_crypto += value
        custody = SNAPSHOT['custody_core_blocked__core_strategic__exchange'].get(key, [0,0,0])
        rows.append({'token':market_key,'tier':TIERS[token], 'target':TARGETS[token],
                     'units':units,'hodl_units':float(custody[0]),'core_units':float(custody[1]),
                     'exchange_units':float(custody[2]),'reserved_sell_units':float(SNAPSHOT.get('reserved_sell_units_by_token',{}).get(key,0)),
                     'price':price,'value':value,
                     'avg_cost':float(COST_BASIS[market_key]) if isinstance(COST_BASIS.get(market_key),(int,float)) and COST_BASIS.get(market_key)>0 else None,
                     'pnl_pct':(price/float(COST_BASIS[market_key])-1)*100 if isinstance(COST_BASIS.get(market_key),(int,float)) and COST_BASIS.get(market_key)>0 else None})
    for row in rows:
        row['weight']=row['value']/portfolio_crypto if portfolio_crypto else 0
        row['drift_pp']=(row['weight']-row['target'])*100
        band=relative_band(PARAMETERS)
        row['drift_relative_pct']=relative_drift(row['weight'],row['target'])
        row['drift_band_pp']=band*row['target']
        row['status']=classify_relative(row['weight'],row['target'],band)
    liquidity=SNAPSHOT['physical_total_USDT']
    trading=SNAPSHOT['trading_real_fixed_USDT']
    total_value = portfolio_crypto+liquidity
    btc_usdt_spot = prices['BTC']
    total_btc_equivalent = btc_equivalent(total_value, btc_usdt_spot)
    return {
        'rows': rows,
        'crypto_value': portfolio_crypto,
        'usdt_total':liquidity,
        'usdt_operating':max(0,SNAPSHOT['kairos_operating_USDT_before_commitments']-SNAPSHOT.get('reserved_buy_usdt',0)),
        'pending_buy_usdt':SNAPSHOT.get('reserved_buy_usdt',0),
        'pending_buy_usdt_verified':SNAPSHOT.get('reserved_buy_usdt_verified',0),
        'quarantined_venue_usdt':SNAPSHOT.get('quarantined_venue_usdt',0),
        'foreign_quote_pending':SNAPSHOT.get('foreign_quote_pending',[]),
        'trading_reserve':trading,
        'total_value':total_value,
        'total_btc_equivalent':total_btc_equivalent,
        'btc_usdt_spot':btc_usdt_spot,
        'usdt_pct':liquidity/total_value if total_value else 0,
        'crypto_pct':portfolio_crypto/total_value if total_value else 0,
        'snapshot_date':SNAPSHOT['units_snapshot_as_of'],
        'note':f"Google Sheets PUBLICADO {g.kairos_state['control']['snapshot_id']} · Corte {SNAPSHOT['units_snapshot_as_of']}. No se leen balances privados de exchanges.",
        'liquidity_venues':SNAPSHOT['liquidity_venues_USDT'],
        'liquidity_floor_usdt':total_value*approved_numeric('STRUCTURAL_USDT_TARGET'),
        'liquidity_headroom_usdt':liquidity-total_value*approved_numeric('STRUCTURAL_USDT_TARGET'),
        'custody_summary':custody_summary(prices),
        'profitability': portfolio_profitability(_active_rows(rows)),
        'bsi_historical':historical_bsi(prices),
        'forecast_sensitivity':forecast_sensitivity(rows,liquidity)
    }

def _validate_spot_payload(data, *, required_tokens=None):
    if data.get('status') != 'OK':
        raise RuntimeError('Binance MCP DATA_ERROR')
    records = data.get('records')
    if not isinstance(records, list):
        raise RuntimeError('Invalid records')
    expected_source=data.get('source')
    if expected_source not in ('Binance Spot','KuCoin Spot'):
        raise ValueError('Unknown Spot source')
    if not records or len(records)>len(MCP_MARKET_TOKENS):raise ValueError('Invalid Spot record count')
    prices={}
    for record in records:
        s=record['symbol']
        if record.get('source',expected_source)!=expected_source:raise ValueError('Mixed Spot sources')
        if not s.endswith('USDT') or s[:-4] not in MCP_MARKET_TOKENS or s[:-4] in prices:raise ValueError('Duplicate or invalid Spot pair')
        if isinstance(record['price'],bool):raise ValueError('Boolean Spot price')
        value=float(record['price'])
        if not (value > 0 and value < float('inf')):
            raise ValueError('Invalid price')
        prices[s[:-4]]=value
    required = set(('PUMP' if t == 'PUMPFUN' else t) for t in ((getattr(g,'kairos_state',{}).get('active_tokens', TOKENS) if has_app_context() else TOKENS) if required_tokens is None else required_tokens))
    if not required.issubset(prices):
        raise RuntimeError('Missing one or more Kairos assets')
    observed = data.get('as_observed_utc')
    if not isinstance(observed, str):
        raise ValueError('Missing Spot timestamp')
    timestamp=datetime.fromisoformat(observed.replace('Z','+00:00'))
    if timestamp.tzinfo is None:raise ValueError('Spot timestamp must declare timezone')
    age=(datetime.now(timezone.utc)-timestamp.astimezone(timezone.utc)).total_seconds()
    if age < -30 or age > 180:
        raise SpotRefreshRequired('La observación Spot caducó. Pulsa Actualizar Spot.')
    return observed,prices

def _load_live_dashboard_uncached(*, force=False):
    data=_refresh_binance_snapshot() if force else _snapshot_response('get_kairos_spot_prices')
    observed,prices=_validate_spot_payload(data)
    dashboard=core_dashboard(prices)
    with _MARKET_LOCK:
        _MARKET_CACHE.update(stored=time.monotonic(),observed=observed,prices=dict(prices))
    return observed,dashboard

def load_live_dashboard(*, force=False):
    # One in-flight market fetch per application process, shared by all pages.
    # The cache contains a real timestamp and is never used beyond TTL.
    with _FETCH_LOCK:
        return _load_live_dashboard_uncached(force=force)

def top_n(rows, key, n=5, reverse=True, predicate=None):
    items = rows
    if predicate:
        items = [r for r in rows if predicate(r)]
    return sorted(items, key=key, reverse=reverse)[:n]

def as_table(title, columns, rows, subtitle=''):
    return {'title':title, 'subtitle':subtitle, 'columns':columns, 'rows':rows}

def bar_card(title, subtitle, items):
    maxv = max([abs(i.get('value',0)) for i in items] or [1])
    return {'title':title,'subtitle':subtitle,'max':maxv or 1,'items':items}

def _active_rows(rows):
    return [row for row in rows if not (
        row['tier'] == 'RETIRADO' and
        row['units'] == row['target'] == row.get('reserved_sell_units', 0) == 0
    )]


def _active_dashboard(dashboard):
    rows = _active_rows(dashboard['rows'])
    tokens = {row['token'] for row in rows}
    bsi = dashboard['bsi_historical']
    return {**dashboard, 'rows': rows,
            'bsi_historical': {**bsi, 'rows': [row for row in bsi['rows'] if row['token'] in tokens]}}


def _weekly_context_for_positions(slug, rows):
    # Shared CL -> weekly O1 -> O2 Fibonacci source for every scenario.
    # The historical C1/C2 archive is NEVER inverted to synthesize O1.
    from concurrent.futures import ThreadPoolExecutor
    from pivot_preload import archive_candidates, ARCHIVE_A1, PRE_RESET_MACRO_A1, FORECAST_CH_OVERRIDES
    from kairos_sheets_features import read_ranges

    def read_archive(range_name):
        try:
            rows = read_ranges({'archive': range_name})['archive']
            return {row['token']: row for row in archive_candidates(rows, g.kairos_state['parameters'])}
        except Exception:
            return {}

    archive_by_token = read_archive(ARCHIVE_A1)
    if slug == 'forecast':
        backup = read_archive(PRE_RESET_MACRO_A1)
        for token, row in backup.items():
            if row.get('cycle_high') and not archive_by_token.get(token, {}).get('cycle_high'):
                archive_by_token[token] = {**row, 'record_origin': PRE_RESET_MACRO_A1}
        for token, reference in FORECAST_CH_OVERRIDES.items():
            archive_by_token[token] = {**archive_by_token.get(token, {}), **reference}
    pub=g.kairos_state['wave_pivots']
    def weekly_reference(row):
        token=row['token']; source_token='PUMPFUN' if token=='PUMP' else token
        published = pub.get(token, {})
        archived = archive_by_token.get(source_token, {})
        if slug == 'forecast' and (
                published.get('cl_status') in ('VALIDADO', 'CONFIRMADO')
                or ((published.get('waves') or {}).get('o1') or {}).get('status') in ('VALIDADO', 'CONFIRMADO')):
            return token, resolve_weekly_wave_context(source_token, published, archived, {})
        if slug=='compras':
            from buy_weekly_policy import published_buy_impulse
            if published_buy_impulse(pub.get(token,{})) is not None:
                return token,resolve_long_term_buy(source_token,pub.get(token,{}),{})
        try:
            if source_token=='HYPE':
                data=call_mcp_resilient('HYPERLIQUID_MCP_URL','get_hype_spot_ohlcv',
                    {'interval':'1d','start_date':'2024-11-29','limit':750})
            else:
                # For proposed previews, retain the dated CL week even
                # when 365-day history would begin after the CL.
                from cl_review_history import fetch_closed_binance_history
                candidate_cl=(pub.get(token,{}) or {}).get('cl_date') or (archive_by_token.get(source_token,{}) or {}).get('cl_date')
                if candidate_cl:
                    data=fetch_closed_binance_history(call_mcp_resilient,token,candidate_cl)
                else:
                    data=call_mcp_resilient('BINANCE_MCP_URL','get_kairos_ohlcv',
                        {'symbol':token+'USDT','interval':'1d','limit':365})
            return token,(resolve_long_term_buy(source_token,pub.get(token,{}),data,archive_by_token.get(source_token,{})) if slug=='compras'
                else resolve_weekly_wave_context(source_token,pub.get(token,{}),
                archive_by_token.get(source_token,{}),data))
        except Exception:
            if slug == 'forecast':
                return token, resolve_weekly_wave_context(source_token, published, archived, {})
            return token,{'status':'MCP_DATA_ERROR','eligible':False,'levels':None,
                'history':{'status':'DATA_ERROR'},'anchors':None, 'reason':'MCP_REQUERIDO_NO_DISPONIBLE'}
    with ThreadPoolExecutor(max_workers=6) as pool:
        return dict(pool.map(weekly_reference, rows))

def _forecast_pivot_rows(rows, weekly_context):
    pivot_rows=[]
    for r in rows:
        ctx=weekly_context[r['token']]
        anchors=ctx.get('anchors') or {}
        pair=ctx.get('levels') or {}
        w=g.kairos_state['wave_pivots'].get(r['token'],{})
        pivot_rows.append({'token':r['token'],'c1':pair.get('c1'),'c2':pair.get('c2'),
            'ref382':pair.get('ref382'),'ref786':pair.get('ref786'),
            'cycle_low':anchors.get('CL'),'o1':anchors.get('O1'),
            'o1_date':anchors.get('O1_date'),
            'cycle_high':anchors.get('CH'), 'ch_date':anchors.get('CH_date'), 'ch_source':anchors.get('CH_source'),
            'cl_source':anchors.get('CL_source'), 'weekly_checked':ctx.get('weekly_checked'),
            'macro_o1':True,
            'cl_date':anchors.get('CL_date'),
            'published_cl':w.get('cycle_low'),'published_cl_date':w.get('cl_date'),
            'cl_status':w.get('cl_status','PROPUESTO'),'waves':w.get('waves',{}),
            'anchor_state':ctx.get('status')})
    return pivot_rows

def build_mode_payload(slug, d, observed):
    if slug == 'balancer':
        payload = balancer_report(d, observed)
        payload['custody_comparison'] = balancer_custody_report(_active_rows(d['rows']))
        return payload

    d = _active_dashboard(d)
    rows = sorted(d['rows'], key=lambda x: x['value'], reverse=True)
    band=relative_band(PARAMETERS)
    under = top_n(rows, key=lambda r: r['drift_pp'], n=6, reverse=False, predicate=lambda r: r['drift_pp'] < -band*r['target']-1e-9)
    over = top_n(rows, key=lambda r: r['drift_pp'], n=6, reverse=True, predicate=lambda r: r['drift_pp'] > band*r['target']+1e-9)
    sellable_over = [r for r in over if r['token'] != 'BTC']
    bsi_rows = [r for r in d['bsi_historical']['rows'] if r['bsi'] is not None]
    top_bsi = sorted(bsi_rows, key=lambda x: x['bsi'], reverse=True)[:6]
    top_pos = rows[0]
    top3_conc = sum(r['weight'] for r in rows[:3])
    usdt_gap = d['liquidity_floor_usdt'] - d['usdt_total']
    fibo_allocations=defaults_from_master(g.kairos_state['parameters'])
    o2_weights=fibo_allocations['o2']
    c1_budget = d['total_value'] * 0.25 * (o2_weights[1]/100)  # historical Fib 50% = O2C2
    c2_budget = d['total_value'] * 0.25 * (o2_weights[2]/100)  # historical Fib 61.8% = O2C3
    deficits = [abs(r['drift_pp']) for r in under]
    deficits_sum = sum(deficits) or 1

    common = {
        'generated_at': observed,
        'read_only': True,
        'status_badge': market_source()+' MCP',
        'snapshot_note': d['note'],
        'callouts': []
    }

    if slug == 'resumen':
        return {
            **common,
            'metrics':[
                {'label':'Patrimonio total','value':fmt_money(d['total_value']),'help':'Cripto + USDT físico consolidado','tone':'primary'},
                {'label':'Liquidez total','value':fmt_money(d['usdt_total']),'help':fmt_pct(d['usdt_pct']*100) if False else f"{fmt_pct(d['usdt_pct']*100)} del patrimonio",'tone':'ok'},
                {'label':'Mayor posición','value':top_pos['token'],'help':f"{fmt_pct(top_pos['weight']*100)} · {fmt_money(top_pos['value'])}",'tone':'primary'},
                {'label':'Snapshot base','value':d['snapshot_date'],'help':'Unidades estáticas; precios en línea por MCP','tone':'neutral'},
            ],
            'highlights':[
                f"{len(over)} activos sobreponderados y {len(under)} infraponderados con la banda de ±1 pp.",
                f"La liquidez consolidada equivale a {fmt_pct(d['usdt_pct']*100)} del patrimonio.",
                f"La concentración Top 3 representa {fmt_pct(top3_conc*100)} de la manga cripto.",
            ],
            'bars':[
                bar_card('Distribución por token','Peso relativo dentro de la manga cripto',[
                    {'label':r['token'], 'value':r['weight']*100, 'display':fmt_pct(r['weight']*100), 'tone':tone_from_drift(r['drift_pp'],target=r['target'])}
                    for r in rows[:8]
                ]),
                bar_card('Liquidez por venue','USDT físico confirmado por venue',[
                    {'label':k, 'value':v, 'display':fmt_money(v), 'tone':'ok'}
                    for k,v in sorted(d['liquidity_venues'].items(), key=lambda x:x[1], reverse=True) if v > 0
                ])
            ],
            'tables':[
                as_table('Posiciones actuales',['Token','Precio','Valor','Peso','Target','Estado'],[
                    [r['token'], fmt_price(r['price']), fmt_money(r['value']), fmt_pct(r['weight']*100), fmt_pct(r['target']*100), r['status']] for r in rows
                ], 'Base de unidades del snapshot + valoración Spot Binance'),
                as_table('Custodia estimada',['Segmento','Valor aprox.'],[
                    ['HODL bloqueado', fmt_money(d['custody_summary']['HODL_bloqueado'])],
                    ['Core estratégico', fmt_money(d['custody_summary']['Core_estrategico'])],
                    ['Exchange declarado', fmt_money(d['custody_summary']['Exchange_declarado'])],
                ], 'No consulta balances privados.')
            ],
            'callouts':[{'tone':'info','title':'Lectura del modo','text':'Esta página resume el mismo tipo de información que Kairos Resumen muestra en ChatGPT, pero en formato visual ejecutivo.'}]
        }

    if slug in ('compras','forecast'):
        p=d['total_value']; cash=d['usdt_total']; trading=d['trading_reserve']
        max_percent=(100*max(0.0,cash-trading)/p) if p else 0.0
        reserves=budgets_from_master(g.kairos_state['parameters'],cash,trading,p,
                               buy_commitments=d.get('pending_buy_usdt',0))
        reference_cap=reserves['compras_max']
        purchase_tokens=[{'token':r['token'],'tier':r['tier'],'price':r['price'],'weight':r['weight'],'target':r['target'],
            'current_usdt':r['value'],'units':r['units'],'reserved_sell_units':r.get('reserved_sell_units',0),
            'gap_usdt':max(0.0,(r['target']-r['weight'])*d['crypto_value']),
            'c1_price':None,
            'c2_price':None, 'venue': ('Binance' if g.kairos_state.get('portfolio7') and r['token']!='HYPE' else TOKEN_VENUES.get(r['token']))}
            for r in d['rows']]
        purchase_current={'P':p,'cash':cash,'trading':trading,'cash_pct':d['usdt_pct']*100,
             'floor':approved_numeric('STRUCTURAL_USDT_TARGET')*p,'max_percent':max_percent,'reference_cap':reference_cap,'gross_non_qf_cap':max(0.0,cash-trading),'confirmed_buy_commitments':d.get('pending_buy_usdt',0),
             'crypto_value':d['crypto_value'], 'liquidity_reserves':reserves,
             'weekly_first_usdt':reserves['weekly_uncommitted'],'balancer_extension_usdt':reserves['balancer_uncommitted']}
    if slug in ('compras','forecast'):
        weekly_context=_weekly_context_for_positions(slug, purchase_tokens)
        weekly_levels={token:(ctx.get('levels') or {}) for token,ctx in weekly_context.items()}
        weekly_histories={token:ctx.get('history',{'status':'N/D'}) for token,ctx in weekly_context.items()}
    if slug == 'compras':
        from orders_workflow import registered_orders, purchase_order_states
        order_states=purchase_order_states(registered_orders())
        from orders_inbox import zero_weight_purchase_states
        order_states=zero_weight_purchase_states({'tokens':purchase_tokens,'weekly_context':weekly_context,'forecast_o2_allocation':o2_weights,'buy_stage_weights':{t:(fibo_allocations['o4'] if c.get('mode')=='O4' else o2_weights) for t,c in weekly_context.items()},'buy_order_states':order_states})
        from order_classification import classify_buy_order
        classes={}
        for row in purchase_tokens:
            token=row['token'];mode=weekly_context.get(token,{}).get('mode')
            stage_weights=fibo_allocations['o4'] if mode=='O4' else o2_weights
            prefix='O4' if mode=='O4' else 'O2'
            classes[token]={prefix+'C'+str(j+1):classify_buy_order(spot=row['price'],
                target=(weekly_levels.get(token) or {}).get(key),stage_pct=stage_weights[j],
                state=order_states.get(token,{}).get(prefix+'C'+str(j+1),'PROPUESTA'))
                for j,key in enumerate(('ref382','c1','c2','ref786'))}
        return {'buy_order_classifications':classes,'buy_order_states':order_states,'o2_histories':weekly_histories,'generated_at':observed,'status_badge':market_source()+' MCP · SIMULACIÓN','snapshot_note':d['note'],
            'kind':'compras', 'current':purchase_current, 'tokens':purchase_tokens,
            'venue_free_usdt':cash_from_snapshot(g.kairos_state['snapshot']),
            'token_venues':{r['token']:r['venue'] for r in purchase_tokens},
            'o2_level_reference':'MCP_WEEKLY_PROPOSED_OR_VALIDATED_SIMULATION_ONLY',
            'forecast_o2_allocation':o2_weights, 'o2_levels':weekly_levels,
            'buy_eligibility':{t:bool(c.get('eligible',False)) for t,c in weekly_context.items()},
            'buy_stage_weights':{t:(fibo_allocations['o4'] if c.get('mode')=='O4' else o2_weights)
                                  for t,c in weekly_context.items()},
            'weekly_context':weekly_context,
            'drift_band_relative_pct':relative_band(PARAMETERS),
            'structural_liquidity_target':approved_numeric('STRUCTURAL_USDT_TARGET'),
            'notes':['Presupuesto O2/O4: todo USDT no QF, utiliza primero liquidez semanal y después Reserva Balancer asignada, sin doble asignación.','Compras: P1/P2 = CL/O1 para O2; O2/O3 para O4 cuando el impulso esté publicado completo y sea coherente.',
             'O2 aplica sus pesos; O4 sus pesos; retroceso alcista genérico utiliza pesos O2 publicados.',
             'Sin pareja canónica fechada y coherente: USDT 0. PROPUESTO permite simulación, nunca ejecución real; compra solo INFRA y fondo no gastado queda en USDT.',
             'Ventas ordinarias y Forecast hipotético no heredan este bloqueo. Simulación no genera órdenes.']}
        buy_rows=[]
        for r in under:
            share = abs(r['drift_pp'])/deficits_sum
            buy_rows.append([r['token'], fmt_pct(r['weight']*100), fmt_pct(r['target']*100), f"{r['drift_pp']:.1f} pp", fmt_money(c1_budget*share), fmt_money(c2_budget*share)])
        return {
            **common,
            'metrics':[
                {'label':'USDT operativo','value':fmt_money(d['usdt_operating']),'help':'Antes de compromisos y fees','tone':'ok'},
                {'label':'O2C2 Fib 50% · presupuesto orientativo','value':fmt_money(c1_budget),'help':'Tramo variable del 25% de P','tone':'primary'},
                {'label':'O2C3 Fib 61.8% · presupuesto orientativo','value':fmt_money(c2_budget),'help':'Tramo variable del 25% de P','tone':'primary'},
                {'label':'Activos con déficit','value':str(len(under)),'help':'Con banda de -1 pp','tone':'warn'},
            ],
            'highlights':[
                'Referencias históricas C1/C2 equivalen a O2C2 (50%) y O2C3 (61.8%), respectivamente; no son órdenes nuevas.',
                'Esta página todavía no trae anchors O2/O4 ni calcula precios límite finales.',
                'La distribución mostrada es visual y proporcional al déficit actual de composición.',
            ],
            'bars':[
                bar_card('Déficit por token','Prioridad relativa para nuevas compras',[
                    {'label':r['token'],'value':abs(r['drift_pp']),'display':f"{r['drift_pp']:.1f} pp",'tone':'warn'} for r in under
                ])
            ],
            'tables':[
                as_table('Candidatos estructurales',['Token','Peso actual','Target','Déficit','O2C2 ref. Fib 50%','O2C3 ref. Fib 61.8%'], buy_rows,
                         'Montos referenciales; los precios Fib y la estructura aún no están conectados.')
            ],
            'callouts':[{'tone':'warn','title':'Pendiente de integración','text':'Para igualar la salida de ChatGPT faltan los anchors aprobados O1/O3/O4, los precios Fib y las órdenes existentes por exchange.'}]
        }

    if slug == 'ventas':
        stage1=PARAMETERS.get('SALES_STAGE_1',{})
        stage2=PARAMETERS.get('SALES_STAGE_2',{})
        if stage1.get('value')!='SELL_SOBRE_EXCHANGE_FREE_FIRST' or stage1.get('status')!='APROBADO' or stage2.get('value')!='SELL_REST_MINIMIZE_SQUARED_PP_DRIFT' or stage2.get('status')!='APROBADO_SIMULACION':
            raise SheetDataError('VENTAS: etapa 2 optimizada aún no aprobada en MASTER')
        p=d['total_value']; cash=d['usdt_total']
        custody=SNAPSHOT['custody_core_blocked__core_strategic__exchange']
        sell_tokens=[]
        # Todos los activos no-BTC son potenciales fuentes de venta una vez agotados los sobreponderados.
        # El inventario disponible se limita a Exchange confirmado por snapshot, no a Core/HODL.
        for r in d['rows']:
            # BTC appears in the weights comparator; optimizer sets hard SELL cap=0.
            key='PUMPFUN' if r['token']=='PUMP' else r['token']
            exch=max(0.0,float(custody.get(key,[0,0,0])[2]))
            value=max(0.0,exch*r['price'])
            excess=max(0.0,(r['weight']-r['target'])*d['crypto_value'])
            sell_tokens.append({'token':r['token'],'price':r['price'],'weight':r['weight'],
                                'target':r['target'],'exchange_units':exch,
                                'units':r['units'],'tier':r['tier'],'reserved_sell_units':float(r.get('reserved_sell_units',0)),
                                'max_usdt':min(excess,value), 'free_exchange_usdt':value,
                                'overweight':r['drift_pp']>band*r['target']+1e-9})
        return {'generated_at':observed,'status_badge':market_source()+' MCP · SIMULACIÓN','snapshot_note':d['note'],'kind':'ventas','current':{'P':p,'cash':cash,'cash_pct':d['usdt_pct']*100,'floor':approved_numeric('STRUCTURAL_USDT_TARGET')*p,'max_percent':max(100*policy_numeric('SLIDER_MAX_SIMULATED_USDT_TARGET',{'APROBADO_SIMULACION'}),d['usdt_pct']*100),'default_percent':100*approved_numeric('ORDINARY_DEFAULT_USDT_TARGET'),'trading':d['trading_reserve'],'band_relative_pct':band},'tokens':sell_tokens, 'notes':['Solo SELL; BTC NEVER SELL. No se altera Core/HODL.','Slider hasta la meta simulada configurada en Google Sheets; 40% no es límite del simulador.','Inventario referencial de Exchange; usuario declara 0 órdenes y 0 fills pendientes, sin certificación remota del exchange.']}
        needed = max(0.0, usdt_gap)
        sell_rows=[]
        for r in sellable_over:
            excess_value = max(0.0, (r['weight']-r['target']) * d['crypto_value'])
            sell_rows.append([r['token'], fmt_pct(r['weight']*100), fmt_pct(r['target']*100), f"+{r['drift_pp']:.1f} pp", fmt_money(excess_value), 'SELL'])
        return {
            **common,
            'metrics':[
                {'label':'USDT actual','value':fmt_money(d['usdt_total']),'help':f"{fmt_pct(d['usdt_pct']*100)} del patrimonio",'tone':'ok'},
                {'label':'Meta 40% USDT','value':fmt_money(d['liquidity_floor_usdt']),'help':'Objetivo estructural actual','tone':'neutral'},
                {'label':'Gap a cubrir','value':fmt_money(needed),'help':'0 si ya se cumple el piso','tone':'danger' if needed>0 else 'ok'},
                {'label':'Activos vendibles','value':str(len(sellable_over)),'help':'Sobreponderados, excluyendo BTC','tone':'danger'},
            ],
            'highlights':[
                'Modo Ventas es solo SELL; no compra ni rebalancea después de vender.',
                'BTC permanece en NEVER SELL.',
                'Las ventas reales deben respetar Core, HODL y reservas por órdenes pendientes.',
            ],
            'bars':[
                bar_card('Exceso de peso','Fuentes potenciales de liquidez',[
                    {'label':r['token'],'value':r['drift_pp'],'display':f"+{r['drift_pp']:.1f} pp",'tone':'danger'} for r in sellable_over
                ])
            ],
            'tables':[
                as_table('Propuesta preliminar de venta',['Token','Peso actual','Target','Exceso','Valor teórico','Lectura'], sell_rows,
                         'Valores teóricos; no se aplican límites de unidades disponibles ni ventas ya reservadas.')
            ],
            'callouts':[{'tone':'info','title':'Lectura del modo','text':'La vista replica el espíritu del reporte de Ventas en ChatGPT: objetivo de liquidez, activos fuente y restricciones principales.'}]
        }

    if slug == 'tradingbot' and False: # disabled in KairosWeb; GPT-only
        tb_policy={'reserve_usdt':d['trading_reserve'],
            'max_loss_fraction':approved_numeric('QF_ACCOUNT_RISK_PER_TRADE'),
            'max_margin_fraction':approved_numeric('QF_MARGIN_CAP_PER_POSITION'),
            'max_risk_total_fraction':approved_numeric('QF_ACCOUNT_RISK_TOTAL'),
            'max_positions':int(approved_numeric('MAX_OPEN_POSITIONS')),
            'max_leverage':approved_numeric('MAX_LEVERAGE'),
            'min_rr':approved_numeric('RISK_REWARD_MIN'),
            'power_buying_reference':policy_numeric('QF_POWER_BUYING_REFERENCE',{'REFERENCIA_USUARIO_NO_BALANCE'})}
        allowed=tradingbot_universe()
        watch = [r for r in rows if r['token'] in allowed]
        return {
            **common,
            'tb_risk_policy':tb_policy,
            'metrics':[
                {'label':'Reserva Trading','value':fmt_money(d['trading_reserve']),'help':'Bolsa separada de Quantfury','tone':'primary'},
                {'label':'Activos watchlist','value':str(len(watch)),'help':'Núcleo táctico inicial','tone':'neutral'},
                {'label':'Motor táctico','value':'Preliminar','help':'No conectado aún al framework 4H','tone':'warn'},
                {'label':'Acciones habilitadas','value':'Solo lectura','help':'Sin envío de órdenes','tone':'ok'},
            ],
            'highlights':[
                'TradingBot debe vivir separado del portafolio estructural y de las compras por tramos O2C1–O2C4.',
                'La vista actual sirve como base visual del estado táctico y la reserva disponible.',
                'Falta integrar señales 1H/4H, SL/TP y el tamaño fijo por posición.',
            ],
            'bars':[
                bar_card('Watchlist base','Activos principales para análisis táctico',[
                    {'label':r['token'],'value':r['value'],'display':fmt_money(r['value']),'tone':'primary'} for r in watch
                ])
            ],
            'tables':[
                as_table('Activos tácticos',['Token','Precio','Tier','Valor actual','Rol'],[
                    [r['token'], fmt_price(r['price']), r['tier'], fmt_money(r['value']), 'WATCH / SETUP'] for r in watch
                ], 'Todavía no hay setups LONG/SHORT calculados por la web.')
            ],
            'callouts':[{'tone':'warn','title':'Pendiente de integración','text':'Para igualar TradingBot ChatGPT faltan estructuras de entrada, stop, take profit, timeframe activo y tamaño por posición.'}]
        }

    if slug == 'alertas':
        alert_rows=[]
        for r in rows:
            if abs(r['drift_pp']) > relative_band(PARAMETERS)*r['target']+1e-9:
                alert_rows.append([r['token'], 'Composición', f"{r['drift_pp']:+.1f} pp", 'Revisar peso vs target'])
        for r in top_bsi[:4]:
            if r['bsi'] > 20:
                alert_rows.append([r['token'], 'BSI', f"{r['bsi']:+.1f}%", 'Posible vigilancia BSI (info only)'])
        if d['liquidity_headroom_usdt'] < 0:
            alert_rows.append(['USDT', 'Liquidez', fmt_money(d['liquidity_headroom_usdt']), 'Piso 40% comprometido'])
        return {
            **common,
            'metrics':[
                {'label':'Activos monitoreados','value':'12','help':'Universo Spot Kairos','tone':'primary'},
                {'label':'Watch flags','value':str(len(alert_rows)),'help':'Pre-alertas visuales','tone':'warn'},
                {'label':'Liquidez headroom','value':('+' if d['liquidity_headroom_usdt']>=0 else '-') + fmt_money(abs(d['liquidity_headroom_usdt'])),'help':'Frente al piso 40%','tone':'ok' if d['liquidity_headroom_usdt']>=0 else 'danger'},
                {'label':'Motor horario','value':'Pendiente','help':'1H · 4H · 1D aún no integrados','tone':'neutral'},
            ],
            'highlights':[
                'Alertas en la web serán de vigilancia, no de ejecución automática.',
                'Aquí se muestran pre-alertas útiles mientras se integra el motor oficial de proximidad.',
                'La salida final deberá respetar timeframe y política horaria Kairos.',
            ],
            'bars':[
                bar_card('Activos a vigilar','Se priorizan mayores desviaciones y BSI alto',[
                    {'label':r['token'],'value':abs(r['drift_pp']),'display':f"{r['drift_pp']:+.1f} pp",'tone':tone_from_drift(r['drift_pp'],target=r['target'])}
                    for r in sorted(rows, key=lambda x: abs(x['drift_pp']), reverse=True)[:8]
                ])
            ],
            'tables':[
                as_table('Pre-alertas vigentes',['Activo','Tipo','Lectura','Acción sugerida'], alert_rows or [['—','—','—','Sin watch flags relevantes']],
                         'Esta tabla aún no usa zonas O2/O3/O4/O5 ni alertas por proximidad exacta.')
            ],
            'callouts':[{'tone':'info','title':'Lectura del modo','text':'La idea es que esta página muestre el equivalente visual de Kairos Alertas: qué revisar, por qué y con qué prioridad.'}]
        }

    if slug == 'forecast':
        pivot_rows=_forecast_pivot_rows(purchase_tokens, weekly_context)
        # Both O3/O5 allocation pairs come from the currently PUBLICADO Sheet.
        # If either is pending, malformed or no longer totals 100%, fail closed.
        split_o3=(approved_numeric('O3_BTC_PROCEEDS_FRACTION'),approved_numeric('O3_USDT_PROCEEDS_FRACTION'))
        split_o5=(approved_numeric('O5_BTC_PROCEEDS_FRACTION'),approved_numeric('O5_USDT_PROCEEDS_FRACTION'))
        if any(x < 0 or x > 1 or not math.isfinite(x) for x in (*split_o3,*split_o5)) or any(abs(sum(pair)-1)>1e-8 for pair in (split_o3,split_o5)):
            raise SheetDataError('12_PARAMETROS_KAIROS: reparto BTC/USDT O3/O5 debe sumar 100% en cada onda')
        return {'generated_at':observed,'status_badge':market_source()+' MCP · SIMULACIÓN','snapshot_note':d['note'],
            'average_cost_usdt':{r['token']:r.get('avg_cost') for r in d['rows']},
            'kind':'forecast', 'current':purchase_current,'tokens':purchase_tokens, 'custody':{('PUMP' if k=='PUMPFUN' else k):v for k,v in SNAPSHOT['custody_core_blocked__core_strategic__exchange'].items()}, 'cash_total':d['usdt_total'], 'trading_reserve':d['trading_reserve'],
            'pivot_rows':pivot_rows, 'o2_source':'PREVIOUS_CH_PROPOSED_CL',
            'custody_policy':g.kairos_state['custody_policy'],
            'c1_share':defaults_from_master(g.kairos_state['parameters'])['o2'][1]/100,
            'official_o3_split':split_o3[0], 'official_o3_usdt_split':split_o3[1],
            'official_o5_split':split_o5[0], 'official_o5_usdt_split':split_o5[1],
            'o3_liquidity_target':approved_numeric('STRUCTURAL_USDT_TARGET'),
            'forecast_fibo_allocations':__import__('forecast_fibo_policy').defaults_from_master(g.kairos_state['parameters']),
            'reference_type':'O2_ANCHORED_TO_CL_AND_MACRO_O1',
            'notes':['Retrocesos simulados 38.2%, 50%, 61.8% y 78.6%; máximo USDT físico menos ReservaTrading QF, sin tope de 25% P.',
               'Las columnas históricas C1 Fib 50% y C2 Fib 61.8% se presentan como O2C2 y O2C3; no son órdenes activas.',
               'O1 propuesto se calcula como retroceso entre el CH anterior y el CL del nuevo ciclo.',
               'O2/O3/O4/O5 son escenarios hipotéticos con parámetros ajustables; no son señales Elliott ni objetivos aprobados.',
               'La simulación de Forecast NO calcula BTC acumulado oficial ni probabilidades. Sin órdenes ni fills.']}

    if slug == 'benchmark':
        return {
            **common,
            'metrics':[
                {'label':'Patrimonio base','value':fmt_money(d['total_value']),'help':'Punto de comparación','tone':'primary'},
                {'label':'Top 3 concentración','value':fmt_pct(top3_conc*100),'help':'Mayor concentración del sleeve cripto','tone':'warn'},
                {'label':'Liquidez actual','value':fmt_pct(d['usdt_pct']*100),'help':'USDT consolidado / patrimonio','tone':'ok'},
                {'label':'Desviaciones activas','value':str(len(over)+len(under)),'help':'Activos fuera de la banda ±1 pp','tone':'neutral'},
            ],
            'highlights':[
                'Benchmark sirve como punto de partida para comparar portafolios o estructuras alternativas.',
                'La página muestra la base visual del portafolio vigente con targets y estado.',
                'Todavía no compara una segunda cartera o escenario externo.',
            ],
            'bars':[
                bar_card('Peso actual vs target','Referencia rápida de composición',[
                    {'label':r['token'],'value':r['weight']*100,'display':f"{fmt_pct(r['weight']*100)} / {fmt_pct(r['target']*100)}",'tone':tone_from_drift(r['drift_pp'],target=r['target'])} for r in rows[:8]
                ])
            ],
            'tables':[
                as_table('Base de benchmark',['Token','Peso actual','Target','Desvío','Estado'],[
                    [r['token'], fmt_pct(r['weight']*100), fmt_pct(r['target']*100), f"{r['drift_pp']:+.1f} pp", r['status']] for r in rows
                ], 'Usar esta vista como baseline antes de comparar otra estructura.')
            ],
            'callouts':[{'tone':'info','title':'Próxima fase','text':'Luego podemos añadir benchmark lado a lado entre portafolio actual, estructura objetivo y variantes simuladas.'}]
        }

    if slug == 'rotation':
        pairs=[]
        for src, dst in zip(sellable_over[:5], under[:5]):
            pairs.append([src['token'], dst['token'], f"{src['drift_pp']:+.1f} pp", f"{dst['drift_pp']:.1f} pp", 'Rotación simulada'])
        return {
            **common,
            'metrics':[
                {'label':'Fuentes potenciales','value':str(len(sellable_over)),'help':'Activos sobreponderados','tone':'danger'},
                {'label':'Destinos potenciales','value':str(len(under)),'help':'Activos infraponderados','tone':'warn'},
                {'label':'USDT operativo','value':fmt_money(d['usdt_operating']),'help':'Caja potencial de soporte','tone':'ok'},
                {'label':'Modo','value':'Simulación','help':'Sin cambios de target ni ejecución','tone':'neutral'},
            ],
            'highlights':[
                'Rotation sirve para explorar cambios entre activos sin alterar la estructura aprobada.',
                'Aquí se muestran fuentes y destinos potenciales de manera visual.',
                'No se envían propuestas automáticas ni se tocan órdenes existentes.',
            ],
            'bars':[
                bar_card('Fuentes de rotación','Activos con mayor sobrepeso',[
                    {'label':r['token'],'value':r['drift_pp'],'display':f"+{r['drift_pp']:.1f} pp",'tone':'danger'} for r in sellable_over
                ]),
                bar_card('Destinos de rotación','Activos con mayor déficit',[
                    {'label':r['token'],'value':abs(r['drift_pp']),'display':f"{r['drift_pp']:.1f} pp",'tone':'warn'} for r in under
                ])
            ],
            'tables':[
                as_table('Matriz preliminar de rotación',['Desde','Hacia','Exceso','Déficit','Lectura'], pairs or [['—','—','—','—','Sin oportunidades claras']],
                         'Emparejamiento visual simple: no representa órdenes finales.')
            ],
            'callouts':[{'tone':'info','title':'Lectura del modo','text':'Equivale a una vista preliminar del modo Rotation para comparar de dónde podría salir capital y hacia dónde podría rotar.'}]
        }

    if slug == 'montecarlo':
        # preliminary workbench, not a real Monte Carlo engine
        percentiles = [
            ('P10', d['forecast_sensitivity']['base_portfolio'] * 0.93),
            ('P50', d['forecast_sensitivity']['base_portfolio']),
            ('P90', d['forecast_sensitivity']['base_portfolio'] * 1.09),
        ]
        return {
            **common,
            'metrics':[
                {'label':'Workbench','value':'Preliminar','help':'Motor probabilístico aún no integrado','tone':'warn'},
                {'label':'Portafolio base','value':fmt_money(d['total_value']),'help':'Punto de partida para escenarios','tone':'primary'},
                {'label':'Proxy downside','value':fmt_money(percentiles[0][1]),'help':'Marcador visual P10 ilustrativo','tone':'danger'},
                {'label':'Proxy upside','value':fmt_money(percentiles[-1][1]),'help':'Marcador visual P90 ilustrativo','tone':'ok'},
            ],
            'highlights':[
                'MonteCarlo aquí es una página preliminar de trabajo, no una simulación estadística real.',
                'Se usa para reservar la experiencia visual antes de conectar el motor formal.',
                'La siguiente fase puede incorporar percentiles, drawdown y comparación entre estructuras.',
            ],
            'bars':[
                bar_card('Percentiles ilustrativos','Marcadores provisionales de dispersión',[
                    {'label':k,'value':v,'display':fmt_money(v),'tone':'primary' if k=='P50' else 'ok' if k=='P90' else 'danger'} for k,v in percentiles
                ])
            ],
            'tables':[
                as_table('Supuestos para futura simulación',['Componente','Estado'],[
                    ['Snapshot base del portafolio','Disponible'],
                    ['Precios spot en línea','Disponible'],
                    ['Motor Monte Carlo','Pendiente'],
                    ['Escenarios O2–O5 oficiales','Pendiente'],
                    ['Comparación entre portafolios','Pendiente'],
                ], 'Esta vista funciona como blueprint visual del modo MonteCarlo.')
            ],
            'callouts':[{'tone':'warn','title':'Importante','text':'Los percentiles mostrados son placeholders visuales y no deben interpretarse como forecast real.'}]
        }

    raise KeyError(slug)


def balancer_custody_report(rows):
    from custody_balancer import CustodyError, compare_custody

    # Use published custody buckets. Their sum is the basis for each transfer.
    state = g.kairos_state
    if state.get('read_only_valuation'):
        return {'error': 'El snapshot solo admite valoración. Revisa la conciliación del Master.'}
    positions = {row['token']: {'tier': row['tier'], 'hodl': row['hodl_units'],
                               'core': row['core_units'], 'exchange': row['exchange_units']}
                 for row in rows}
    reserved = {row['token']: row.get('reserved_sell_units', 0) for row in rows}
    try:
        return compare_custody(positions, state.get('custody_policy'), reserved_exchange=reserved,
                               min_transfer_fraction=.05, btc_hodl_only=state.get('portfolio7',False))
    except CustodyError as exc:
        app.logger.warning('Balancer custody unavailable: %s', exc)
        return {'error': 'No se pudo validar la custodia publicada. Revisa posiciones, metas por Tier y reservas SELL.'}


def balancer_report(d, observed):
    from unified_balancer import consolidate
    rows = sorted(_active_rows(d['rows']), key=lambda row: row['value'], reverse=True)
    parameters = g.kairos_state['parameters']
    budgets = budgets_from_master(parameters, d['usdt_total'], d['trading_reserve'],
                                  d['total_value'], buy_commitments=d.get('pending_buy_usdt', 0))
    reserve = budgets['balancer_max']
    band = relative_band(parameters)

    return {**consolidate(rows, reserve, band, g.kairos_state),
            'generated_at': observed, 'snapshot_note': d['note']}


@app.context_processor
def common_nav():
    return {'spot_source':market_source(), 'nav_modes':[m for m in MODE_DEFS if m['slug'] in ENABLED_MODE_SLUGS], 'portfolio_authenticated':_portfolio_authorized(), 'portfolio_csrf':(session.get('logout_csrf') or session.get('csrf_token','')) if _portfolio_authorized() else ''}

@app.route('/')
def home():
    # Single canonical dashboard/portfolio view. Legacy bookmarks still work.
    return redirect(url_for('integral_portfolio_page'), code=302)

def _published_valuation(dashboard, observed):
    state = g.kairos_state
    cash_verified = state['validation']['Total USDT conciliado'] == 'OK'
    return {
        'status': 'SOLO_LECTURA',
        'source': market_source(),
        'observed_at': observed,
        'snapshot_id': state['control']['snapshot_id'],
        'fecha_corte': state['control']['fecha_corte'],
        'crypto_value': dashboard['crypto_value'],
        'usdt_publicado': dashboard['usdt_total'],
        'cash_status': state['validation']['Total USDT conciliado'],
        'total_value': dashboard['total_value'] if cash_verified else None,
        'unreconciled_fills': state['unreconciled_fills'],
    }

@app.get('/pwa/sw.js')
def pwa_worker():
    return app.send_static_file('pwa/sw.js')


@app.get('/pwa/', strict_slashes=False)
def pwa_launch():
    return render_template('pwa/horizonte.html', master=APP_VERSION)


@app.get('/pwa/portafolio')
def pwa_home():
    return integral_portfolio_page(mobile=True)


@app.route('/mode/portafolio')
def integral_portfolio_page(mobile=False):
    # Both donuts describe the same current Spot-valued physical patrimony.
    # Historic 08_INTEGRAL/Lost stays archival and is never added to the donut.
    capital_distribution = None
    # Retrospective pricing chart intentionally retired by user's design approval.
    # Historical BSI is displayed for information only; no SELL signal.
    spot_breakdown = None
    spot_observed = None
    pnl_report = None
    allocation = None
    categories = None
    portfolio_rows = []
    btc_total = None
    btc_reference_price = None
    bsi_archive = None
    pri = None
    market_trend = {'regime':'N/D'}
    portfolio_diagnostic = None
    attempt_utc = datetime.now(timezone.utc).isoformat().replace('+00:00','Z')
    stage = 'MARKET_SPOT_MCP'
    try:
        # Portfolio entry and manual refresh share the same locked Spot lookup.
        observed, live = load_live_dashboard(force=True)
        if g.kairos_state['read_only_valuation']:
            return render_template('portfolio_read_only.html', master=APP_VERSION,
                                   valuation=_published_valuation(live, observed))
        stage = 'PORTFOLIO_VALUATION'
        # All-or-nothing rendering: no totals/graphs from a partially constructed valuation.
        candidate_rows = live['rows']
        active = _active_dashboard(live)
        active_tokens = {row['token'] for row in active['rows']}
        candidate_pnl = summarize_unrealized(active['rows'])
        expected = {'PUMP' if t=='PUMPFUN' else t for t in g.kairos_state.get('active_tokens', TOKENS)}
        candidate_allocation = portfolio_allocation(candidate_rows,live['usdt_total'],expected_tokens=expected)
        candidate_allocation['items'] = [item for item in candidate_allocation['items']
                                         if item['token'] == 'USDT' or item['token'] in active_tokens]
        candidate_categories = None
        if not mobile:
            candidate_categories = [tier for tier in category_allocation(candidate_rows,expected_tokens=expected) if tier['tokens']]
        capital_candidate = current_capital_distribution(
            candidate_rows, live['usdt_total'], live['trading_reserve'],
            portfolio_total=live['total_value'],expected_tokens=expected)
        if not math.isclose(capital_candidate['total'],candidate_allocation['total'],rel_tol=1e-9,abs_tol=0.01):
            raise ValueError('Allocation y capital por custodia no concilian')
        category_values={item['key']:item['value'] for item in capital_candidate['items']}
        candidate_spot = {'core':category_values['hodl_core'],'exchange':category_values['exchange'],
                          'liquidity':category_values['liquidity'],'trading':category_values['trading'],
                          'total':capital_candidate['total'],'source':market_source()+' MCP + Google Sheets PUBLICADO'}
        spot_breakdown,spot_observed,pnl_report = candidate_spot,observed,candidate_pnl
        capital_distribution=capital_candidate
        allocation,categories,portfolio_rows=candidate_allocation,candidate_categories,active['rows']
        btc_reference_price,btc_total=live['btc_usdt_spot'],live['total_btc_equivalent']
        bsi_archive=active['bsi_historical']
        if not mobile:
            pri=executive_risk_index(candidate_rows,live['usdt_total'])
    except Exception as exc:
        origin='MARKET_SPOT_MCP' if stage=='MARKET_SPOT_MCP' else 'PORTFOLIO_CALCULATION'
        info=diagnostic_error(exc,'portfolio') if stage=='MARKET_SPOT_MCP' else None
        error_id=info['error_id'] if info else uuid.uuid4().hex[:10]
        category=info['code'] if info else 'CALCULATION_ERROR'
        app.logger.error('Portfolio unavailable id=%s origin=%s category=%s class=%s snapshot=%s',
                         error_id,origin,category,type(exc).__name__,g.kairos_state['control']['snapshot_id'])
        portfolio_diagnostic={'status':'DATA_ERROR','origin':origin,'category':category,
                              'error_id':error_id,'checked_utc':attempt_utc,
                              'snapshot_id':g.kairos_state['control']['snapshot_id'],
                              'fecha_corte':g.kairos_state['control']['fecha_corte'],
                              'http_status':info.get('http_status') if info else None,
                              'retry_at_utc':info.get('retry_at_utc') if info else None,
                              'last_valid_spot_utc':market_cache_status()['last_valid_observed_at'],
                              'message':info['message'] if info and (info.get('http_status') in (418,429) or info.get('code') in ('REFRESH_REQUIRED','BACKUP_UNAVAILABLE')) else 'Valoración actual no disponible. No se muestran cifras Spot parciales ni se reutiliza una cotización anterior.'}
    return render_template('portfolio_integral.html', master=APP_VERSION, mobile=mobile,
                           capital_distribution=capital_distribution,
                           spot=spot_breakdown, spot_observed=spot_observed, pnl_report=pnl_report,
                           allocation=allocation, categories=categories, portfolio_rows=portfolio_rows,
                           btc_total=btc_total, btc_reference_price=btc_reference_price,
                           bsi_archive=bsi_archive, pri=pri, market_trend=market_trend, portfolio_diagnostic=portfolio_diagnostic,
                           active_count=len(g.kairos_state.get('active_tokens', TOKENS)),
                           portfolio7=g.kairos_state.get('portfolio7',False),
                           homologation=g.kairos_state.get('homologation')), 503 if mobile and portfolio_diagnostic else 200

def _cycle_order_allowed(side, stage):
    """Orders UI owns only weekly-cycle O2/O4 buys and O3/O5 sells."""
    import re
    side=str(side or '').upper().strip()
    stage=str(stage or '').upper().strip()
    return bool(re.fullmatch(r'O(?:2|4)C[1-4]',stage) if side=='BUY' else
                re.fullmatch(r'O(?:3|5)V[1-4]',stage) if side=='SELL' else False)


def _hype_usdc_quote():
    """Latest native Spot trade. HYPE/USDT is unsuitable for this leg."""
    coin = '@107'  # Native Hyperliquid Spot HYPE/USDC.
    response = requests.post('https://api.hyperliquid.xyz/info', json={'type': 'recentTrades', 'coin': coin}, timeout=4.0)
    response.raise_for_status()
    trades = response.json()
    if not isinstance(trades, list) or not trades:
        raise ValueError('No hay trades recientes para HYPE/USDC')
    if any(row.get('coin') != coin or type(row.get('time')) is not int for row in trades):
        raise ValueError('Respuesta Spot HYPE/USDC incompatible')
    latest = max(trades, key=lambda row: row['time'])
    timestamp = datetime.fromtimestamp(latest['time'] / 1000, tz=timezone.utc)
    age = (datetime.now(timezone.utc) - timestamp).total_seconds()
    price = float(latest['px'])
    if not -30 <= age <= 180 or not math.isfinite(price) or price <= 0:
        raise ValueError('Cotización HYPE/USDC inválida o fuera de vigencia')
    return price, timestamp.isoformat()


def _pwa_weekly_simulation(token, spot, observed):
    from wave_pivots import (PRE_RESET_PIVOTS_RANGE, WavePivotError, closed_days_after,
                             pre_reset_o1, weekly_reference_points, weekly_retracement)

    record = g.kairos_state['wave_pivots'].get(token)
    currency = 'USDC' if token == 'HYPE' else 'USDT'
    source = 'Hyperliquid Spot' if token == 'HYPE' else market_source()
    warnings = []
    try:
        points = weekly_reference_points(record, None)
    except WavePivotError as exc:
        return {'currency': currency, 'issue': str(exc)}
    if len(points) == 1 and points[0]['name'] == 'CL':
        from kairos_sheets_features import read_ranges

        try:
            rows = read_ranges({'backup': PRE_RESET_PIVOTS_RANGE})['backup']
            points = weekly_reference_points(record, pre_reset_o1(rows, token))
            if len(points) < 2:
                warnings.append('Sin O1 previo compatible en 27_PIVOTES_ANTES_20261121.')
        except Exception as exc:
            app.logger.info('PWA pre-reset pivots unavailable class=%s', type(exc).__name__)
            warnings.append('No se pudo leer el respaldo 27_PIVOTES_ANTES_20261121.')
    if len(points) < 2:
        return {**weekly_retracement(points, None, None, None, token, source), 'warnings': warnings}

    now = datetime.now(timezone.utc)
    latest = points[-1]['date']
    if latest > now.date().isoformat():
        return {'currency': currency, 'pivots': points, 'issue': 'Fecha de referencia futura en UTC.'}

    days = None
    try:
        if latest >= (now.date() - timedelta(days=1)).isoformat():
            history = {}
        elif token == 'HYPE':
            env = 'HYPERLIQUID_MCP_URL'
            pause = _active_mcp_pause(env)
            if pause:
                raise pause
            history = _accept_mcp_response(env, asyncio.run(call_mcp(env, 'get_hype_spot_ohlcv',
                {'interval': '1d', 'start_date': latest, 'limit': 1500})))
        else:
            snapshot = _read_binance_snapshot()
            by_source = snapshot.get('history_by_source', {}).get(source, {})
            if snapshot.get('history_source') == source:
                by_source = snapshot
            history = by_source.get('histories', {}).get(token + 'USDT:1d', {})
        days = closed_days_after(history, latest, now.date(), source, token)
    except Exception as exc:
        app.logger.info('PWA daily extremes unavailable class=%s', type(exc).__name__)
        warnings.append('Histórico 1D incompleto o no disponible. Extremo del tramo sin verificar; '
                        'si hay ruptura Spot, se muestra solo la cotización observada.')
    if token == 'HYPE':
        try:
            spot, observed = _hype_usdc_quote()
        except (requests.RequestException, ValueError, TypeError, KeyError, AttributeError, OSError, OverflowError):
            spot, observed = None, None
            warnings.append('Sin cotización HYPE/USDC vigente para evaluar el día abierto.')
    if observed:
        instant = datetime.fromisoformat(observed.replace('Z', '+00:00'))
        age = (datetime.now(timezone.utc) - instant).total_seconds()
        if not -30 <= age <= 180:
            spot, observed = None, None
            warnings.append('Cotización Spot fuera de vigencia para evaluar el día abierto.')
    leg = weekly_retracement(points, days, spot, observed, token, source)
    return {**leg, 'warnings': warnings, 'spot': spot, 'spot_observed': observed}


def _pwa_fibonacci_plan(leg, token, state, buy=None, candidates=()):
    """Return Fibonacci targets and allocations for the Orders simulation."""
    if not leg or not leg.get('levels'):
        return None
    selling = leg['end']['price'] < leg['start']['price']
    groups = [
        ('retroceso', leg['levels']), ('extension', leg['extensions'])]
    from forecast_fibo_policy import ForecastAllocationError

    locked = selling and token == 'BTC'
    side = 'SELL' if selling else 'BUY'
    parameters = state.get('parameters', {})
    rows = [{**level, 'kind': kind} for kind, levels in groups for level in levels]
    warning = None
    try:
        saved = published_allocation(parameters, token, side) if not locked else None
    except OrderAllocationError as exc:
        saved, warning = None, str(exc)

    context = (buy or {}).get('weekly_context', {}).get(token, {})
    stage = 'o5' if selling else 'o4' if context.get('mode') == 'O4' else 'o2'
    snapshot = state.get('snapshot', {})
    base = None
    if locked:
        base = 0.0
    elif selling and not state.get('read_only_valuation'):
        key = 'PUMPFUN' if token == 'PUMP' else token
        custody = snapshot.get('custody_core_blocked__core_strategic__exchange', {}).get(key)
        tier = state.get('tiers', {}).get(key)
        if custody is not None and tier is not None:
            reserved = snapshot.get('reserved_sell_units_by_token', {}).get(key, 0)
            base = sell_capacity_units(token, tier, sum(custody), custody[2], reserved)
    elif not selling:
        if snapshot.get('physical_total_USDT') == 0:
            base = 0.0
        elif buy and not state.get('read_only_valuation') and leg['currency'] == 'USDT':
            if context.get('status') not in (None, 'MCP_DATA_ERROR', 'DATA_ERROR'):
                base = sum((item.get('usdt') or 0.) for item in candidates
                           if item.get('token') == token and item.get('side') == 'BUY'
                           and item.get('category') == 'ESTRUCTURA'
                           and item.get('mode') == 'Compras' and item.get('quote_currency') == 'USDT'
                           and item.get('display_status') == 'PROPUESTA')

    if saved is not None:
        weights = whole_percentages(saved)
        if weights != saved:
            warning = 'Reparto histórico ajustado a enteros para esta simulación.'
    else:
        try:
            weights = (defaults_from_master(parameters, (stage,), require_published=True)[stage]
                       if not locked else [0.] * 4)
            if not locked:
                weights = whole_percentages(weights)
            if selling:
                weights = [0] * len(leg['levels']) + weights
            weights = [weights[index] if index < len(weights) and row['price'] is not None else 0
                       for index, row in enumerate(rows)]
        except ForecastAllocationError as exc:
            weights = [None] * len(rows)
            warning = warning or str(exc)

    has_unpriced_allocation = False
    for row, weight in zip(rows, weights):
        price = row['price']
        if weight and price is None:
            has_unpriced_allocation = True
        allocation = None if weight is None or base is None or (weight and price is None) else base * weight / 100
        value = allocation
        if selling and allocation:
            value = allocation * price
        row.update(weight=weight, allocation=allocation, value=value)

    total_pct = round(sum(weights), 2) if all(weight is not None for weight in weights) else None
    return {'selling': selling, 'locked': locked, 'base': base, 'stage': stage.upper(),
            'saved': saved is not None and weights == saved, 'warning': warning, 'rows': rows, 'total_pct': total_pct,
            'total_value': sum(row['value'] or 0. for row in rows)
            if total_pct is not None and base is not None and not has_unpriced_allocation else None}


@app.get('/mode/compras')
@app.get('/mode/ventas')
def legacy_trade_page():
    token = request.args.get('token')
    return redirect(url_for('orders_inbox_page', **({'token': token} if token is not None else {})))


@app.get('/pwa/ordenes', endpoint='pwa_orders_page')
@app.route('/mode/ordenes')
def orders_inbox_page():
    """Separate market/snapshot gate from independent balance and weekly sources.

    Weekly pivots are required for structural proposals, never for ordinary
    Balancer recommendations. Missing structural quotes must not erase valid
    balance proposals. All outputs remain phase-1, non-executable.
    """
    requested_token = request.args.get('token', 'BTC').upper()
    read_only = request.path.startswith('/pwa/')
    stage='MASTER y Spot MCP'
    try:
        observed,d=load_live_dashboard()  # MUST remain fail-closed.
        d = _active_dashboard(d)
        active_tokens = {row['token'] for row in d['rows']}
        selected = requested_token if requested_token in active_tokens else 'BTC'
        selected_row = next((row for row in d['rows'] if row['token'] == selected), None)
        from orders_workflow import registered_orders

        try:
            records = registered_orders().get('records', [])
        except Exception as exc:
            app.logger.error('Orders lifecycle read error class=%s', type(exc).__name__)
            records = []
        records = [record for record in records if _cycle_order_allowed(record.get('lado'), record.get('tramo'))]
        stage='Balance de portafolio'
        bal=balancer_report(d,observed)
        stage='Estructura semanal MCP'
        structural_note=None
        try:
            buy=build_mode_payload('compras',d,observed)
            blocked=sorted(t for t,c in buy.get('weekly_context',{}).items()
                           if c.get('status') in ('MCP_DATA_ERROR','DATA_ERROR'))
            if blocked:
                structural_note='Estructura incompleta para '+', '.join(blocked)+'. N/D para niveles sin velas 1W suficientes.'
        except Exception as exc:
            app.logger.exception('Orders structure unavailable; balance can still be shown')
            structural_note='Estructura MCP no certificable; niveles Fibonacci N/D. Balance independiente permanece en modo propuesta.'
            tokens=[{'token':r['token'],'price':r['price'],'current_usdt':r['value'],
                     'units':r['units'],'target':r['target']} for r in d['rows']]
            buy={'tokens':tokens,'o2_levels':{},'buy_eligibility':{},
                 'buy_stage_weights':{},'forecast_o2_allocation':[25.,25.,25.,25.],
                 'drift_band_relative_pct':relative_band(PARAMETERS),'weekly_context':{}}
        stage='Ensamblaje de propuestas'
        from orders_inbox import build_order_inbox
        from wave_macro_context import published_wave_levels
        wave_levels=published_wave_levels({token: record for token, record in g.kairos_state['wave_pivots'].items()
                                           if token in active_tokens})
        inbox=build_order_inbox(d,buy,bal,wave_levels=wave_levels)
        inbox['candidates']=[x for x in inbox['candidates'] if _cycle_order_allowed(x.get('side'),x.get('stage'))]
        from orders_inbox import annotate_authorized_coverage, zero_weight_purchase_states, classify_purchase_views
        annotate_authorized_coverage(inbox['candidates'], records)
        zero_weight_purchase_states(buy, records)
        classify_purchase_views(buy, inbox['candidates'], records)
        stage = 'Simulación semanal'
        leg = (_pwa_weekly_simulation(selected, selected_row['price'], observed) if selected_row else None)
        return render_template('orders_web.html', master=APP_VERSION, tokens=sorted(active_tokens),
                               selected=selected, selected_row=selected_row, leg=leg,
                               plan=_pwa_fibonacci_plan(leg, selected, g.kairos_state, buy, inbox['candidates']),
                               issue=structural_note, orders_can_save=_admin_authorized(),
                               orders_csrf=session.get('csrf_token', ''),
                               orders_snapshot=g.kairos_state.get('control', {}).get('snapshot_id', ''))
    except Exception:
        incident = uuid.uuid4().hex[:10]
        app.logger.exception('Orders inbox DATA_ERROR id=%s stage=%s', incident, stage)
        tokens = sorted(
            token for token in g.kairos_state['wave_pivots']
            if g.kairos_state['tiers'].get('PUMPFUN' if token == 'PUMP' else token) != 'RETIRADO'
        )
        selected = requested_token if requested_token in tokens else 'BTC'
        leg = plan = None
        if selected:
            try:
                leg = _pwa_weekly_simulation(selected, None, None)
                plan = _pwa_fibonacci_plan(leg, selected, g.kairos_state)
            except Exception:
                app.logger.exception('Orders weekly reference unavailable id=%s', incident)
        return render_template('orders_web.html', master=APP_VERSION, tokens=tokens,
                               selected=selected, leg=leg, plan=plan, error_id=incident, read_only=read_only,
                               issue='No se pudo actualizar ' + stage + '.'), 503


@app.get('/pwa/historial', endpoint='pwa_order_history_page')
@app.get('/mode/historial')
def order_history_page():
    from order_history import (
        DEFAULT_HISTORY_PERIOD, HISTORY_PERIODS, LIMA, build_order_history, history_period_start, history_token,
    )
    from orders_workflow import registered_orders

    token = history_token(request.args.get('token', ''))
    period = request.args.get('period', DEFAULT_HISTORY_PERIOD)
    filters = {'token': token, 'period': period}
    tokens = {history_token(item) for item in g.kairos_state['tokens']}
    issue = None
    status = 200
    rows = []
    undated = 0
    if period not in HISTORY_PERIODS:
        issue, status = 'Selecciona un período de la lista.', 400
    else:
        end = datetime.now(LIMA)
        start = history_period_start(period, end)
        try:
            history = build_order_history(registered_orders(full_history=True))
            tokens.update(row['token'] for row in history if row['token'])
            if token and token not in tokens:
                issue, status = 'Selecciona un token de la lista.', 400
            else:
                for row in history:
                    if token and row['token'] != token:
                        continue
                    occurred = row['date']
                    if occurred is None:
                        undated += 1
                    elif start <= occurred <= end:
                        rows.append(row)
                rows.sort(key=lambda row: row['date'], reverse=True)
        except Exception:
            incident = uuid.uuid4().hex[:10]
            app.logger.exception('Order history read failed id=%s', incident)
            issue, status = f'No se pudo consultar el historial en Google Sheets. ID {incident}.', 503

    return render_template('order_history.html', master=APP_VERSION, qualified_history=bool(g.kairos_state.get('accounting_qualification')), tokens=sorted(tokens), filters=filters,
                           periods=HISTORY_PERIODS, default_period=DEFAULT_HISTORY_PERIOD,
                           rows=rows, issue=issue, undated=undated), status


@app.post('/api/orders/fibonacci-allocation')
def save_order_fibonacci_allocation():
    if not _same_origin() or not _admin_authorized() or not _csrf_ok():
        return jsonify({'reason': 'Activa la sesión administrativa para guardar en el Master.'}), 403
    if not os.getenv('KAIROS_GOOGLE_WRITER_JSON'):
        return jsonify({'reason': 'La identidad editora de Google Sheets no está configurada en Render.'}), 503
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({'reason': 'Reparto inválido.'}), 400
    data = {'section': 'orders_fibo', 'expected_snapshot_id': body.get('expected_snapshot_id'),
            'evidence': 'Reparto Fibonacci desde Órdenes Web',
            'entries': [{key: body.get(key) for key in ('token', 'side', 'percentages')}]}
    try:
        return jsonify(save_changes(data))
    except HomologationWorkflowError as exc:
        return jsonify({'reason': str(exc), 'write_may_have_committed': exc.write_may_have_committed}), 503
    except SettingsError as exc:
        return jsonify({'reason': str(exc)}), 409
    except Exception:
        app.logger.exception('Orders Fibonacci publication could not be verified')
        return jsonify({'reason': 'No se pudo verificar el guardado. Recarga Órdenes antes de volver a guardar.'}), 503


@app.route('/api/orders/extract-image', methods=['POST'])
def extract_order_image():
    """Admin-only image interpretation, never a trade or an automatic journal write."""
    if not _same_origin():return jsonify({'status':'FORBIDDEN_ORIGIN'}),403
    if not _admin_authorized() or not _csrf_ok():return jsonify({'status':'ADMIN_AUTH_REQUIRED'}),403
    return jsonify({'status':'DISABLED','reason':'Las capturas se procesan únicamente desde KairosGPT.'}),410
    from order_image_extract import extract_image, ImageExtractError
    try:
        uploaded=request.files.get('image')
        if uploaded is None:return jsonify({'status':'INVALID','reason':'Falta captura'}),400
        raw=uploaded.stream.read(5*1024*1024+1)
        result=extract_image(raw,uploaded.mimetype)
        return jsonify({'status':'OK',**result})
    except ImageExtractError as exc:
        return jsonify({'status':'EXTRACTION_UNAVAILABLE','reason':str(exc)}),422
    except Exception:
        incident=uuid.uuid4().hex[:10]
        app.logger.exception('Orders extraction failed incident=%s',incident)
        return jsonify({'status':'DATA_ERROR','reason':'No se pudo extraer la captura; utiliza ingreso manual.','error_id':incident}),503

@app.route('/api/orders/manage',methods=['POST'])
def manage_order_lifecycle():
    """Administrative workflow recording ONLY; never sends trades or credits balances."""
    if not _same_origin():return jsonify({'status':'FORBIDDEN_ORIGIN'}),403
    if not _admin_authorized() or not _csrf_ok():
        return jsonify({'status':'ADMIN_AUTH_REQUIRED','reason':'Se requiere contraseña administrativa para confirmar o registrar ejecuciones.'}),403
    if not os.getenv('KAIROS_GOOGLE_WRITER_JSON'):
        return jsonify({'status':'WRITE_DISABLED','reason':'Falta KAIROS_GOOGLE_WRITER_JSON.'}),503
    body=request.get_json(silent=True)
    if not isinstance(body,dict):return jsonify({'status':'INVALID'}),400
    if not _cycle_order_allowed(body.get('lado') or body.get('side'),body.get('tramo') or body.get('stage')):
        return jsonify({'status':'INVALID','error_code':'OUT_OF_SCOPE',
                        'reason':'Órdenes solo admite BUY O2/O4 y SELL O3/O5.'}),400
    if body.get('action') not in ('PROPUESTA','EJECUTADA'):
        return jsonify({'status':'INVALID','reason':'Estado no permitido.'}),409
    for key in ('prompt_override','prompt_instruction','image_verified','channel','_web_confirmed_only'):
        body.pop(key,None)
    body['_web_transition'] = True
    from orders_workflow import write_event,WorkflowError
    try:
        saved=write_event(body,expected_snapshot_id=body.get('expected_snapshot_id'))
        return jsonify(saved)
    except WorkflowError as exc:
        return jsonify({'status':'INVALID','error_code':exc.code,'reason':str(exc)}),409
    except Exception as exc:
        incident=uuid.uuid4().hex[:10]
        app.logger.error('Orders management write unknown outcome id=%s class=%s',incident,type(exc).__name__)
        return jsonify({'status':'DATA_ERROR','error_id':incident,'reason':'No se pudo certificar la escritura. Consulta el historial antes de volver a intentar: la operación podría haberse registrado.'}),503


@app.get('/pwa/forecast')
def pwa_forecast_redirect():
    return redirect(url_for('pwa_home'))


@app.get('/pwa/balancer')
def pwa_balancer():
    return mode_page('balancer')

@app.route('/mode/<slug>')
def mode_page(slug):
    if slug == 'resumen':
        return redirect('/')
    mode = MODES_BY_SLUG.get(slug)
    if not mode or slug not in ENABLED_MODE_SLUGS:
        abort(404)
    try:
        observed, dashboard = load_live_dashboard()
    except Exception as exc:
        diag = diagnostic_error(exc, f'mode:{slug}:market')
        return render_template('mode.html', mode=mode, payload=None, error=diag['message'], diagnostic=diag, master=APP_VERSION), 503
    try:
        payload = build_mode_payload(slug, dashboard, observed)
        if slug == 'balancer':
            template = 'pwa/balancer.html' if request.path.startswith('/pwa/') else 'balancer.html'
            return render_template(template, master=APP_VERSION, payload=payload)
        active_tokens = {row['token'] for row in _active_rows(dashboard['rows'])}
        payload['wave_pivots'] = {token: record for token, record in g.kairos_state['wave_pivots'].items()
                                  if token in active_tokens}
        from wave_macro_context import published_wave_levels
        payload['wave_levels']=published_wave_levels(payload['wave_pivots'])
        payload['confirmed_pivot_count']=sum(1 for rec in payload['wave_pivots'].values()
               for wave in rec['waves'].values() if wave['status']=='CONFIRMADO')
        template = 'forecast.html' if slug == 'forecast' else 'mode.html'
        return render_template(template, mode=mode, payload=payload, error=None, diagnostic=None, master=APP_VERSION)
    except HTTPException:
        raise
    except Exception as exc:
        error_id = uuid.uuid4().hex[:10]
        app.logger.exception('Kairos MODE_RENDER slug=%s ID=%s',slug,error_id)
        diag = {'code':'MODE_RENDER','error_id':error_id, 'message':'Error interno al generar el reporte del modo (no es un error MCP).'}
        return render_template('mode.html', mode=mode, payload=None, error=diag['message'], diagnostic=diag, master=APP_VERSION), 500


# Unified bell inbox sourced exclusively from KairosGPT Google Sheets 1H/4H/1D ledger.
# Read receipts are stored separately in 17_ALERTAS_LECTURAS; no SQLite/local fallback.
@app.route('/api/alerts/unread')
def alerts_unread():
    try:
        return jsonify(unread_alerts(timeframe=request.args.get('timeframe')))
    except SettingsError as exc:
        return jsonify({'status':'INVALID','reason':str(exc)}),400
    except Exception as exc:
        app.logger.error('Alertas error id=%s class=%s',uuid.uuid4().hex[:10],type(exc).__name__)
        return jsonify({'status':'DATA_ERROR','origin':'GOOGLE_SHEETS_ALERTAS',
                        'message':'No se pudo leer el histórico de Alertas 1H/4H/1D. No se muestran notificaciones de otra fuente.'}),503


def _same_origin(*, csrf_protected_login=False):
    # Reject explicit foreign origins.  Browser Fetch Metadata provides a safe
    # fallback when Render/proxy/referrer policy hides Referer/Origin; only a
    # CSRF-protected login form can fall back when metadata is completely absent.
    return same_origin_allowed(
        request_host=request.host,
        origin=request.headers.get('Origin', ''),
        referer=request.headers.get('Referer', ''),
        fetch_site=request.headers.get('Sec-Fetch-Site', ''),
        render_host=os.getenv('RENDER_EXTERNAL_HOSTNAME', ''),
        public_origin=os.getenv('KAIROS_PUBLIC_ORIGIN', ''),
        csrf_protected_login=csrf_protected_login,
    )


@app.route('/api/alerts/read-all', methods=['POST'])
def alerts_mark_all_read():
    if not _same_origin():return jsonify({'status':'FORBIDDEN_ORIGIN'}),403
    body=request.get_json(silent=True) or {}
    try:return jsonify(mark_all_alerts_read(timeframe=body.get('timeframe')))
    except SettingsError as exc:return jsonify({'status':'INVALID','reason':str(exc)}),400
    except Exception as exc:
        app.logger.error('Mark all alerts read class=%s',type(exc).__name__)
        return jsonify({'status':'DATA_ERROR','message':'No se pudieron guardar los acuses en Google Sheets.'}),503


@app.route('/api/alerts/read',methods=['POST'])
def alerts_mark_read():
    if not _same_origin():return jsonify({'status':'FORBIDDEN_ORIGIN'}),403
    body=request.get_json(silent=True) or {}
    try:
        result=mark_alert_read(body.get('id'))
        return jsonify(result)
    except SettingsError as exc:
        return jsonify({'status':'INVALID','reason':str(exc)}),409
    except Exception as exc:
        app.logger.error('Mark alert read class=%s',type(exc).__name__)
        return jsonify({'status':'DATA_ERROR','message':'No se pudo persistir la lectura en Google Sheets.'}),503


_SETTINGS_TABS = frozenset(('portfolio_goals','units', 'targets', 'tier_custody', 'liquidity', 'capital_targets',
                           'pivots', 'parameters', 'mcp'))


def _settings_destination(tab):
    # Preserve only one recognized Configuration tab; no arbitrary redirect URL.
    return url_for('settings_page', **({'tab': tab} if tab in _SETTINGS_TABS else {}))


@app.route('/settings')
def settings_page():
    # One administrator login gates the entire Configuration module (all tabs).
    if not _admin_authorized():
        tab = request.args.get('tab', '')
        return redirect(url_for('admin_login', **({'tab': tab} if tab in _SETTINGS_TABS else {})))
    return render_template('settings.html',master=APP_VERSION)



@app.route('/api/settings/data')
def get_settings_data():
    if not _admin_authorized():
        return jsonify({'status':'ADMIN_AUTH_REQUIRED',
                        'reason':'Accede a Configuración con la sesión administrativa.'}),403
    try:
        data=settings_data()
        data['is_admin']=_admin_authorized()
        data['csrf_token']=session.get('csrf_token') if _admin_authorized() else None
        return jsonify(data)
    except Exception as exc:
        app.logger.error('Settings data class=%s',type(exc).__name__)
        return jsonify({'status':'DATA_ERROR','message':'No se pudo cargar Configuración desde Google Sheets.'}),503


def _admin_authorized():
    # Independent administrative elevation: 30 minutes absolute, NOT extended
    # by the 30-day remembered portfolio cookie or ordinary browsing.
    if not (_portfolio_authorized() and app.secret_key and
            os.getenv('KAIROS_SETTINGS_ADMIN_KEY') and session.get('kairos_admin')):
        return False
    if (not _session_time_valid(session.get('admin_login_at'), time.time(), ADMIN_ELEVATION_SECONDS)
            or not hmac.compare_digest(str(session.get('admin_credential_tag', '')),
                                       _credential_tag('admin'))):
        session.pop('kairos_admin', None)
        session.pop('admin_login_at', None)
        session.pop('admin_credential_tag', None)
        return False
    return True


def _csrf_ok():
    saved=session.get('csrf_token')
    given=request.headers.get('X-Kairos-Csrf','')
    return bool(saved and given and secrets.compare_digest(saved,given))


@app.route('/admin/login', methods=['GET','POST'])
def admin_login():
    # Keep the selected Configuration section across the one-time login.
    selected_tab = request.args.get('tab', '')
    if selected_tab not in _SETTINGS_TABS:
        selected_tab = ''
    orders_token = request.args.get('orders_token', '').upper()
    orders_token = orders_token if orders_token.isascii() and orders_token.isalnum() and len(orders_token) <= 12 else ''
    orders_endpoint = 'pwa_orders_page' if request.args.get('orders_pwa') == '1' else 'orders_inbox_page'
    destination = (url_for(orders_endpoint, token=orders_token) if orders_token
                   else _settings_destination(selected_tab))
    if request.method == 'GET' and _admin_authorized():
        return redirect(destination)
    if not app.secret_key or not os.getenv('KAIROS_SETTINGS_ADMIN_KEY'):
        return render_template('admin_login.html',not_configured=True,error='Falta KAIROS_SESSION_SECRET o KAIROS_SETTINGS_ADMIN_KEY en Render.'),503
    if request.method == 'POST':
        supplied_token=request.form.get('login_csrf','')
        saved_token=session.get('login_csrf','')
        token_ok=bool(saved_token and supplied_token and
                      secrets.compare_digest(saved_token,supplied_token))
        # Rejected submissions must never grant an administrative session.
        if not token_ok:
            return render_template('admin_login.html',error='Sesión de acceso caducada o no disponible. Recarga esta página e inténtalo nuevamente.',
                                   not_configured=False,login_csrf=session.get('login_csrf', ''),settings_tab=selected_tab, orders_token=orders_token),403
        if not _same_origin(csrf_protected_login=True):
            app.logger.warning('Admin login rejected: untrusted origin metadata (no URLs/credentials logged)')
            return render_template('admin_login.html',error='Origen no autorizado. Abre el acceso desde la misma web.',
                                   not_configured=False,login_csrf=session.get('login_csrf',''),settings_tab=selected_tab, orders_token=orders_token),403
        # One-use login CSRF: rotate even after a wrong password.
        session.pop('login_csrf',None)
        supplied=request.form.get('admin_key','')
        expected=os.getenv('KAIROS_SETTINGS_ADMIN_KEY','')
        if supplied and secrets.compare_digest(supplied,expected):
            # Do not turn a session-only portfolio login into a remembered one.
            session['kairos_admin']=True
            session['admin_credential_tag']=_credential_tag('admin')
            session['admin_login_at']=time.time()
            session['csrf_token']=secrets.token_urlsafe(32)
            return redirect(destination)
        new_csrf=secrets.token_urlsafe(32)
        session['login_csrf']=new_csrf
        return render_template('admin_login.html',error='Clave administrativa incorrecta.',
                               not_configured=False,login_csrf=new_csrf,settings_tab=selected_tab, orders_token=orders_token),403
    login_csrf=secrets.token_urlsafe(32)
    session['login_csrf']=login_csrf
    return render_template('admin_login.html',error=None,not_configured=False,login_csrf=login_csrf,settings_tab=selected_tab, orders_token=orders_token)


@app.route('/admin/logout',methods=['POST'])
def admin_logout():
    if not _same_origin() or not _csrf_ok():return jsonify({'status':'FORBIDDEN'}),403
    session.pop('kairos_admin', None);session.pop('admin_login_at', None);session.pop('admin_credential_tag', None);session['csrf_token']=secrets.token_urlsafe(32);return jsonify({'status':'OK'})


@app.route('/api/settings/save',methods=['POST'])
def settings_save():
    if not _same_origin():return jsonify({'status':'FORBIDDEN_ORIGIN'}),403
    if not _admin_authorized() or not _csrf_ok():return jsonify({'status':'ADMIN_AUTH_REQUIRED','reason':'Inicia sesión administrativa para guardar cambios.'}),403
    if not os.getenv('KAIROS_GOOGLE_WRITER_JSON'):return jsonify({'status':'WRITE_DISABLED','reason':'Sin identidad Google editora en Render.'}),503
    body=request.get_json(silent=True) or {}
    if body.get('section')=='portfolio_goals':
        return jsonify({'status':'PREVIEW_REQUIRED','reason':'Objetivos de gestión: primero Validar, luego PUBLICAR en una segunda confirmación.'}),409
    # A manual CONFIRMADO pivot must be previewed and explicitly published.
    # Legacy direct-save remains available only for candidates and other settings.
    if body.get('section')=='pivots' and any(
        entry.get(w+'_status') in ('VALIDADO','VALIDADO_TECNICAMENTE','CONFIRMADO')
        for entry in (body.get('entries') if isinstance(body.get('entries'),list) else [])
        if isinstance(entry,dict) for w in ('o1','o2','o3','o4','o5','cl')):
        return jsonify({'status':'PREVIEW_REQUIRED','reason':'Usa Validar y Publicar para confirmar pivotes por onda.'}),409
    try:
        # Shared transaction includes complete validation, audit log, new revision and fresh read.
        return jsonify(save_changes(body))
    except HomologationWorkflowError as exc:
        return jsonify({'status':'DATA_ERROR','error_code':exc.code,'phase':exc.phase,'reason':str(exc),
                        'write_may_have_committed':exc.write_may_have_committed}),503
    except SettingsError as exc:return jsonify({'status':'INVALID','reason':str(exc)}),409
    except Exception as exc:
        app.logger.error('Settings save error id=%s type=%s',uuid.uuid4().hex[:10],type(exc).__name__)
        return jsonify({'status':'DATA_ERROR','reason':'No se pudo verificar la publicación; revisar Google Sheets antes de reintentar.'}),503


def _preview_signature(body, issued_at):
    canonical={k:body.get(k) for k in ('expected_snapshot_id','section','entries','evidence','as_of_date')}
    payload=f'{issued_at}:'.encode('utf-8')+json.dumps(canonical,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode('utf-8')
    return hmac.new(os.getenv('KAIROS_SETTINGS_ADMIN_KEY','').encode('utf-8'),payload,hashlib.sha256).hexdigest()


def _verify_preview_token(body):
    token=body.get('preview_token','')
    if not isinstance(token,str) or len(token)>130 or '.' not in token:return False
    epoch,digest=token.split('.',1)
    if not epoch.isdigit() or len(digest)!=64:return False
    now=int(time.time());at=int(epoch)
    return 0<=now-at<=900 and secrets.compare_digest(digest,_preview_signature(body,at))


@app.route('/api/settings/preview',methods=['POST'])
def settings_preview():
    if not _same_origin():return jsonify({'status':'FORBIDDEN_ORIGIN'}),403
    if not _admin_authorized() or not _csrf_ok():return jsonify({'status':'ADMIN_AUTH_REQUIRED'}),403
    body=request.get_json(silent=True) or {}
    try:
        raw=_unused_remote_marker()
        current=get_state(force=True)
        if current['control']['snapshot_id']!=body.get('expected_snapshot_id'):
            raise SettingsError('CONFLICTO: actualiza página y recarga snapshot')
        patches,validated=prepare_changes(raw,body.get('section'),body.get('entries'),
             evidence=body.get('evidence'),as_of_date=body.get('as_of_date'))
        issued=int(time.time())
        return jsonify({'status':'VALIDATED_DRAFT','preview_token':f'{issued}.{_preview_signature(body,issued)}','expected_snapshot_id':current['control']['snapshot_id'],
                        'changed_fields':len(patches),'section':body.get('section'),
                        'warning':'Todavía NO se ha modificado Google Sheets. Publicar es una acción distinta.'})
    except SettingsError as exc:return jsonify({'status':'INVALID','reason':str(exc)}),400
    except Exception as exc:
        app.logger.error('Settings preview error class=%s',type(exc).__name__)
        return jsonify({'status':'DATA_ERROR','reason':'Error de validación Google Sheets'}),503


@app.route('/api/settings/publish',methods=['POST'])
def settings_publish():
    if not _same_origin():return jsonify({'status':'FORBIDDEN_ORIGIN'}),403
    if not _admin_authorized() or not _csrf_ok():return jsonify({'status':'ADMIN_AUTH_REQUIRED'}),403
    body=request.get_json(silent=True) or {}
    if body.get('confirm')!='PUBLICAR':return jsonify({'status':'CONFIRMATION_REQUIRED'}),400
    if not _verify_preview_token(body):return jsonify({'status':'PREVIEW_REQUIRED','reason':'Validación previa ausente, caducada o distinta del contenido a publicar'}),409
    try:return jsonify(save_changes(body))
    except HomologationWorkflowError as exc:
        return jsonify({'status':'DATA_ERROR','error_code':exc.code,'phase':exc.phase,'reason':str(exc),
                        'write_may_have_committed':exc.write_may_have_committed}),503
    except SettingsError as exc:return jsonify({'status':'INVALID','reason':str(exc)}),409
    except Exception as exc:
        app.logger.error('Settings publish error id=%s class=%s',uuid.uuid4().hex[:10],type(exc).__name__)
        return jsonify({'status':'DATA_ERROR','reason':'No se pudo publicar nueva versión del Master.'}),503


@app.route('/api/settings/homologation-status',methods=['GET'])
def settings_homologation_status():
    if not _admin_authorized():return jsonify({'status':'ADMIN_AUTH_REQUIRED'}),403
    try:return jsonify(homologation_readiness())
    except HomologationWorkflowError as exc:
        return jsonify({'status':'DATA_ERROR','error_code':exc.code,'phase':exc.phase,'reason':str(exc)}),503
    except Exception as exc:
        incident=uuid.uuid4().hex[:10]
        app.logger.error('Homologation readiness id=%s class=%s',incident,type(exc).__name__)
        return jsonify({'status':'DATA_ERROR','error_code':'HOM_UNKNOWN_READ_FAILURE',
                        'phase':'READ','error_id':incident,'reason':'No fue posible consultar el estado de la homologación.'}),503


@app.route('/api/settings/homologate',methods=['POST'])
def settings_homologate():
    """Explicit administrator action to reconcile the current publication; no balance writes."""
    if not _same_origin():return jsonify({'status':'FORBIDDEN_ORIGIN'}),403
    if not _admin_authorized() or not _csrf_ok():return jsonify({'status':'ADMIN_AUTH_REQUIRED'}),403
    if not os.getenv('KAIROS_GOOGLE_WRITER_JSON'):
        return jsonify({'status':'WRITE_DISABLED','error_code':'HOM_WRITER_MISSING',
                        'phase':'PREFLIGHT','reason':'Falta KAIROS_GOOGLE_WRITER_JSON en Render.'}),503
    body=request.get_json(silent=True) or {}
    if body.get('confirm')!='HOMOLOGAR':return jsonify({'status':'CONFIRMATION_REQUIRED'}),400
    try:return jsonify(homologate_current_snapshot(body.get('expected_snapshot_id')))
    except HomologationWorkflowError as exc:
        return jsonify({'status':'DATA_ERROR','error_code':exc.code,'phase':exc.phase,
                        'reason':str(exc),'write_may_have_committed':exc.write_may_have_committed}),503
    except SettingsError as exc:return jsonify({'status':'INVALID','error_code':'HOM_INVALID_INPUT',
                                                'phase':'VALIDATION','reason':str(exc)}),409
    except Exception as exc:
        incident=uuid.uuid4().hex[:10]
        app.logger.error('Master homologation id=%s class=%s',incident,type(exc).__name__)
        return jsonify({'status':'DATA_ERROR','error_code':'HOM_UNEXPECTED_ERROR',
                        'phase':'UNKNOWN','reason':'Homologación no verificada. Revisar logs privados y MASTER antes de reintentar.',
                        'error_id':incident}),503


@app.route('/api/settings/pivots/cl-review')
def cl_technical_review_endpoint():
    """Independent evidence gate: 1W 5L/5R + BOS; NEVER confirms a CL.

    Issued proof authorizes just a short-lived technical-status update via
    Settings preview/publish. Only the user can later publish CONFIRMADO.
    """
    if not _admin_authorized():return jsonify({'status':'ADMIN_AUTH_REQUIRED'}),403
    from pivot_preload import TOKENS
    from wave_structure import full_utc_weeks
    from cl_validation import review_cl, sign_review
    from wave_pivots import date_iso
    token=request.args.get('token','').upper().strip()
    if token not in TOKENS:return jsonify({'status':'INVALID_TOKEN'}),400
    try:
        low=float(request.args.get('cl_price',''))
        when=date_iso(request.args.get('cl_date'))
        if not when or not math.isfinite(low) or low<=0:return jsonify({'status':'INVALID_ANCHOR'}),400
    except (ValueError,TypeError):return jsonify({'status':'INVALID_ANCHOR'}),400
    try:
        if token=='HYPE':
            market=call_mcp_resilient('HYPERLIQUID_MCP_URL','get_hype_spot_ohlcv',
                                      {'interval':'1d','start_date':'2024-11-29','limit':750})
            if market.get('pair')!='HYPE/USDC':raise RuntimeError('HYPE macro pair mismatch')
        else:
            name='PUMP' if token=='PUMPFUN' else token
            from cl_review_history import fetch_closed_binance_history
            market=fetch_closed_binance_history(call_mcp_resilient,name,when)
            if market.get('symbol')!=name+'USDT':raise RuntimeError('Binance symbol mismatch')
        if market.get('status')!='OK' or not market.get('closed_only') or not market.get('records'):
            raise RuntimeError('Closed daily MCP history unavailable')
        weeks=full_utc_weeks(market['records'])
        result=review_cl(weeks,low,when,left=int(approved_numeric('WEEKLY_PIVOT_LEFT')),
                         right=int(approved_numeric('WEEKLY_PIVOT_RIGHT')))
        snapshot=g.kairos_state['control']['snapshot_id']
        result.update(token=token,cl_price=low,cl_date=when,source='HYPERLIQUID_SPOT_HYPE_USDC' if token=='HYPE' else 'BINANCE_SPOT_USDT',
                      closed_weeks=len(weeks),scope='TECHNICAL_REVIEW_ONLY',certified=False,
                      snapshot_id=snapshot)
        if result['validated']:
            result['review_proof']=sign_review(token,low,when,snapshot)
        return jsonify(result)
    except Exception as exc:
        app.logger.warning('CL technical review failed token=%s class=%s',token,type(exc).__name__)
        return jsonify({'status':'DATA_ERROR','token':token,'reason':'No fue posible validar 1W 5L/5R+BOS con MCP cerrado; CL sigue candidato.'}),503


@app.route('/api/settings/pivots/technical-review')
def pivot_technical_review_endpoint():
    """MCP 1W evidence for ONE proposed/validated extreme; never publishes."""
    if not _admin_authorized():return jsonify({'status':'ADMIN_AUTH_REQUIRED'}),403
    from pivot_preload import TOKENS
    from wave_pivots import date_iso
    from wave_structure import full_utc_weeks
    from cl_validation import review_cl, review_wave, review_followup, sign_review
    token=request.args.get('token','').strip().upper()
    wave=request.args.get('wave','').lower().strip()
    if token not in TOKENS or wave not in ('cl','o1','o2','o3','o4','o5'):
        return jsonify({'status':'INVALID_PIVOT'}),400
    try:
        price=float(request.args.get('price',''));when=date_iso(request.args.get('date'))
        if not when or not math.isfinite(price) or price<=0:return jsonify({'status':'INVALID_ANCHOR'}),400
    except (ValueError,TypeError):return jsonify({'status':'INVALID_ANCHOR'}),400
    try:
        if token=='HYPE':
            market=call_mcp_resilient('HYPERLIQUID_MCP_URL','get_hype_spot_ohlcv',
                                     {'interval':'1d','start_date':'2024-11-29','limit':750})
            if market.get('pair')!='HYPE/USDC':raise ValueError('Wrong HYPE macro market')
        else:
            from cl_review_history import fetch_closed_binance_history
            name='PUMP' if token=='PUMPFUN' else token
            market=fetch_closed_binance_history(call_mcp_resilient,name,when)
            if market.get('symbol')!=name+'USDT':raise ValueError('Wrong Binance market')
        if market.get('status')!='OK' or market.get('closed_only') is not True or not market.get('records'):
            raise ValueError('Closed MCP candles unavailable')
        weeks=full_utc_weeks(market['records'])
        opts={'left':int(approved_numeric('WEEKLY_PIVOT_LEFT')),'right':int(approved_numeric('WEEKLY_PIVOT_RIGHT'))}
        result=(review_cl(weeks,price,when,**opts) if wave=='cl' else review_wave(weeks,price,when,wave,**opts))
        if result.get('validated'):
            result['status']='VALIDADO'
            result['review_proof']=sign_review(token if wave=='cl' else token+'|'+wave,price,when,g.kairos_state['control']['snapshot_id'])
        published=g.kairos_state['wave_pivots'].get('PUMP' if token=='PUMPFUN' else token,{})
        order=('cl','o1','o2','o3','o4','o5');index=order.index(wave)
        previous=order[index-1] if index else 'o1'
        reference=published.get('cycle_low') if previous=='cl' else (published.get('waves',{}).get(previous) or {}).get('price')
        current_status=published.get('cl_status') if wave=='cl' else (published.get('waves',{}).get(wave) or {}).get('status')
        current_price=published.get('cycle_low') if wave=='cl' else (published.get('waves',{}).get(wave) or {}).get('price')
        current_date=published.get('cl_date') if wave=='cl' else (published.get('waves',{}).get(wave) or {}).get('date')
        if current_status=='VALIDADO' and price==current_price and when==current_date and reference and published.get('timeline_valid',False):
            result['confirmation_review']=review_followup(weeks,price,when,wave,reference,**opts)
            if result['confirmation_review']['confirmed']:
                result['confirmation_proof']=sign_review('CONFIRM|'+token+'|'+wave,price,when,g.kairos_state['control']['snapshot_id'])
        return jsonify({**result,'token':token,'wave':wave,'source':'HYPERLIQUID_SPOT_USDC' if token=='HYPE' else 'BINANCE_SPOT_USDT',
                       'scope':'TECHNICAL_REVIEW_ONLY','certified':False,'closed_weeks':len(weeks)})
    except Exception as exc:
        app.logger.warning('Pivot technical review failed token=%s wave=%s type=%s',token,wave,type(exc).__name__)
        return jsonify({'status':'DATA_ERROR','reason':'Revisión 1W no disponible; no actualizar este pivote',
                        'token':token,'wave':wave}),503


@app.route('/api/settings/pivots/preliminary')
def pivot_preliminary_endpoint():
    """Review-only preliminary data. Default is archived MCP; refresh one token live.

    Never issue a 12-token synchronous fan-out: transient Render/MCP delays
    would make the entire UI hang. One-token refreshes can fail independently.
    """
    from pivot_preload import TOKENS, ARCHIVE_A1, archive_candidates, review_result
    token = request.args.get('token', '').strip().upper()
    if not token:
        try:
            from kairos_sheets_features import read_ranges
            rows = read_ranges({'archive':ARCHIVE_A1})['archive']
            records=archive_candidates(rows,g.kairos_state['parameters'])
            return jsonify({'status':'OK','scope':'EXPLORATORY_ONLY','certified':False,
                            'source':'GOOGLE_SHEETS_ARCHIVED_MCP_NOT_LIVE',
                            'observed_utc':None, 'records':records})
        except Exception as exc:
            app.logger.error('Pivot archive error category=%s',type(exc).__name__)
            return jsonify({'status':'DATA_ERROR','reason':'No se pudieron recuperar los pivotes históricos archivados; revisa conexión Google Sheets.'}),503

    if token not in TOKENS:
        return jsonify({'status':'INVALID_TOKEN'}),400
    try:
        from pivot_candidates import candidates_binance, candidates_hype, add_uncertified_daily_extrema
        # Lightweight O1-only route avoids the slower H4 5L/5R cycle scanner.
        # It reads the provisional archived CL date and uses fully closed 1D
        # Spot candles; it does not alter official pivots or certify Elliott.
        if request.args.get('o1_only') == '1':
            from kairos_sheets_features import read_ranges
            archive=archive_candidates(read_ranges({'archive':ARCHIVE_A1})['archive'],g.kairos_state['parameters'])
            record=next(x for x in archive if x['token']==token)
            if record.get('o1') is None and record.get('cl_date') and token!='HYPE':
                from datetime import date
                delta=(datetime.now(timezone.utc).date()-date.fromisoformat(str(record['cl_date'])[:10])).days
                count=min(999,max(35,delta+18))
                symbol='PUMP' if token=='PUMPFUN' else token
                daily=call_mcp_resilient('BINANCE_MCP_URL','get_kairos_ohlcv',
                                         {'symbol':symbol+'USDT','interval':'1d','limit':count})
                record=add_uncertified_daily_extrema(record,daily)
            return jsonify({'status':'OK','scope':'EXPLORATORY_ONLY','certified':False,
                           'source':_read_binance_snapshot().get('history_source','Binance Spot') if token!='HYPE' else 'HYPERLIQUID_ARCHIVED',
                           'observed_utc':datetime.now(timezone.utc).isoformat(),
                           'records':[review_result(record)]})
        if token=='HYPE':
            data=call_mcp_resilient('HYPERLIQUID_MCP_URL','get_hype_spot_ohlcv',
                      {'interval':'1d','start_date':'2024-11-29','limit':750})
            record=candidates_hype(data,left=int(approved_numeric('WEEKLY_PIVOT_LEFT')),
                                        right=int(approved_numeric('WEEKLY_PIVOT_RIGHT')))
            if record.get('o3') is None and record.get('o3_unconfirmed_high') is not None:
                record['o3']=record['o3_unconfirmed_high']
                record['o3_date']=record.get('o3_unconfirmed_date')
                record['warning']+='; O3 máximo OBSERVADO sin 5R, NO certificado'
        else:
            symbol='PUMP' if token=='PUMPFUN' else token
            from pivot_candidates import candidates_daily
            from kairos_sheets_features import read_ranges
            archived=archive_candidates(read_ranges({'archive':ARCHIVE_A1})['archive'],g.kairos_state['parameters'])
            anchor=next((r for r in archived if r['token']==token),{})
            snap=_read_binance_snapshot();bars=(snap.get('histories',{}).get(symbol+'USDT:1d') or {}).get('records',[])
            daily=call_mcp_resilient('BINANCE_MCP_URL','get_kairos_ohlcv',
                                    {'symbol':symbol+'USDT','interval':'1d','limit':min(999,len(bars))})
            record=candidates_daily(token,daily,g.kairos_state['wave_pivots'].get(symbol,{}),anchor)
        record=review_result(record)
        return jsonify({'status':'OK','scope':'EXPLORATORY_ONLY','certified':False,
                        'observed_utc':datetime.now(timezone.utc).isoformat(),
                        'records':[record]})
    except Exception as exc:
        app.logger.warning('Pivot MCP unavailable token=%s class=%s',token,type(exc).__name__)
        return jsonify({'status':'PARTIAL','scope':'EXPLORATORY_ONLY','certified':False,
                        'records':[{'token':token,'status':'DATA_ERROR','certified':False,
                                    'warning':'MCP no disponible para este activo; conserva candidato archivado y revisa el diagnóstico.'}]}),200


# Technical candidates based only on fully closed Binance Spot 4H candles.
# Heuristic screening, never claim certified Kairos TradingBot signals.
def tradingbot_universe():
    record=PARAMETERS.get('UNIVERSE')
    if not record or record.get('module')!='TRADINGBOT' or record.get('status')!='APROBADO':
        raise SheetDataError('12_PARAMETROS_KAIROS: TradingBot UNIVERSE no aprobado')
    try:
        return tradingbot_tokens(record.get('value'),TIERS)
    except ValueError as exc:
        raise SheetDataError(str(exc)) from exc
@app.route('/api/tradingbot/candidates')
def tradingbot_candidates():
    return jsonify({'status':'DISABLED','detail':'TradingBot disponible únicamente en KairosGPT'}),404
    symbol=request.args.get('token','ETH').upper()
    try:
        if symbol not in tradingbot_universe():return jsonify({'status':'INVALID_TOKEN'}),400
        # Both timeframes consist of confirmed, closed candles only. No actionable
        # recommendation without a separately reconciled QF account/instrument.
        four=call_mcp_resilient('BINANCE_MCP_URL','get_kairos_ohlcv',{'symbol':symbol+'USDT','interval':'4h','limit':180})
        one=call_mcp_resilient('BINANCE_MCP_URL','get_kairos_ohlcv',{'symbol':symbol+'USDT','interval':'1h','limit':250})
        indicators=call_mcp_resilient('BINANCE_MCP_URL','get_kairos_indicators',{'symbol':symbol+'USDT','interval':'1h','history':300})
        if any(r.get('status')!='OK' for r in (four,one,indicators)):
            return jsonify({'status':'DATA_ERROR','reason':'Datos 4H/1H no disponibles'}),503
        return jsonify({'status':'OK','source':'Binance MCP','classification':'STRUCTURAL_SCREEN_NOT_QF_CERTIFIED',
                        'four_h':four,'one_h':one,'indicators_1h':indicators,
                        'risk_policy':{'reserve_usdt':float(SNAPSHOT['trading_real_fixed_USDT']),
                            'max_margin_fraction':approved_numeric('QF_MARGIN_CAP_PER_POSITION'),
                            'max_loss_fraction':approved_numeric('QF_ACCOUNT_RISK_PER_TRADE'),
                            'aggregate_loss_fraction':approved_numeric('QF_ACCOUNT_RISK_TOTAL'),
                            'max_leverage':approved_numeric('MAX_LEVERAGE'),
                            'min_rr':approved_numeric('RISK_REWARD_MIN'),
                            'max_positions':int(approved_numeric('MAX_OPEN_POSITIONS')),
                            'power_buying_reference':policy_numeric('QF_POWER_BUYING_REFERENCE',{'REFERENCIA_USUARIO_NO_BALANCE'})},
                        'qf_instrument_verified':False,'qf_open_positions_verified':False,'tradingbot_state':'WATCH'})
    except Exception as exc:
        diag=diagnostic_error(exc,'tradingbot:ohlcv:'+symbol)
        return jsonify({'status':'DATA_ERROR','diagnostic':diag}),503

def _deployed_asset_status():
    """Report what is actually on disk, not merely the app.py version string.

    This catches partial GitHub/Render deployments where app.py is new but the
    templates or static files are from an older release. No secrets exposed.
    """
    critical = {
        'venue_allocation': ('venue_allocation.py', ('def proportional_by_venue(', 'def cash_from_snapshot(')),
        'venue_buy_ui': ('templates/trade_sim.html', ('venue-cash-summary','venueFreeUSDT:source.venue_free_usdt')),
        'venue_buy_js': ('static/o2_sequential.js', ('function proportionalByVenue(', 'venueCashRemaining')),
        'venue_buy_orders': ('orders_inbox.py', ('spends, venue_cash = proportional_by_venue(', 'venue_free_usdt')),
        'compras_template': ('templates/trade_sim.html', ('<th>% Peso</th>', 'renderO2Fibonacci', 'allocation-slider', 'data-o2-ui-version')),
        'o2_simulator': ('static/o2_sequential.js', ('classifyDrift', 'snapshots')),
        'report_notices': ('static/report_notices.js', ('data-report-notice', 'Cerrar aviso')),
        'integral_donut': ('templates/portfolio_integral.html', ('data-capital-chart="donut"', 'integral-donut-sector')),
        'guest_redaction_v2036': ('templates/guest_portfolio.html', ('SALDOS OCULTOS', 'Requiere acceso de usuario')),
        'user_login_v2036': ('templates/portfolio_login.html', ('name="username"', 'name="password"', 'login_csrf')),
        'persistent_login_v2038': ('app.py', ('PORTFOLIO_IDLE_SECONDS', 'ADMIN_ELEVATION_SECONDS', 'SESSION_REFRESH_EACH_REQUEST=True')),
        'remember_ui_v2038': ('templates/portfolio_login.html', ('name="remember_me"', 'Mantener sesión iniciada', '30 días')), 
        'auth_gate_v2036': ('app.py', ("@app.route('/login'", 'PORTFOLIO_AUTH_REQUIRED', "@app.route('/logout'")),
        'portfolio_layout_v2022': ('templates/portfolio_integral.html', ('data-layout-row="1"','data-layout-row="2"','data-layout-row="3"','data-layout-row="4"')),
        'allocation_legend_v2032': ('templates/portfolio_integral.html', ('data-token-columns=', 'data-allocation-cash="USDT"', 'data-allocation-column=', 'port-alloc-columns')),
        'health_three_tiers_v2030': ('app.py', ("@app.route('/api/health/diagnostics')", 'operational_providers', 'functional_modules')),
        'health_diagnostics_ui_v2030': ('templates/settings.html', ('id="health-deep-panel"', 'id="health-check-all"')),
        'health_diagnostics_js_v2030': ('static/mcp_settings.js', ('/api/health/diagnostics', 'health-check-output')),
        'portfolio_read_only': ('templates/portfolio_read_only.html', ('Portafolio · Solo lectura', 'unreconciled_fills', 'Pendiente de conciliación de caja')),
        'portfolio_error_contract_v2030': ('templates/portfolio_integral.html', ('id="portfolio-diagnostic"','portfolio_diagnostic')),
        'homologation_contract_v2030': ('google_sheets_master.py', ('HOMOLOGATION_RANGE', 'assess_homologation(', 'SNAPSHOT_REFERENCE_STALE')),
        'homologation_ledger_v2031': ('kairos_sheets_features.py', ('HOMOLOGATION_TAB', '_certificate_append(', 'homologate_current_snapshot(')),
        'homologation_diagnostics_v2033': ('app.py', ('/api/settings/homologation-status', 'HOM_WRITER_MISSING', 'write_may_have_committed')),
        'portfolio_goals_ui_v2039': ('templates/settings.html', ('data-tab="portfolio_goals"', 'Objetivos de gestión')),
        'portfolio_goals_js_v2039': ('static/settings_master.js', ('collectGoals', 'drawGoals', 'updateGoalTotals')),
        'portfolio_goals_engine_v2039': ('kairos_sheets_features.py', ("if category=='portfolio_goals'", 'portfolio_goals_data(', 'GOAL_LIQ_KEYS')),
        'liquidity_reserves_v2041': ('liquidity_reserves.py', ('calculate_budgets(', 'derive_balancer_allocation(', 'allocation_from_master(')),
        'current_capital_donut_v2035': ('templates/portfolio_integral.html', ('Distribución actual del capital', 'data-source="02_POSICIONES_03_LIQUIDEZ_BINANCE_SPOT"', "capital_distribution['items']", 'ReservaTrading QF')),
        'consolidated_dashboard_v2027': ('templates/portfolio_integral.html', ('id="btc-portfolio-total"', 'data-bsi-chart="archived"', 'data-portfolio-executive=', 'class="port-status', 'port-coin-logo')),
        'consolidated_navigation_v2025': ('templates/base.html', ('href="/mode/{{ mode.slug }}"', 'global-nav-link')),
        'portfolio_allocation_v2022': ('portfolio_unrealized.py', ('def portfolio_allocation(', 'def category_allocation(', 'def pri_valuation_history(')),
        'portfolio_unrealized_chart': ('templates/portfolio_integral.html', ('data-portfolio-chart="unrealized"', 'integral-pnl-bar gain', 'integral-pnl-bar loss')),
        'portfolio_unrealized_calc': ('portfolio_unrealized.py', ('def summarize_unrealized(', "'missing_tokens': missing")),
        'pivots_cl_editor': ('static/settings_master.js', ('reviewUnconfirmedToken', 'waveReviewProofs', 'cl_status')),
        'cl_review_gate': ('cl_validation.py', ('def review_cl(', 'BOS', 'sign_review')),
        'weekly_fibonacci': ('wave_structure.py', ('def full_utc_weeks(', 'def fib_grid(')),
        'buy_weekly_gate': ('buy_weekly_policy.py', ('def select_buy_impulse(', 'BOS_ALCISTA_SEMANAL_PENDIENTE')),
        'buy_weekly_ui': ('templates/trade_sim.html', ('buy_eligibility', 'requireEligibility')),
        'buy_p1p2_anchors': ('templates/trade_sim.html', ('Maestro de Precios - Retrocesos Fibo', '<th>P1</th><th>P2</th>', 'pivot-anchor-dot')),
        'buy_p1p2_policy': ('buy_weekly_policy.py', ('def select_p1_p2_buy_impulse(', 'P1_ADMITIDO_P2_MAXIMO_SEMANAL_POSTERIOR')),
        'orders_web': ('templates/orders_web.html', ('orders-pivot-cards', 'data-editor', 'data-total-value', 'onchange=')),
        'orders_web_style': ('static/orders_web.css', ('.orders-web', '.orders-fibo-grid')),
        'orders_partial_structural_fallback': ('app.py', ('def orders_inbox_page(', 'Estructura semanal MCP', 'build_order_inbox(d,buy,bal')),
        'orders_engine': ('orders_inbox.py', ('def build_order_inbox(', 'def structural_sell_candidates(', 'def portfolio_candidates(', "'buy_usdt':", "'sell_units':")),
        'orders_filters': ('static/orders_inbox.js', ('function visible(', 'orders-venue', 'orders-tier', 'orders-side', 'orders-token', 'orders-level')), 
        'pivot_timeline_contract': ('pivot_timeline.py', ('def timeline_issues(', 'def require_timeline(')),
        'forecast_cycle_engine': ('static/forecast_cycle.js', ('function simulateWave(input)', 'pools')),
        'pivot_mcp_status_protection': ('static/settings_master.js', ('function applyPivotCandidate(rec)', 'Candidate MCP data is informational only.', 'Never assign into the published', 'updatePivotTimeline();')) ,
        'virtual_flash_exclusion': ('structural_outliers.py', ('VIRTUAL_FLASH_WEEK_START', 'virtual_flash_cl')), 
        'config_admin_entry': ('app.py', ("@app.route('/settings')", "return redirect(url_for('admin_login'", "@app.route('/api/settings/data')")),
        'config_admin_login': ('templates/admin_login.html', ('login_csrf', 'settings_tab', 'Acceso administrativo')),
        'mobile_no_tooltips': ('static/tooltips.js', ("(hover: none) and (pointer: coarse)", "node.removeAttribute('title')", "node.setAttribute('title',previousTitles.get(node))")),
        'forecast_published_pivot_locks': ('static/forecast_fibo_plan.js', ("function wavePath(p,selectors)", "const approved=s=>s==='VALIDADO'||s==='CONFIRMADO'", 'fixed[wave]=price;locked.push(wave)')),
        'forecast_locked_chart': ('templates/forecast.html', ('Fibo.wavePath(p,{...selectors,o1:', "'data-wave-fixed':locked?'true':'false'", '🔒 ${r.statuses[key]}')),
        'forecast_spot_overlay_v2029': ('templates/forecast.html', ("class:'fc-spot-line'", "'data-spot-reference':spotSource", 'fc.generated_at', 'domain.push(spot)')),
        'buy_post_fibo_weights': ('static/o2_sequential.js', ('postWeights','postCrypto','stageBudgets','unallocated','policy.stageBudgets')),
        'buy_postweight_semaphore': ('static/o2_sequential.js', ('function postBuySemaphore(', "state:'green'", "state:'amber'", "state:'red'", "state:'none'")),
        'buy_postweight_color_ui': ('templates/trade_sim.html', ('buy-weight-green', 'buy-weight-amber', 'buy-weight-red', 'postBuySemaphore(amount,postWeight,t.target,source.drift_band_relative_pct)', 'USDT &gt; 0')),
        'buy_custom_fibo_weights': ('static/purchase_weights.js', ('function rebalance(', 'function normalize(', 'function asFractions(', 'function waterfall(', 'function validateDraft(')),
        'buy_slider_percent_available': ('templates/trade_sim.html', ('Capital para compras O2/O4 (% de USDT sin QF)', 'budgetFromAvailablePercent(target,maxBuyCash)', 'Llenado secuencial: primero C1, luego C2, C3 y C4')),
        'buy_waterfall_fixed_percentages': ('static/purchase_weights.js', ('function waterfall(budget,maximum,percentages)', 'function budgetFromAvailablePercent(percent,maximum)', 'function validateDraft(rawValues)')),
        'balancer_math_v2026': ('orders_inbox.py', ('def sell_capacity_usdt(', 'def overweight_sell_plan(', 'def allocate_infra_buys(', 'def tradingbot_tokens(')),
        'balancer_wiring_v2026': ('app.py', ('sale_preview=overweight_sell_plan(rows,band)', 'buy_preview=allocate_infra_buys(rows,current_cash_capacity,band)', 'return drift_tone(d,band*target if target is not None else band)', 'def tradingbot_universe():')),
        'sales_optimizer_engine': ('static/sales_optimizer.js', ('function calculate(items,physicalCash,targetPct,bandPp,qf=0,relativeBandPct=null)', 'const stage1=', 'const stage2Amount=', 'TARGET_REACHED', 'CAPACITY_LIMITED')),
        'sales_optimizer_ui': ('templates/trade_sim.html', ('KairosSalesOptimizer.calculate(', 'sell-plan-status', 'sim-body', 'requested_percent')),
        'balancer_scenario': ('templates/base.html', ('data-balancer-movements', 'data-balancer-weights', 'payload.conditional_buys', 'data-private="units"')),
        'balancer_scenario_styles': ('static/balancer.css', ('.balancer-view', '.balancer-group', '.balancer-track')),
        'balancer_scenario_web': ('templates/balancer.html', ('balancer_scenario(payload)',)),
        'balancer_scenario_pwa': ('templates/pwa/balancer.html', ('balancer_scenario(payload)',)),
        'balancer_custody_section': ('templates/balancer_custody.html', ('custody-balancer', 'custody.transfers', 'row.feasible_pct')),
        'balancer_custody_engine': ('custody_balancer.py', ('def compare_custody(', "'ideal_nominal'", "'ideal_feasible'", "'transfer_count'")),
        'buy_custom_fibo_ui': ('templates/trade_sim.html', ('id="fibo-split-reset"', 'id="fibo-split-apply"', 'refreshFiboDraft', 'showFiboControls();paint();')),
        'forecast_elliott_table': ('templates/forecast.html', ('Simulación - Ondas Elliott', '<th>O5 (SH3)</th>')),
        'orders_workflow': ('orders_workflow.py', ('def registered_orders(', 'def validate_transition(', 'def write_event(', 'PENDIENTE_CONCILIACION')),
        'orders_management_api': ('app.py', ('def manage_order_lifecycle(',"'/api/orders/manage'")),
        'forecast_master_pivots': ('app.py', ("'published_cl':w.get('cycle_low')", "'cl_status':w.get('cl_status','PROPUESTO')", "'waves':w.get('waves',{})")),
    }
    critical['forecast_master_v3035']=('wave_macro_context.py', ('def published_forecast_context(', "'simulation_only':True", "'O1_source':'07_PIVOTES_PUBLICADO'"))
    critical['fast_spot_v3034']=('app.py', ('KAIROS_PRIMARY_SPOT_TIMEOUT_SECONDS', "'SEPARATE_EXPLICIT_ACTION'", 'def _refresh_history_snapshot():'))
    critical['kucoin_diagnostics_v3036']=('templates/settings.html', ('data-provider="kucoin"', 'id="settings-history-panel"'))
    critical['btc_trend_v3038']=('app.py', ('def cached_btc_weekly_regime(', "snapshot.get('history_day_utc')", "latest_sunday=today"))
    critical['kucoin_primary_v3039']=('app.py', ("MARKET_PROVIDERS=(('KUCOIN_MCP_URL'", 'def _validate_history_bundle(', "'history_by_source'"))
    critical['history_control_v3034']=('templates/settings.html', ('id="history-refresh"','id="history-observed"'))
    critical['portfolio7_partial_gate']=('partial_portfolio.py',('VISTA_PARCIAL_WEB_PWA_AUTORIZADA','read_only_valuation','BORRADOR'))
    critical['portfolio7_partial_ui']=('templates/partial_portfolio.html',('data-partial-portfolio','NO CERTIFICADO','data-partial-balancer','grid-template-columns:minmax(0,1fr)','td[data-label]::before'))
    critical['portfolio7_executive_ui']=('templates/partial_portfolio.html',('data-executive-summary','data-allocation-chart','data-custody-chart','data-weight-chart'))
    critical['publication_gate_ui']=('templates/publication_gate.html',('data-publication-gate','MASTER en BORRADOR','Consultar Balancer'))
    critical['qualified_accounting']=('qualified_accounting.py',('KCR_SALVEDADES_V1','group cost mismatch','funding bridge mismatch','patrimonial bridge mismatch'))
    files = {}
    for key, (filename, markers) in critical.items():
        try:
            payload = (BASE / filename).read_bytes()
            content = payload.decode('utf-8')
            files[key] = {'present': True, 'sha256_12': hashlib.sha256(payload).hexdigest()[:12],
                          'markers_ok': all(marker in content for marker in markers)}
        except (OSError, UnicodeError):
            files[key] = {'present': False, 'sha256_12': None, 'markers_ok': False}
    return {'consistent': all(f['present'] and f['markers_ok'] for f in files.values()),
            'files': files}


# B05: health has separate tiers. /health remains a cheap liveness check for Render.
# An authenticated, explicit diagnostic request performs live provider calls.
_DEPENDENCY_LOCK=threading.Lock()
_DEPENDENCY_LAST={'checked_utc':None,'providers':{},'modules':{},'status':'NOT_CHECKED'}


def _live_provider_probe(provider):
    if provider=='sheets':
        try:
            state=get_state(force=True)
            return {'status':'OK','snapshot_id':state['control']['snapshot_id'],
                    'schema_version':state['control']['schema_version'],
                    'homologation':state.get('homologation',{}).get('status','NOT_VERIFIED')}
        except Exception as exc:
            return {'status':'DATA_ERROR','category':public_failure_code(exc)}
    result=_check_provider(provider)
    return {**result,'category':result.get('diagnostic',{}).get('code')}


def _module_dependency_states(providers):
    dependencies={
        'portafolio':('sheets','binance'),
        'balancer':('sheets','binance'),
        'compras':('sheets','binance','hyperliquid'),
        'ventas':('sheets','binance'),
        'forecast':('sheets','binance','hyperliquid'),
        'ordenes':('sheets','binance','hyperliquid'),
        'tradingbot':('sheets','binance'),
        'configuracion':('sheets',),
    }
    result={}
    for name,deps in dependencies.items():
        valuation_only=name in ('portafolio','balancer','ventas','compras','forecast','ordenes')
        required=tuple(d for d in deps if not(valuation_only and d=='binance'))
        spot_ready=any(providers.get(d,{}).get('status')=='OK' for d in ('binance','kucoin'))
        ready=all(providers.get(d,{}).get('status')=='OK' for d in required) and (spot_ready if valuation_only else True)
        result[name]={'status':'DEPENDENCIES_OK' if ready else 'BLOCKED_OR_PARTIAL',
                      'dependencies':list(required),'scope':'DEPENDENCY_READINESS_ONLY_NOT_END_TO_END'}
        if valuation_only:result[name]['spot_any_of']=['binance','kucoin']
    return result



@app.route('/api/health/diagnostics')
def health_diagnostics():
    checked=datetime.now(timezone.utc).isoformat().replace('+00:00','Z')
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures={name:pool.submit(_live_provider_probe,name) for name in ('sheets','binance','kucoin','hyperliquid')}
        providers={name:future.result() for name,future in futures.items()}
    modules=_module_dependency_states(providers)
    assets=_deployed_asset_status()
    status='OK' if assets['consistent'] and all(p['status']=='OK' for p in providers.values()) else 'DEGRADED'
    with _DEPENDENCY_LOCK:
        _DEPENDENCY_LAST.update(checked_utc=checked,providers=providers,modules=modules,status=status)
    return jsonify({'status':status,'checked_utc':checked,
                    'server':{'status':'UP' if assets['consistent'] else 'DEGRADED',
                              'version':APP_VERSION,'release_assets_consistent':assets['consistent']},
                    'operational_providers':providers,'functional_modules':modules,
                    'note':'Módulos: evaluación de dependencias, NO prueba funcional extremo a extremo. Sin órdenes ni escrituras.'}), (200 if status=='OK' else 503)


@app.route('/health')
def health():
    assets = _deployed_asset_status()
    with _DEPENDENCY_LOCK:
        last=dict(_DEPENDENCY_LAST)
    response = {'status': 'UP' if assets['consistent'] else 'DEGRADED',
                'service': 'KairosWeb', 'version': APP_VERSION, 'release_suite':'2026.11.05.3', 'component_versions':{'KairosWeb': APP_VERSION, 'KairosGPT': '1.3.22', 'MCP_Binance': '5.4.1', 'MCP_KuCoin': '1.1.0', 'MCP_Hyperliquid': '1.0.1', 'MASTER_schema': '5.0.0'},
                'server':{'status':'UP' if assets['consistent'] else 'DEGRADED'},
                'operational_providers':{k:v.get('status','NOT_CHECKED') for k,v in last['providers'].items()},
                'functional_modules':{k:v.get('status','NOT_CHECKED') for k,v in last['modules'].items()},
                'last_deep_check_utc':last['checked_utc'],
                'deep_check_status':last['status'], 'release_assets': assets,
                'sheets_status': sheet_cache_status()}
    return jsonify(response), (200 if assets['consistent'] else 503)

@app.route('/api/portfolio')
def portfolio():
    try:
        observed, dashboard = load_live_dashboard()
        if g.kairos_state['read_only_valuation']:
            return jsonify(_published_valuation(dashboard, observed))
        return jsonify({'status':'OK_CON_SALVEDADES' if g.kairos_state.get('accounting_qualification') else 'OK', 'source':market_source()+' MCP + Google Sheets PUBLICADO',
                    'snapshot_id':g.kairos_state['control']['snapshot_id'],
                    'unreconciled_fills':g.kairos_state.get('unreconciled_fills', []),
                    'config_source':'12_PARAMETROS_KAIROS', 'observed_at':observed, **_active_dashboard(dashboard)})
    except Exception as exc:
        diag = diagnostic_error(exc, 'portfolio')
        return jsonify({'status':'DATA_ERROR','reason':diag['message'],'diagnostic':diag,**market_cache_status()}), 503

@app.route('/api/market-status')
def market_status_endpoint():
    return jsonify(market_cache_status())

@app.route('/api/mcp-status')
def mcp_status():
    return jsonify({'binance_configured':bool(os.getenv('BINANCE_MCP_URL')),
                    'kucoin_configured':bool(os.getenv('KUCOIN_MCP_URL')),
                    'hyperliquid_configured':bool(os.getenv('HYPERLIQUID_MCP_URL')),
                    'hyperliquid_usage':'Macro HYPE only; no Binance/HYPE price fallback',
                    'google_sheets_configured':bool(os.getenv('KAIROS_GOOGLE_SERVICE_ACCOUNT_JSON') or os.getenv('GOOGLE_APPLICATION_CREDENTIALS'))})

@app.route('/api/mcp-config-check')
def mcp_config_check():
    checks={}
    for name, env in [('binance','BINANCE_MCP_URL'),('kucoin','KUCOIN_MCP_URL'),('hyperliquid','HYPERLIQUID_MCP_URL')]:
        endpoint=os.getenv(env,'').strip()
        parsed=urlsplit(endpoint) if endpoint else None
        checks[name]={
            'configured':bool(endpoint),
            'https':bool(parsed and parsed.scheme=='https'),
            'host_present':bool(parsed and parsed.hostname),
            'path_is_mcp':bool(parsed and parsed.path.rstrip('/')=='/mcp'),
            'contains_quotes':('\"' in endpoint or "'" in endpoint),
            'contains_whitespace':any(c.isspace() for c in endpoint),
        }
    return jsonify({'status':'OK','checks':checks,'note':'El diagnóstico no revela URLs, contraseñas ni tokens.'})

_MCP_LAST_OK = {}
_MCP_LAST_LOCK = threading.Lock()


def _check_provider(provider):
    checks={
        'binance':('BINANCE_MCP_URL','get_kairos_spot_prices',{}),
        'kucoin':('KUCOIN_MCP_URL','get_kairos_kucoin_spot_prices',{}),
        'hyperliquid':('HYPERLIQUID_MCP_URL','get_hype_spot_market',{}),
    }
    if provider not in checks:
        raise ValueError('Proveedor no reconocido')
    env,tool,args=checks[provider]
    if not os.getenv(env):return {'status':'NOT_CONFIGURED','category':'NOT_CONFIGURED','last_success_utc':None}
    try:
        # Provider identity is tested directly, never through the valuation fallback.
        pause=_active_mcp_pause(env)
        if pause:raise pause
        response=_accept_mcp_response(env,asyncio.run(call_mcp(env,tool,args)))
        if response.get('status')!='OK':raise RuntimeError('MCP status not OK')
        if provider in ('binance','kucoin'):
            expected_source={'binance':'Binance Spot','kucoin':'KuCoin Spot'}[provider]
            if response.get('source')!=expected_source:raise ValueError('Unexpected diagnostic provider source')
            _validate_spot_payload(response, required_tokens=MCP_MARKET_TOKENS)
        now=datetime.now(timezone.utc).isoformat().replace('+00:00','Z')
        with _MCP_LAST_LOCK:_MCP_LAST_OK[provider]=now
        return {'status':'OK','source':response.get('source'),
                'records':len(response.get('records') or []) if provider in ('binance','kucoin') else None,
                'observed_at':response.get('as_observed_utc'),
                'checked_utc':now,'last_success_utc':now}
    except Exception as exc:
        diag=diagnostic_error(exc,provider)
        with _MCP_LAST_LOCK:previous=_MCP_LAST_OK.get(provider)
        return {'status':'DATA_ERROR','diagnostic':diag,'last_success_utc':previous,
                'checked_utc':datetime.now(timezone.utc).isoformat().replace('+00:00','Z')}


@app.route('/api/mcp-diagnostics')
def mcp_diagnostics():
    provider=request.args.get('provider','').strip().lower()
    if provider and provider not in ('binance','kucoin','hyperliquid'):
        return jsonify({'status':'INVALID_PROVIDER'}),400
    names=[provider] if provider else ['binance','kucoin','hyperliquid']
    results={name:_check_provider(name) for name in names}
    return jsonify({'status':'OK' if all(x['status']=='OK' for x in results.values()) else 'CHECK_REQUIRED',
                    'providers':results,'refresh':'Consulta read-only; /health NO reinicia Render.'})


@app.route('/api/admin/session')
def admin_session_state():
    # Does not disclose the secret or grant authentication. Allows MCP diagnosis
    # even when 01_CONTROL cannot be read from Google Sheets.
    return jsonify({'status':'OK','is_admin':bool(_admin_authorized()),
                    'csrf_token':session.get('csrf_token') if _admin_authorized() else None})


@app.route('/api/history/refresh', methods=['POST'])
def history_refresh():
    if not _portfolio_authorized():
        return jsonify({'status':'PORTFOLIO_AUTH_REQUIRED'}),401
    if not _same_origin() or not _csrf_ok():
        return jsonify({'status':'FORBIDDEN'}),403
    try:
        return jsonify(_refresh_history_snapshot())
    except Exception as exc:
        return jsonify({'status':'DATA_ERROR','diagnostic':diagnostic_error(exc,'history:manual-refresh')}),503


@app.route('/api/spot/refresh', methods=['POST'])
def spot_refresh():
    # User-level refresh only: never writes MASTER or touches orders.
    if not _portfolio_authorized():
        return jsonify({'status':'PORTFOLIO_AUTH_REQUIRED'}), 401
    if not _same_origin() or not _csrf_ok():
        return jsonify({'status':'FORBIDDEN'}), 403
    try:
        observed, _ = load_live_dashboard(force=True)
        return jsonify({'status':'OK','observed_at':observed, **market_cache_status(),
                        'unreconciled_fills':g.kairos_state.get('unreconciled_fills', []),
                        'history':'SEPARATE_EXPLICIT_ACTION'})
    except Exception as exc:
        diag=diagnostic_error(exc,'spot:manual-refresh')
        # Previous snapshot stays labeled with its original observation time;
        # it is never silently promoted to the time of this failed refresh.
        return jsonify({'status':'DATA_ERROR','diagnostic':diag,**market_cache_status()}),503


@app.route('/api/mcp-refresh',methods=['POST'])
def mcp_refresh():
    # Administrative diagnostics: no financial mutation.
    if not _same_origin() or not _admin_authorized() or not _csrf_ok():
        return jsonify({'status':'ADMIN_AUTH_REQUIRED'}),403
    payload=request.get_json(silent=True) or {}
    provider=payload.get('provider')
    if provider not in ('binance','kucoin','hyperliquid'):
        return jsonify({'status':'INVALID_PROVIDER'}),400
    check=_check_provider(provider)
    return jsonify({'status':check['status'],'provider':provider,'result':check,
                    'note':'Consulta de diagnóstico sin cambios en el MASTER.'}), (200 if check['status']=='OK' else 503)


@app.route('/api/hype-macro')
def hype_macro():
    try:
        # Macro from closed native Spot HYPE/USDC days, aggregated ourselves to
        # Monday-Sunday UTC full weeks; 1w provider candles may have another anchor.
        data=call_mcp_resilient('HYPERLIQUID_MCP_URL','get_hype_spot_ohlcv',
                                  {'interval':'1d','start_date':'2024-11-29','limit':1200})
        weekly=aggregate_weeks(data)
        return jsonify({'status':'OK','market':'HYPE/USDC Spot macro', 'data':weekly})
    except Exception as exc:
        app.logger.error('HYPE macro error type=%s', type(exc).__name__)
        return jsonify({'status':'DATA_ERROR','origin':'HYPERLIQUID_MCP',
                        'reason':'HYPE Spot 1D o semanas UTC completas no disponibles.'}),503

@app.route('/api/sheets-status')
def google_sheets_status():
    # Does not reveal secrets, share names, or sheet values. Live read requested.
    try:
        state=get_state()
        return jsonify({'status':'OK','source':'GOOGLE_SHEETS',
                        'snapshot_id':state['control']['snapshot_id'],
                        'published_utc':state['control']['publicado_utc'],
                        'fecha_corte':state['control']['fecha_corte'],
                        'schema_version':state['control']['schema_version'],
                        'tokens':len(state['tokens']), 'parameter_count':len(state['parameters']),
                        'o5_proceeds_split':{'BTC':state['parameters']['O5_BTC_PROCEEDS_FRACTION']['value'],
                                              'USDT':state['parameters']['O5_USDT_PROCEEDS_FRACTION']['value']},
                        'bsi_sell':'BLOQUEADO', 'tradingbot':'WATCH',
                        'homologation':state.get('homologation',{}),
                        'cache':sheet_cache_status()})
    except Exception as exc:
        app.logger.error('Sheets status failure category=%s type=%s',public_failure_code(exc),type(exc).__name__)
        return jsonify({'status':'DATA_ERROR','origin':'GOOGLE_SHEETS',
                        'reason':'Error de conexión, credenciales, publicación o integridad de Google Sheets.',
                        'category':public_failure_code(exc)}),503

@app.route('/api/modes')
def modes_api():
    return jsonify({'status':'OK','execution':'PRELIMINARY_PAGES', 'read_only':True,
                    'modes':[dict(m, availability='PRELIMINARY_PAGE') for m in MODE_DEFS if m['slug'] in ENABLED_MODE_SLUGS]})

def _qualified_release_preflight():
    # Invoked only in the Gunicorn worker, after fork. Read-only live validation.
    from google_sheets_master import _remote_data, preflight_qualified_publication, parse_master, homologation_certificate
    stage='remote'
    try:
        raw=_remote_data()
        stage='parse'
        from google_sheets_master import SHEETS
        control={r[0]:r[1] for r in raw[SHEETS['control']] if len(r)>1 and r[0]}
        if control.get('estado_publicacion')=='PUBLICADO':
            state=parse_master(raw)
            if not state.get('accounting_qualification'):
                app.logger.info('KCR_QUALIFIED_PREFLIGHT NOT_APPLICABLE')
                return
            valuation=parse_master(raw,valuation_only=True)
            if valuation['control']['snapshot_id']!=state['control']['snapshot_id']:
                raise SheetDataError('publication identity mismatch')
            if state.get('read_only_valuation') or state.get('workflow_pending') or state.get('unreconciled_fills'):
                raise SheetDataError('qualified accounting: live publication gate failed')
            cert=homologation_certificate(state,state['control']['snapshot_id'],state['control']['publicado_utc'],datetime.now(timezone.utc).isoformat())
            if cert[-1]!='BASE_CONTABLE_VALIDADA_CON_SALVEDADES' or (state.get('homologation') or {}).get('status')!='CURRENT':
                raise SheetDataError('qualified accounting: live certification evidence mismatch')
            from partial_portfolio import prepare_preview
            stage='preview'
            preview=prepare_preview(raw,SHEETS,certified=True)
            if len(preview['rows'])!=len(state['active_tokens']):
                raise SheetDataError('qualified accounting: preview universe mismatch')
            app.logger.warning('KCR_QUALIFIED_PREFLIGHT PASS LIVE_PUBLISHED_WITH_EXCEPTIONS')
            stage='smoke'
            # Internal ephemeral Flask client, GET only, no external session.
            if not app.secret_key or not os.getenv('KAIROS_WEB_PASSWORD'):
                app.logger.warning('KCR_V4131_SMOKE BLOCKED AUTH_NOT_CONFIGURED')
                return
            client=app.test_client()
            now=time.time()
            with client.session_transaction(base_url='https://localhost') as local_session:
                local_session.update(kairos_portfolio=True,portfolio_remember_me=False,
                    portfolio_credential_tag=_credential_tag('portfolio'),
                    portfolio_login_at=now,portfolio_seen_at=now,
                    csrf_token=secrets.token_urlsafe(32),logout_csrf=secrets.token_urlsafe(32))
            for prefix in ('/pwa','/mode'):
                for page in ('portafolio','balancer','ordenes','historial'):
                    path=prefix+'/'+page
                    response=client.get(path,base_url='https://localhost')
                    body=response.get_data(as_text=True)
                    marker='data-publication="PUBLICADO"' if page!='historial' else None
                    ok=response.status_code==200 and (marker is None or marker in body) and 'DATA ERROR' not in body
                    app.logger.warning('KCR_V4131_SMOKE %s path=%s http=%s', 'PASS' if ok else 'FAIL',path,response.status_code)
            return
        result=preflight_qualified_publication(raw)
        app.logger.warning('KCR_QUALIFIED_PREFLIGHT PASS BASE_CONTABLE_CON_SALVEDADES' if result is not None else 'KCR_QUALIFIED_PREFLIGHT NOT_APPLICABLE')
    except Exception as exc:
        app.logger.error('KCR_QUALIFIED_PREFLIGHT FAIL stage=%s category=%s class=%s location=%s',stage,_request_failure_code(exc,stage),type(exc).__name__,_safe_failure_location(exc))


if __name__=='__main__':
    app.run(host='0.0.0.0',port=int(os.environ.get('PORT','10000')))

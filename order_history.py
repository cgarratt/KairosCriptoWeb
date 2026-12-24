"""Read-only history across the order journal and canonical ledgers."""
from calendar import monthrange
from datetime import datetime, timedelta
from decimal import Decimal
from math import isfinite
from typing import NamedTuple
from zoneinfo import ZoneInfo

LIMA = ZoneInfo('America/Lima')
VISIBLE_STATES = {'CONFIRMADA', 'EJECUTADA'}
CANONICAL_STATES = {'CONFIRMADA': 'CONFIRMADA', 'FILLED': 'EJECUTADA', 'COMPLETED': 'EJECUTADA'}
VERIFIED_FILLS = {'SI', 'TRUE', 'CONCILIADO', 'VERIFICADO'}
HISTORY_PERIODS = {
    'day': 'Last day',
    'week': 'Last week',
    'month': 'Last month',
    'three-months': 'Last three months',
    'year': 'Last year',
}
DEFAULT_HISTORY_PERIOD = 'year'


def history_period_start(period, end):
    if period in ('day', 'week'):
        return end - timedelta(days={'day': 1, 'week': 7}[period])
    months = {'month': 1, 'three-months': 3, 'year': 12}[period]
    year, month_index = divmod(end.year * 12 + end.month - 1 - months, 12)
    month = month_index + 1
    return end.replace(year=year, month=month, day=min(end.day, monthrange(year, month)[1]))


def history_token(value):
    token = str(value or '').strip().upper()
    return 'PUMP' if token == 'PUMPFUN' else token


def _timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        instant = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
        return instant.astimezone(LIMA) if instant.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _exchange_key(venue, order_id):
    venue = str(venue or '').strip().casefold()
    order_id = str(order_id or '').strip()
    return (venue, order_id) if venue and order_id else None


def _amount(value):
    return Decimal(str(value)) if type(value) in (int, float) and isfinite(value) and value > 0 else None


class Fill(NamedTuple):
    time: datetime | None
    amount: Decimal | None
    units: Decimal | None


def _unit_price(amount, units):
    return amount / units if amount is not None and units is not None else None


def _fill_details(rows):
    fills = {}
    for cells in rows[1:]:
        if len(cells) <= 13 or str(cells[13]).strip().upper() not in VERIFIED_FILLS:
            continue
        key = _exchange_key(cells[0], cells[1])
        if key is None:
            continue
        trade_id = str(cells[2] or '').strip()
        group = fills.setdefault(key, {})
        identity = (trade_id, history_token(cells[3]), str(cells[4]).strip().upper())
        details = Fill(_timestamp(cells[5]), _amount(cells[10]), _amount(cells[6]))
        if identity in group and group[identity] != details:
            group[identity] = Fill(None, None, None)
        else:
            group[identity] = details
    return fills


def _archived_dates(events):
    dates = {}
    for event in events:
        key = _exchange_key(event.get('venue'), event.get('exchange_order_id'))
        date = _timestamp(event.get('actualizado_utc'))
        if key is None or date is None or event['estado'] not in VISIBLE_STATES:
            continue
        match = (key, history_token(event['token']), event['lado'], event['estado'])
        dates[match] = min(dates.get(match, date), date)
    return dates


def build_order_history(registry):
    """Use one row per order and preserve the distinction between states and fills."""
    orders, by_exchange = [], {}
    for record in registry['records']:
        status = record['estado']
        if status not in VISIBLE_STATES:
            continue
        executed = status == 'EJECUTADA'
        order_id = str(record.get('exchange_order_id') or '')
        venue = str(record.get('venue') or '')
        quantity = record.get('unidades_ejecutadas' if executed else 'unidades_previstas')
        amount = _amount(record.get('importe_ejecutado' if executed else 'importe_previsto'))
        row = {
            'id': order_id or record['kairos_order_id'], 'venue': venue, 'token': history_token(record['token']),
            'side': record['lado'], 'status': status, 'stage': record.get('tramo'),
            'date': _timestamp(record.get('actualizado_utc')), 'date_label': 'Registro de gestión',
            'quantity': quantity, 'amount': amount, 'price': _unit_price(amount, _amount(quantity)),
            'price_label': 'Promedio registrado' if executed else 'Precio previsto',
            'currency': record.get('moneda_cotizada'),
            'reconciled': record.get('conciliacion') == 'CONCILIADA_EN_05',
        }
        orders.append(row)
        key = _exchange_key(venue, order_id)
        if key:
            by_exchange[key] = row

    fills = _fill_details(registry.get('fill_rows', []))
    archived_dates = _archived_dates(registry.get('archived_events', []))
    for cells in registry.get('canonical_rows', [])[1:]:
        if len(cells) <= 14 or not cells[14]:
            continue
        status = CANONICAL_STATES.get(str(cells[11]).strip().upper())
        if status is None:
            continue
        venue, order_id = str(cells[0] or ''), str(cells[1] or '')
        key = _exchange_key(venue, order_id)
        token, side = history_token(cells[2]), str(cells[3]).strip().upper()
        existing = by_exchange.get(key)
        executed = status == 'EJECUTADA'
        if existing and existing['status'] == 'EJECUTADA' and not executed:
            continue
        matching = {trade_id: details for (trade_id, asset, direction), details in fills.get(key, {}).items()
                    if asset == token and direction == side} if executed else {}
        price = None
        price_label = 'Promedio de ejecución'
        if '' in matching and len(matching) > 1:
            matching = {trade_id: details for trade_id, details in matching.items() if trade_id}
            # Mixed aggregate and individual fills do not establish a complete total.
            amount = None
        else:
            amounts = [fill.amount for fill in matching.values()]
            amount = sum(amounts) if amounts and all(item is not None for item in amounts) else None
            units = [fill.units for fill in matching.values()]
            if units and all(item is not None for item in units):
                price = _unit_price(amount, sum(units))
        date = max((fill.time for fill in matching.values() if fill.time), default=None)
        label = 'Última ejecución en exchange'
        if date is None:
            date = _timestamp(cells[13]) or _timestamp(cells[12])
            label = 'Fecha del registro contable'
        same_order_state = existing and existing['status'] == status and existing['token'] == token and existing['side'] == side
        if date is None:
            date = (existing['date'] if same_order_state else None) or archived_dates.get((key, token, side, status))
            label = 'Registro de gestión'
        currency = 'USDC' if venue.strip().casefold() == 'hyperliquid' and token == 'HYPE' else 'USDT'
        if not executed:
            amount = _amount(cells[9])
            price = _amount(cells[6])
            price_label = 'Precio límite' if price is not None else 'Precio previsto'
            if price is None:
                price = _unit_price(amount, _amount(cells[7]))
        if same_order_state and existing['currency'] == currency:
            if amount is None:
                amount = existing['amount']
            if price is None:
                price, price_label = existing['price'], existing['price_label']
        row = {
            'id': order_id or (existing['id'] if existing else ''), 'venue': venue, 'token': token,
            'side': side, 'status': status, 'stage': cells[5], 'date': date, 'date_label': label,
            'quantity': cells[8 if executed else 7], 'amount': amount, 'currency': currency,
            'price': price, 'price_label': price_label, 'reconciled': bool(matching) and _amount(cells[8 if executed else 7]) is not None,
            'qualified_receipt': bool(executed and matching and 'AJUSTES_MENORES_ACEPTADOS' in str(cells[15] if len(cells)>15 else '') and _amount(cells[8]) is None),
        }
        if existing:
            existing.update(row)
        else:
            orders.append(row)
            if key:
                by_exchange[key] = row
    return orders

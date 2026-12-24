"""KairosCripto 4.10.0. One read-only plan per published snapshot and MCP observation."""
import json
import math
from venue_allocation import cash_from_snapshot
from orders_inbox import (allocate_infra_buys, overweight_sell_plan,
                          sell_capacity_usdt, TIER_SELL_FRACTIONS)

POLICY = {
    'BTC_ACCUMULATION_ENABLED': True,
    'BTC_ACCUMULATION_TRIGGER': 'POSITIVE_VERIFIED_GAIN_VS_BTC',
    'BTC_ACCUMULATION_WEIGHT_CAP': 'NONE',
    'BTC_ACCUMULATION_SCOPE': 'PROFIT_ONLY_EXCHANGE_FREE',
}


def _number(x):
    return type(x) in (int, float) and 0 <= x < math.inf


def _approved(params, key):
    item = params.get(key, {})
    if item.get('status') == 'APROBADO' and item.get('module') == 'BALANCER':
        return item.get('value')


def _entry(params, snapshot, row):
    token = row['token']
    raw = _approved(params, 'BTC_ACCUMULATION_BASE_' + token)
    if not raw or not snapshot:
        return None
    try:
        h = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(h, dict) or h.get('snapshot') != snapshot or h.get('token') != token:
        return None
    if not _number(h.get('units')) or h['units'] != row['units'] or not h['units']:
        return None
    if not isinstance(h.get('evidence'), str) or not h['evidence'].strip():
        return None
    if h.get('kind') == 'HYBRID' and h.get('verified') is False:
        if _number(h.get('estimatedBTC')) and h['estimatedBTC'] > 0:
            return h
    if h.get('kind') == 'VERIFIED' and h.get('verified') is True and 'estimatedBTC' not in h:
        if _number(h.get('principalBTC')) and h['principalBTC'] > 0:
            return h
    return None


def _capacity(row, entry):
    # Share the same cumulative allowance across both legs. A missing plan
    # never licenses a BTC rotation, even when its profit is verified.
    if row.get('balancer_venue_locked'):
        return 0., None
    cap = sell_capacity_usdt(row) / row['price']
    fraction = row.get('balancer_sell_fraction', TIER_SELL_FRACTIONS[row['tier']])
    cap = min(cap, max(0., row['units'] * fraction - row['reserved_sell_units']))
    plan = entry.get('plan') if entry else None
    if plan is None:
        return cap, None
    fields = ('start', 'filled', 'reserved', 'pending', 'pendingProfitUnits')
    if not isinstance(plan, dict) or not all(_number(plan.get(k)) for k in fields):
        return 0., None
    if not (plan['start'] > 0 and plan['pendingProfitUnits'] <= plan['pending']
            <= plan['reserved'] == row['reserved_sell_units']):
        return 0., None
    tier_left = plan['start'] * fraction - plan['filled'] - plan['pending']
    return max(0., min(tier_left, row['exchange_units'] - plan['reserved'],
                       row['units'] - row['hodl_units'] - row['core_units'])), plan


def consolidate(rows, reserve, band, state):
    params = state['parameters']
    # Portfolio 7 uses Binance-only operational cash and a nominal 30%
    # Exchange cap from approved custody. Hyperliquid HYPE is transitory:
    # the aggregate position is not evidence of Binance sellable units.
    portfolio7 = state.get('portfolio7', False)
    hype_binance_verified = False
    if portfolio7:
        reserve = min(reserve, cash_from_snapshot(state['snapshot']).get('Binance', 0.))
        hype_venue = params.get('EXCHANGE_VENUE_HYPE', {})
        hype_binance_verified = (hype_venue.get('status') == 'APROBADO'
                                 and hype_venue.get('value') == 'Binance')
        rows = [{**r, 'balancer_sell_fraction': state['custody_policy'][r['tier']][2],
                 'balancer_venue_locked': r['token']=='HYPE' and not hype_binance_verified}
                for r in rows]
    snapshot = state.get('control', {}).get('snapshot_id')
    enabled = all(_approved(params, k) == v and type(_approved(params, k)) is type(v)
                  for k, v in POLICY.items())
    ready = enabled and not state.get('unreconciled_fills') and not state.get('read_only_valuation')
    pending_buy = set(state.get('snapshot', {}).get('pending_buy_tokens', ()))
    prices = {r['token']: r['price'] for r in rows}
    btc = prices['BTC']
    entries, limits, plans = {}, {}, {}
    for r in rows:
        t = r['token']
        h = _entry(params, snapshot, r) if ready and t != 'BTC' else None
        entries[t] = h
        limits[t], plans[t] = _capacity(r, h if h and h['verified'] else None)
        if t in pending_buy:
            limits[t] = 0.
    sales = [s for s in overweight_sell_plan(rows, band, limits=limits) if s['value'] > 0]
    sold = {s['token']: s['units'] for s in sales}
    sale_total = sum(s['value'] for s in sales)
    after = [{**r, 'value': r['value'] - sold.get(r['token'], 0) * r['price']} for r in rows]
    subtotal = sum(r['value'] for r in after)
    for r in after:
        r['weight'] = r['value'] / subtotal if subtotal else 0.
        r['drift_pp'] = (r['weight'] - r['target']) * 100
    blocked = set(sold) | {r['token'] for r in rows if r['reserved_sell_units'] > 0}
    # Finish both ordinary previews first. Neither may buy a rotation source.
    budget = reserve + sale_total
    current_buys = allocate_infra_buys(rows, reserve, band, excluded=blocked)
    buys = allocate_infra_buys(after, budget, band, excluded=blocked)
    for b in buys:
        b['units'] = b['value'] / prices[b['token']]
    purchased = {b['token']: b['value'] for b in buys}
    buy_tokens = pending_buy | {b['token'] for b in buys + current_buys if b['value'] > 0}
    spent = sum(purchased.values())
    final = subtotal + spent
    initial = {r['token']: r['value'] for r in rows}
    targets = {r['token']: r['target'] for r in rows}
    ordinary_values = {r['token']: r['value'] + purchased.get(r['token'], 0.) for r in after}

    def deviation(values):
        total = math.fsum(values.values())
        if total <= 0:
            return None
        return .5 * math.fsum(abs(v / total - targets[t]) for t, v in values.items())

    before = deviation(initial)
    post_usdt = deviation(ordinary_values)
    trial = ordinary_values.copy()
    verified = ordinary_values.copy()
    rotations, moved = [], {}
    # Verified proposals consume the common allowance before indicative ones.
    # Ties preserve the existing portfolio order.
    for r in sorted(after, key=lambda x: not (entries[x['token']] or {}).get('verified')):
        t = r['token']
        if t == 'BTC':
            continue
        h, plan = entries[t], plans[t]
        info = dict(token=t, label='Base N/D', units=None, gross=None, gain=None, estimated=False)
        rotations.append(info)
        if not h:
            continue
        rate = r['price'] / btc
        units = r['units']
        ordinary = sold.get(t, 0.)
        base = h['principalBTC'] if h['verified'] else h['estimatedBTC']
        gain = (units - ordinary) * (rate - base / units)
        if math.isclose(units * rate, base, rel_tol=1e-12):
            gain = 0.
        info['gain'] = gain
        estimated = not h['verified']
        info['estimated'] = estimated
        if gain <= 0:
            info.update(label='Sin excedente', units=0., gross=0.)
            continue
        if t in buy_tokens:
            info.update(label='Prioridad USDT', units=0., gross=0.)
            continue
        floor = r['target'] * (1 - band / 100)
        floor_room = ordinary_values[t] - floor * final - r['reserved_sell_units'] * r['price']
        if (not final or initial[t] < floor * math.fsum(initial.values()) or floor_room <= 0
                or post_usdt > before + 1e-12):
            info.update(label='Distribución protegida', units=0., gross=0.)
            continue
        if estimated:
            # Informational only. Use the published free allowance for a new
            # scenario, never assume pending sales released any principal.
            cap, plan = _capacity(r, h)
            cap = min(cap, limits[t], units - r['hodl_units'] - r['core_units'])
        else:
            cap = limits[t]
        info['label'] = 'Verificar plan'
        if plan is not None or (estimated and 'plan' not in h):
            if plan is None:
                excess = max(0., gain / rate - r['reserved_sell_units'])
            else:
                held = plan['pendingProfitUnits']
                remaining = max(0., units - ordinary - (plan['pending'] - held))
                excess = max(0., remaining * (1 - base / (units * rate)) - held)
            qty = min(max(0., cap - ordinary), excess, floor_room / r['price'])
            # A transfer costs at most the source overweight plus the BTC
            # deficit before it starts using the remaining deviation margin.
            slack = max(0., before - deviation(trial)) * final
            source_over = max(0., trial[t] - targets[t] * final)
            btc_gap = max(0., targets['BTC'] * final - trial['BTC'])
            qty = min(qty, (source_over + btc_gap + slack) / r['price'])
            amount = qty * r['price']
            candidate = {**trial, t: trial[t] - amount, 'BTC': trial['BTC'] + amount}
            if qty < 1e-12 * units or deviation(candidate) > before + 1e-12:
                qty = 0.
            else:
                trial = candidate
                if not estimated:
                    verified = trial.copy()
                    moved[t] = amount
            info.update(units=qty, gross=qty * rate,
                        label='Rotación propuesta' if qty else 'Sin cupo adicional')
    weights = [dict(token=r['token'], current=r['weight'], target=r['target'],
                    post=verified[r['token']] / final if final else None) for r in rows]
    if portfolio7:
        for leg in (sales, current_buys, buys, rotations):
            for item in leg:
                item['venue'] = 'Binance'
        # Simulated gross SELL proceeds are not settled cash. HYPE positions in
        # transit are included in weights, not assigned a sale/rotation.
    return dict(portfolio7=portfolio7, hype_binance_verified=hype_binance_verified, sells=sales, sale_total=sale_total, budget=budget, reserve=reserve,
                conditional_buys=buys, buy_total=spent, remaining_budget=max(0., budget-spent),
                buys=current_buys, btc_rows=rotations, btc_ready=ready,
                btc_total=sum(moved.values()) / btc if moved else None,
                drift_initial=before, drift_usdt=post_usdt, drift_scenario=deviation(trial),
                protected_band=band, final_weights=weights)

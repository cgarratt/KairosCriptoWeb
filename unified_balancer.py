"""KairosCripto 4.9.1. One read-only plan per published snapshot and MCP observation."""
import json
import math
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
    cap = sell_capacity_usdt(row) / row['price']
    plan = entry.get('plan') if entry else None
    if plan is None:
        return cap, None
    fields = ('start', 'filled', 'reserved', 'pending', 'pendingProfitUnits')
    if not isinstance(plan, dict) or not all(_number(plan.get(k)) for k in fields):
        return 0., None
    if not (plan['start'] > 0 and plan['pendingProfitUnits'] <= plan['pending']
            <= plan['reserved'] == row['reserved_sell_units']):
        return 0., None
    tier_left = plan['start'] * TIER_SELL_FRACTIONS[row['tier']] - plan['filled'] - plan['pending']
    return max(0., min(tier_left, row['exchange_units'] - plan['reserved'],
                       row['units'] - row['hodl_units'] - row['core_units'])), plan


def consolidate(rows, reserve, band, state):
    params = state['parameters']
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
    rotations, moved = [], {}
    for r in after:
        t = r['token']
        if t == 'BTC':
            continue
        h, plan = entries[t], plans[t]
        info = dict(token=t, label='Base N/D', units=None, gross=None, gain=None, conflict=False, estimated=False, alternative=False)
        rotations.append(info)
        if not h:
            continue
        rate = r['price'] / btc
        units = r['units']
        ordinary = sold.get(t, 0.)
        base = h['principalBTC'] if h['verified'] else h['estimatedBTC']
        # Pro-rata releases principal for ordinary disposals only.
        gain = (units - ordinary) * (rate - base / units)
        if math.isclose(units * rate, base, rel_tol=1e-12):
            gain = 0.
        info['gain'] = gain
        estimated = not h['verified']
        info['estimated'] = estimated
        if gain <= 0:
            info.update(label='Sin excedente', units=0., gross=0.)
            continue
        if estimated:
            # Informational only. Use the published free allowance for a new
            # scenario, never assume pending sales released any principal.
            cap, plan = _capacity(r, h)
            cap = min(cap, limits[t], units - r['hodl_units'] - r['core_units'])
        else:
            cap = limits[t]
        info['label'] = 'Verificar plan'
        if t in pending_buy:
            info['label'] = 'Compra pendiente'
        elif plan is not None or (estimated and 'plan' not in h):
            if plan is None:
                excess = max(0., gain / rate - r['reserved_sell_units'])
            else:
                held = plan['pendingProfitUnits']
                remaining = max(0., units - ordinary - (plan['pending'] - held))
                excess = max(0., remaining * (1 - base / (units * rate)) - held)
            qty = min(max(0., cap - ordinary), excess)
            if qty < 1e-12 * units:
                qty = 0.
            info.update(units=qty, gross=qty * rate,
                        label='Rotación propuesta' if qty else 'Sin cupo adicional')
            if qty and not estimated:
                moved[t] = qty * r['price']
        if estimated:
            continue
        if info['units'] is None or info['units'] > 0 or r['reserved_sell_units']:
            blocked.add(t)
            info['conflict'] = r['drift_pp'] < -r['drift_band_pp'] - 1e-8
    budget = reserve + sale_total
    # BTC already received in the scenario counts toward its ordinary deficit.
    incoming = sum(moved.values())
    projected = [{**r, 'value': r['value'] - moved.get(r['token'], 0.)
                  + (incoming if r['token'] == 'BTC' else 0.)} for r in after]
    buys = allocate_infra_buys(projected, budget, band, excluded=blocked)
    for b in buys:
        b['units'] = b['value'] / prices[b['token']]
    purchased = {b['token']: b['value'] for b in buys}
    for item in rotations:
        if item['estimated'] and item['units'] and purchased.get(item['token'], 0.) > 0:
            item['alternative'] = True
    spent = sum(purchased.values())
    final = subtotal + spent
    weights = [dict(token=r['token'], current=before['weight'], target=r['target'],
                    post=(r['value'] + purchased.get(r['token'], 0.)) / final if final else None)
               for before, r in zip(rows, projected)]
    return dict(sells=sales, sale_total=sale_total, budget=budget, reserve=reserve,
                conditional_buys=buys, buy_total=spent, remaining_budget=max(0., budget-spent),
                buys=allocate_infra_buys(rows, reserve, band, excluded=blocked),
                btc_rows=rotations, btc_ready=ready, btc_total=incoming / btc if moved else None,
                final_weights=weights)

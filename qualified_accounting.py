"""Accounting-only accepted exceptions; exact private evidence, no new fills."""
from math import isfinite, isclose

MARKER = 'AJUSTES_MENORES_ACEPTADOS'
SCOPE = 'BASE_CONTABLE_VALIDADA_CON_SALVEDADES'
CASH = 'OK_CON_SALVEDADES'

def cell(r, i):
    return r[i] if len(r)>i else None

def need(condition, label):
    if not condition:
        raise ValueError('qualified accounting: '+label)

def number(v):
    need(type(v) in (int,float) and isfinite(v),'numeric evidence')
    return float(v)

def close(a,b):
    return isclose(number(a),number(b),rel_tol=1e-10,abs_tol=1e-7)

def approved(blocks, control):
    """Return accepted historical receipt keys only; no invented quantities."""
    if MARKER not in str(control.get('comentario','')):
        return None
    integral = {r[0]:r for r in blocks['integral'] if r and r[0]}
    required = ('AJUSTE_FINANCIACION','AJUSTE_PATRIMONIO','GRUPO_PUMP_KUCOIN')
    need('KCR_SALVEDADES_V1' in integral and all(k in integral for k in required),'registry missing')
    need(all(sum(1 for r in blocks['integral'] if r and r[0]==k)==1 for k in required),'duplicate exception')
    cash, patrimony, group = [integral[k] for k in required]
    case=cell(group,1)
    need(isinstance(case,str) and case in control['comentario'] and all(cell(r,1)==case and cell(r,2)=='ACEPTADO' for r in (cash,patrimony,group)),'authorization identity')
    need(cell(cash,4)=='USDT' and cell(patrimony,4)=='USD_EQ' and cell(cash,5)==cell(patrimony,5)=='NO_ADITIVO_SIN_FLUJO','adjustment scope')
    keys=str(cell(group,5)).split('|')
    need(len(keys)==3 and keys[0]=='KuCoin' and all(keys[1:]) and keys[1]!=keys[2],'group identity')
    members={('KuCoin',k) for k in keys[1:]}
    group_units=number(cell(group,3)); group_cost=number(cell(group,4))
    need(group_units>0 and group_cost>0,'group totals')
    order_rows=[r for r in blocks['orders'][1:] if r and (cell(r,0),cell(r,1)) in members]
    fill_rows=[r for r in blocks['fills'][1:] if r and (cell(r,0),cell(r,1)) in members]
    workflow=[r for r in blocks['order_workflow'][1:] if r and (cell(r,5),cell(r,11)) in members]
    need(len(order_rows)==len(fill_rows)==len(workflow)==2,'group record count')
    total=0.
    for key in members:
        oo=[r for r in order_rows if (cell(r,0),cell(r,1))==key]
        ff=[r for r in fill_rows if (cell(r,0),cell(r,1))==key]
        ww=[r for r in workflow if (cell(r,5),cell(r,11))==key]
        need(len(oo)==len(ff)==len(ww)==1,'group duplicate')
        o,f,w=oo[0],ff[0],ww[0]
        need(cell(o,2)=='PUMPFUN' and cell(o,3)=='BUY' and cell(o,11)=='COMPLETED' and cell(o,5)=='ROTACION_PORTFOLIO_7' and cell(o,14) and MARKER in str(cell(o,15)),'order evidence')
        need(cell(f,3)=='PUMPFUN' and cell(f,4)=='BUY' and cell(f,2) in ('',None) and cell(f,13)=='SI' and cell(f,15)==key[0]+'|'+key[1]+'|ORDER_AGGREGATE_NO_TRADE_IDS' and MARKER in str(cell(f,14)),'fill provenance')
        need(all(cell(r,i) in ('',None) for r,i in ((o,7),(o,8),(f,6),(f,9),(w,12),(w,14))),'unknown units changed')
        need(cell(w,6)=='PUMPFUN' and cell(w,7)=='BUY' and cell(w,10)=='EJECUTADA' and cell(w,21)=='PENDIENTE_CANTIDAD_INDIVIDUAL' and cell(w,22)=='USDT' and MARKER in str(cell(w,20)),'journal evidence')
        need(str(int(group_units)) in str(cell(f,14)) and str(int(group_units)) in str(cell(o,15)),'aggregate evidence')
        gross=number(cell(f,10)); fee=number(cell(f,11))
        need(gross>0 and fee>=0 and cell(f,8)=='USDT' and close(fee,cell(f,7)) and close(fee,cell(o,10)) and close(gross,cell(w,15)) and close(fee,cell(w,17)),'quote or fee mismatch')
        total+=gross+fee
    need(close(total,group_cost),'group cost mismatch')
    # Recompute the twelve-order funding bridge; no amounts inferred from units.
    rotation=[r for r in blocks['orders'][1:] if cell(r,5)=='ROTACION_PORTFOLIO_7']
    rotkeys={(cell(r,0),cell(r,1)):cell(r,3) for r in rotation}
    need(len(rotation)==len(rotkeys)==12,'rotation order count')
    receipts=[r for r in blocks['fills'][1:] if (cell(r,0),cell(r,1)) in rotkeys]
    need(len(receipts)==12 and len({(cell(r,0),cell(r,1)) for r in receipts})==12,'rotation receipt count')
    bridge=0.
    for r in receipts:
        gross,fee=number(cell(r,10)),number(cell(r,11))
        side=rotkeys[(cell(r,0),cell(r,1))]
        need(side==cell(r,4) and side in ('BUY','SELL') and gross>0 and fee>=0 and cell(r,13)=='SI','rotation receipt')
        bridge+=gross-fee if side=='SELL' else -(gross+fee)
    need(close(bridge,cell(cash,3)),'funding bridge mismatch')
    vals=[number(cell(integral[k],1)) for k in ('Capital total aportado','Retiros históricos','Pérdidas realizadas totales ajustadas','Costo abierto de posiciones','Diferencia de conciliación')]
    need(close(vals[0]-vals[1]-vals[2]-vals[3],vals[4]) and close(vals[4],cell(patrimony,3)) and close(vals[3],control['Costo abierto cripto']),'patrimonial bridge mismatch')
    need(all(number(control[k])==0 for k in ('Liquidez física','Reserva QF','USDT operativo')) and str(control.get('ordenes_activas_declaradas'))=='0','cash or commitments changed')
    return dict(scope=SCOPE,case=case,receipt_keys=members,group_units=group_units,group_cost=group_cost,funding_difference=bridge,patrimonial_difference=vals[4])

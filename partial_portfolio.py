"""Isolated, non-publishable Portfolio 7 projection. No writes or cached balances."""
from math import isfinite, isclose
from datetime import date

MARKER = 'VISTA_PARCIAL_WEB_PWA_AUTORIZADA'
CASE = 'KCR-PORT7-20261224-01'
PATHS = frozenset(('/mode/portafolio','/mode/balancer','/pwa/portafolio','/pwa/balancer'))
EXPECTED = {'BTC':('T1',.30),'ETH':('T1',.15),'SOL':('T1',.15),
            'LINK':('T2',.10),'HYPE':('T2',.10),'ONDO':('T2',.10),'PUMPFUN':('T2',.10)}
RETIRED = {'HBAR','SUI','PEPE','PLUME','VIRTUAL'}

def require(ok, label):
    if not ok:
        raise ValueError('Vista parcial no disponible: '+label)

def num(v):
    require(type(v) in (float,int) and isfinite(v) and v>=0,'número inválido')
    return float(v)

def close(a,b):
    return isclose(a,b,rel_tol=1e-9,abs_tol=1e-8)

def unique(rows):
    out={}
    for r in rows:
        if r and r[0]:
            require(r[0] not in out,'fila duplicada')
            out[r[0]]=r
    return out

def prepare_preview(raw, ranges, *, certified=False):
    # No change to the canonical parser, publication flag, or snapshot cache.
    def rows(key):
        return raw[ranges[key]][1:]
    control={k:r[1] for k,r in unique(rows('control')).items() if len(r)>1}
    comment=str(control.get('comentario',''))
    require(control.get('estado_publicacion')==('PUBLICADO' if certified else 'BORRADOR') and control.get('schema_version')=='5.0.0'
            and CASE in comment and MARKER in comment,'autorización o expediente')
    require(str(control.get('ordenes_activas_declaradas'))=='0' and
            str(control.get('fills_pendientes_registro_declarados'))=='0','compromisos no declarados en cero')
    require(control.get('legacy_snapshots_enabled') is False,'fuente histórica no permitida')
    validation={k:r[1] for k,r in unique(rows('validation')).items() if len(r)>1}
    for key in ('7 tokens activos y 5 retirados','Targets cripto suman 100%','Custodia suma unidades','Reserva QF sin duplicar'):
        require(validation.get(key)=='OK',key)
    require(validation.get('Estado publicación')==('PUBLICADO' if certified else 'BORRADOR'),'estado inconsistente')
    require(validation.get('Total USDT conciliado')==('OK_CON_SALVEDADES' if certified else 'OK_SALDO_DECLARADO_DIFERENCIA_PENDIENTE'),'caja no confirmada')
    params={}
    for r in rows('parameters'):
        if len(r)>5 and r[1]:
            require(r[1] not in params,'parámetro duplicado')
            params[r[1]]={'module':r[0],'value':r[2],'status':r[5]}
    for key,value in {'ACTIVE_TOKEN_COUNT':7,'TIER_1_TARGET':.6,'TIER_2_TARGET':.4,
                      'DRIFT_BAND_RELATIVE_PCT':5,'BTC_NEVER_SELL':True,
                      'NO_AUTOMATIC_ORDERS':True,'BALANCER_AUTO_RESERVE_ENABLED':False,
                      'FRESH_DATA_FAIL_CLOSED':True,'QUOTES_PROVIDER':'BINANCE_SPOT_MCP'}.items():
        p=params.get(key,{})
        require(p.get('status')=='APROBADO' and p.get('value')==value,key)
    policy={k:[num(x) for x in r[1:4]] for k,r in unique(rows('custody')).items() if k in ('T1','T2') and len(r)>4 and r[4]=='OK'}
    require(policy=={'T1':[.4,.3,.3],'T2':[0.,.7,.3]},'custodia objetivo')
    pos=unique([r for r in rows('positions') if r and r[0] in set(EXPECTED)|RETIRED])
    require(set(pos)==set(EXPECTED)|RETIRED,'universo')
    result=[]; cost=0.
    for token,r in pos.items():
        t,h,c,e,total,avg,opened=[num(v) for v in r[3:10]]
        require(r[12]=='OK' and close(h+c+e,total) and close(total,num(r[13])) and close(total*avg,opened),'inventario o costo '+token)
        if token in RETIRED:
            require(r[2]=='RETIRADO' and t==total==opened==0,'retirado no vacío')
            continue
        tier,target=EXPECTED[token]
        require(r[2]==tier and close(t,target),'target '+token)
        market='PUMP' if token=='PUMPFUN' else token
        require(r[1]==market,'alias '+token)
        if token=='BTC':require(c==e==0,'BTC protegido')
        day=date.fromisoformat(str(r[10])).isoformat()
        result.append(dict(token=market,tier=tier,target=t,units=total,hodl_units=h,core_units=c,
                           exchange_units=e,reserved_sell_units=0.,avg_cost=avg,cost=opened,as_of=day))
        cost+=opened
    require(close(cost,num(control['Costo abierto cripto'])),'costo agregado')
    cash=unique(rows('liquidity'))
    venues={k:num(r[1]) for k,r in cash.items() if len(r)>2 and r[2] in ('OPERATIVO','TRADING_QF')}
    require({'Binance','KuCoin','Hyperliquid','Quantfury'}.issubset(venues) and all(v==0 for v in venues.values()),'caja física')
    for k in ('TOTAL LIQUIDEZ','RESERVA TRADING QF','USDT OPERATIVO','Total informado por usuario','Diferencia de conciliación'):
        require(num(cash[k][1])==0,k)
    require(num(control['Liquidez física'])==num(control['Reserva QF'])==num(control['USDT operativo'])==0,'caja control')
    return {'case':CASE,'rows':result,'cost':cost,'cash':0.,'comment':comment,'policy':policy,
            'state':{'portfolio7':True,'read_only_valuation':True,'unreconciled_fills':True,
                     'control':{},'parameters':params,'custody_policy':policy,
                     'snapshot':{'liquidity_venues_USDT':venues,'trading_real_fixed_USDT':0.,'reserved_buy_usdt_by_venue':{}}}}

def value_preview(preview, prices):
    rows=[dict(r,price=num(prices[r['token']])) for r in preview['rows']]
    require(all(r['price']>0 for r in rows),'precio cero')
    for r in rows:r['value']=r['units']*r['price']
    total=sum(r['value'] for r in rows)
    require(total>0,'valor cero')
    for r in rows:
        r['weight']=r['value']/total
        r['drift_pp']=100*(r['weight']-r['target'])
        r['drift_band_pp']=5*r['target']
        r['status']='SOBRE' if r['drift_pp']>r['drift_band_pp']+1e-9 else 'INFRA' if r['drift_pp']<-r['drift_band_pp']-1e-9 else 'NEUTRAL'
    return rows,total

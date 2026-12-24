import unittest
from copy import deepcopy
from partial_portfolio import prepare_preview, value_preview, EXPECTED, RETIRED, MARKER, CASE

def fixture():
    ctrl={'estado_publicacion':'BORRADOR','schema_version':'5.0.0','comentario':CASE+' '+MARKER,'ordenes_activas_declaradas':'0','fills_pendientes_registro_declarados':'0','legacy_snapshots_enabled':False,'Costo abierto cripto':70.,'Liquidez física':0,'Reserva QF':0,'USDT operativo':0}
    val={k:'OK' for k in ('7 tokens activos y 5 retirados','Targets cripto suman 100%','Custodia suma unidades','Reserva QF sin duplicar')}
    val.update({'Estado publicación':'BORRADOR','Total USDT conciliado':'OK_SALDO_DECLARADO_DIFERENCIA_PENDIENTE'})
    params={'ACTIVE_TOKEN_COUNT':7,'TIER_1_TARGET':.6,'TIER_2_TARGET':.4,'DRIFT_BAND_RELATIVE_PCT':5,'BTC_NEVER_SELL':True,'NO_AUTOMATIC_ORDERS':True,'BALANCER_AUTO_RESERVE_ENABLED':False,'FRESH_DATA_FAIL_CLOSED':True,'QUOTES_PROVIDER':'BINANCE_SPOT_MCP'}
    positions=[]
    for t,(tier,target) in EXPECTED.items():
        h,c,e=(1.,0.,0.) if t=='BTC' else (0.,.7,.3)
        positions.append([t,'PUMP' if t=='PUMPFUN' else t,tier,target,h,c,e,1.,10.,10.,'2026-12-24','','OK',1.])
    positions += [[t,t,'RETIRADO',0,0,0,0,0,0,'2026-12-24','','OK',0] for t in sorted(RETIRED)]
    data={'control':list(map(list,ctrl.items())),'validation':list(map(list,val.items())), 'parameters':[['TEST',k,v,'','','APROBADO'] for k,v in params.items()], 'positions':positions,'custody':[['T1',.4,.3,.3,'OK'],['T2',0,.7,.3,'OK']], 'liquidity':[[t,0,'TRADING_QF' if t=='Quantfury' else 'OPERATIVO'] for t in ('Binance','KuCoin','Hyperliquid','Quantfury')]+[[t,0] for t in ('TOTAL LIQUIDEZ','RESERVA TRADING QF','USDT OPERATIVO','Total informado por usuario','Diferencia de conciliación')]}
    return {k:[['header']]+v for k,v in data.items()},{k:k for k in data}

class PreviewTests(unittest.TestCase):
    def test_read_only(self):
        raw,ranges=fixture(); old=deepcopy(raw)
        p=prepare_preview(raw,ranges)
        self.assertEqual(raw,old)
        self.assertEqual(len(p['rows']),7)
        self.assertTrue(p['state']['read_only_valuation'])
        self.assertTrue(p['state']['unreconciled_fills'])
        self.assertEqual(p['state']['control'],{})
        rows,total=value_preview(p,{r['token']:10 for r in p['rows']})
        self.assertEqual(total,70)
        self.assertAlmostEqual(sum(r['weight'] for r in rows),1)
        self.assertEqual(len(rows),7)
    def test_fail_closed(self):
        for key,row,col,value in [('control',3,1,'no permission'),('positions',1,4,.5),('positions',8,7,1),('liquidity',1,1,5),('parameters',1,2,10),('validation',1,1,'ERROR')]:
            raw,ranges=fixture();raw[key][row][col]=value
            with self.subTest(key=key,row=row):
                with self.assertRaises(ValueError):prepare_preview(raw,ranges)
    def test_no_prices(self):
        raw,ranges=fixture();p=prepare_preview(raw,ranges)
        with self.assertRaises(KeyError):value_preview(p,{})

if __name__=='__main__':unittest.main()

import unittest
from copy import deepcopy
from qualified_accounting import approved, MARKER, SCOPE

def fixture():
    case='TEST-PORT7'
    # Synthetic amounts and identifiers only.
    order_rows=[]; fill_rows=[]; journal=[]
    for j in range(12):
        venue='KuCoin' if j<2 else 'Binance'
        key='test-order-'+str(j)
        token='PUMPFUN' if j<2 else 'ETH'
        side='BUY' if j<5 else 'SELL'
        o=['']*16; f=['']*16
        o[0:6]=[venue,key,token,side,'MARKET','ROTACION_PORTFOLIO_7']; o[10]=1.;o[11]='COMPLETED';o[14]='source';o[15]=MARKER+' 7000'
        f[0:5]=[venue,key,'',token,side];f[7]=1.;f[8]='USDT';f[10]=100.;f[11]=1.;f[13]='SI';f[14]=MARKER+' 7000';f[15]=venue+'|'+key+'|ORDER_AGGREGATE_NO_TRADE_IDS'
        if j<2:
            w=['']*23;w[5:8]=[venue,token,side];w[10:12]=['EJECUTADA',key];w[15]=100.;w[17]=1.;w[20]=MARKER;w[21:23]=['PENDIENTE_CANTIDAD_INDIVIDUAL','USDT'];journal.append(w)
        order_rows.append(o);fill_rows.append(f)
    integral=[['KCR_SALVEDADES_V1'],['AJUSTE_FINANCIACION',case,'ACEPTADO',188.,'USDT','NO_ADITIVO_SIN_FLUJO'],['AJUSTE_PATRIMONIO',case,'ACEPTADO',-10.,'USD_EQ','NO_ADITIVO_SIN_FLUJO'],['GRUPO_PUMP_KUCOIN',case,'ACEPTADO',7000,202.,'KuCoin|test-order-0|test-order-1'],['Capital total aportado',1000.],['Retiros históricos',0.],['Pérdidas realizadas totales ajustadas',100.],['Costo abierto de posiciones',910.],['Diferencia de conciliación',-10.]]
    control={'comentario':case+' '+MARKER,'Costo abierto cripto':910.,'Liquidez física':0,'Reserva QF':0,'USDT operativo':0,'ordenes_activas_declaradas':'0'}
    return dict(integral=integral,orders=[[]]+order_rows,fills=[[]]+fill_rows,order_workflow=[[]]+journal),control

class Tests(unittest.TestCase):
    def test_positive(self):
        b,c=fixture(); old=deepcopy(b);p=approved(b,c);self.assertEqual(p['scope'],SCOPE);self.assertEqual(len(p['receipt_keys']),2);self.assertEqual(p['funding_difference'],188.);self.assertEqual(b,old)
    def test_fail_closed(self):
        for k,i,j,v in [('orders',1,8,10),('fills',1,6,1),('fills',1,10,99),('fills',1,15,'bad'),('order_workflow',1,21,'VERIFICADO'),('integral',1,3,999),('integral',2,3,0),('integral',3,4,205),('integral',3,3,1)]:
            b,c=fixture();b[k][i][j]=v
            with self.subTest(k=k,i=i,j=j),self.assertRaises(ValueError):approved(b,c)
    def test_unapproved(self):
        b,c=fixture();c['comentario']='TEST-PORT7';self.assertIsNone(approved(b,c))
if __name__=='__main__':unittest.main()

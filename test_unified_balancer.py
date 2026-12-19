import json
import unittest
from pathlib import Path
from jinja2 import Environment, FileSystemLoader
from orders_inbox import portfolio_candidates
from unified_balancer import consolidate, POLICY


def setup_case(eth=15., reserve=12., principal=.1, reserved=0., filled=0.):
    rows = []
    for t, n, price, target in [('BTC', .5, 100, .3), ('ETH', eth, 1, .3), ('SOL', 30., 1, .4)]:
        w = n * price / (80 + eth)
        rows.append(dict(token=t, price=price, units=n, value=n*price, tier='T1',
                         weight=w, target=target, drift_pp=(w-target)*100, drift_band_pp=5*target,
                         exchange_units=0 if t=='BTC' else .5*n, core_units=0 if t=='BTC' else .5*n,
                         hodl_units=n if t=='BTC' else 0, reserved_sell_units=reserved if t=='ETH' else 0))
    entry = dict(snapshot='X', token='ETH', units=eth, kind='VERIFIED', verified=True,
                 evidence='fixture', principalBTC=principal,
                 plan=dict(start=eth, filled=filled, reserved=reserved, pending=reserved, pendingProfitUnits=0))
    state = dict(control={'snapshot_id':'X'}, snapshot={}, parameters={
        k:dict(value=v, status='APROBADO', module='BALANCER') for k,v in POLICY.items()})
    def run():
        state['parameters']['BTC_ACCUMULATION_BASE_ETH']=dict(
            value=json.dumps(entry), status='APROBADO', module='BALANCER')
        return consolidate(rows, reserve, 5, state)
    return run, rows, state, entry


class Unified(unittest.TestCase):
    def test_priority_and_accounting(self):
        run, rows, state, h = setup_case()
        r = run()
        self.assertEqual(r, run())
        self.assertTrue(r['btc_rows'][0]['conflict'])
        self.assertAlmostEqual(r['btc_total'], .045)
        self.assertAlmostEqual(r['final_weights'][0]['post'],54.5/107)
        self.assertAlmostEqual(sum(x['post'] for x in r['final_weights']),1.)
        self.assertEqual(r['budget'],12)
        for x in ['conditional_buys','buys']:
            self.assertEqual([b['token'] for b in r[x]],['SOL'])
        self.assertFalse(any(b['token']=='ETH' for b in portfolio_candidates({'rows':rows}, r)))
        self.assertEqual(rows[1]['units'],15)

    def test_remaining_profit(self):
        run, rows, state, h = setup_case(eth=38., principal=.342)
        r=run()
        q=r['sells'][0]['units']
        self.assertGreater(q,0)
        self.assertAlmostEqual(r['btc_rows'][0]['units'], (38-q)*.1)
        self.assertAlmostEqual(r['budget'],12+q)
        self.assertLessEqual(r['buy_total'],r['budget'])
        self.assertFalse(any(x['token']=='BTC' for x in r['sells']))

    def test_unverified(self):
        for change in [dict(snapshot='old'),dict(verified=False),dict(principalBTC=.15),
                       dict(principalBTC=-1),dict(units=1),dict(principalBTC=True),
                       dict(kind='HYBRID', verified=False, estimatedBTC=.03),dict(evidence='')]:
            run, rows, state, h = setup_case()
            h.update(change)
            r=run()
            self.assertIsNone(r['btc_total'])
            self.assertIn('ETH',[x['token'] for x in r['conditional_buys']])

    def test_reservations(self):
        run, rows, state, h = setup_case(reserved=1.,filled=2.)
        self.assertAlmostEqual(run()['btc_rows'][0]['units'],1.5)
        h['plan']['reserved']=2
        self.assertIsNone(run()['btc_total'])
        del h['plan']
        self.assertIsNone(run()['btc_rows'][0]['units'])
        self.assertTrue(run()['btc_rows'][0]['conflict'])
        run, rows, state, h = setup_case(reserved=2.,principal=.12)
        h['plan']['pendingProfitUnits']=2
        self.assertAlmostEqual(run()['btc_rows'][0]['units'],1.)
        state['snapshot']['pending_buy_tokens']=['ETH']
        self.assertIsNone(run()['btc_total'])

    def test_limits(self):
        for units in [15,31,36,40,70,100]:
            for tier,fraction in [('T1',.3),('T2',.5)]:
                run,rows,state,h=setup_case(eth=units,reserved=1.,filled=2.)
                rows[1]['tier']=tier
                r=run()
                used=sum(x['units'] for x in r['sells'] if x['token']=='ETH')+r['btc_rows'][0]['units']
                self.assertLessEqual(used, min(units*.5-1,units*fraction-3)+1e-8)
                self.assertAlmostEqual(sum(x['post'] for x in r['final_weights']),1)

    def test_policy_and_cash(self):
        run,rows,state,h=setup_case(reserve=0.)
        self.assertFalse(run()['conditional_buys'])
        self.assertTrue(run()['btc_total'])
        state['read_only_valuation']=True
        self.assertFalse(run()['btc_ready'])
        state['read_only_valuation']=False
        del state['parameters']['BTC_ACCUMULATION_SCOPE']
        self.assertFalse(run()['btc_ready'])

    def test_web_pwa(self):
        env=Environment(loader=FileSystemLoader(Path(__file__).parent/'templates'),autoescape=True)
        env.globals.update(url_for=lambda *a,**k:'/', request=type('Request',(),{'path':'/pwa/balancer'}))
        payload=setup_case()[0]()
        for name in ('balancer.html','pwa/balancer.html'):
            html=env.get_template(name).render(payload=payload)
            self.assertEqual(html.count('Compra suspendida'),1)
            self.assertIn('0.04500000',html)
            self.assertIn('data-balancer-weights',html)

    def test_rotation_display_only(self):
        env = Environment(loader=FileSystemLoader(Path(__file__).parent/'templates'),autoescape=True)
        env.globals.update(url_for=lambda *a,**k:'/', request=type('Request',(),{'path':'/pwa/balancer'}))
        for name in ('balancer.html','pwa/balancer.html'):
            template = env.get_template(name)
            run, rows, state, entry = setup_case()
            def section():
                return template.render(payload=run()).split('id="rotation-title"')[1].split('</section>')[0]
            self.assertIn('Base verificada', section())
            self.assertNotIn('SOL', section())
            entry.update(kind='HYBRID',verified=False,estimatedBTC=.1)
            self.assertIn('Estimación', section())
            self.assertIn('ETH', section())
            self.assertNotIn('SOL', section())
            for cost in (.15,.16):
                entry['estimatedBTC']=cost
                self.assertIn('No hay rotaciones propuestas', section())
                self.assertNotIn('<table', section())
            entry['estimatedBTC']=.1
            rows[1].update(exchange_units=0.,core_units=15.)
            self.assertNotIn('ETH', section())
            entry['snapshot']='old'
            self.assertIn('pendiente de conciliación', section())
            self.assertNotIn('<table', section())

    def test_estimate_is_an_alternative_only(self):
        run, rows, state, h = setup_case()
        h.update(kind='HYBRID', verified=False, estimatedBTC=.1)
        del h['plan'], h['principalBTC']
        result = run()
        item = result['btc_rows'][0]
        self.assertTrue(item['estimated'] and item['alternative'])
        self.assertAlmostEqual(item['units'], 4.5)
        self.assertAlmostEqual(item['gross'], .045)
        self.assertIsNone(result['btc_total'])
        h['snapshot'] = 'previous'
        other = run()
        self.assertIsNone(other['btc_rows'][0]['units'])
        for k in ('sells','buys','conditional_buys','final_weights','remaining_budget'):
            self.assertEqual(result[k], other[k])

    def test_estimated_caps(self):
        run, rows, state, h = setup_case(eth=38., reserved=1., filled=2.)
        h.update(kind='HYBRID', verified=False, estimatedBTC=.01)
        result = run()
        ordinary = result['sells'][0]['units']
        self.assertGreater(ordinary, 0)
        self.assertAlmostEqual(result['btc_rows'][0]['units'] + ordinary, 38*.3-3.)
        del h['plan']
        self.assertAlmostEqual(run()['btc_rows'][0]['units'] + ordinary, 38*.3-1.)
        rows[1].update(exchange_units=2.,core_units=36.)
        self.assertEqual(run()['btc_rows'][0]['units'],0.)

    def test_estimate_zero_and_pending(self):
        run, rows, state, h = setup_case(reserved=1.)
        h.update(kind='HYBRID', verified=False, estimatedBTC=.16)
        del h['plan']
        for cost in (.16,.15):
            h['estimatedBTC']=cost
            row = run()['btc_rows'][0]
            self.assertEqual((row['units'],row['gross']), (0.,0.))
        h['estimatedBTC']=.13
        self.assertAlmostEqual(run()['btc_rows'][0]['units'],1.)
        state['snapshot']['pending_buy_tokens']=['ETH']
        self.assertIsNone(run()['btc_rows'][0]['gross'])
        state['snapshot'].clear()
        h['plan']={}
        self.assertIsNone(run()['btc_rows'][0]['units'])

if __name__=='__main__':
    unittest.main()

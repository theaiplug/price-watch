import unittest, watch as w
N = 1798820000
def m(mc=1e6, **k): return dict(px=mc / 1e9, mc=mc, liq=1e4, pool='p', v6=5e4, v24=1e5, age=2e5, h24=1., pools=['p'], **k)
def run(st, now=N, M=None, P=None, F=None, B=None, W=None, tops=None):
    return w.check(st, now, {'SIR': m(), 'SRF': m(2e4)} if M is None else M, P, F, B, W or {}, tops or {})
D = '7XTcGUHf8vYp7MtRVVHrkBzbKxvnFjnjtwB6jpecsLGz'
class T(unittest.TestCase):
    def test_quiet(self): st = {}; self.assertEqual(run(st) + run(st), [])
    def test_move_then_rearm(self):
        st = {}; run(st); M = {'SRF': m(3e4)}
        self.assertIn('SRF UP 50%', run(st, M=M)[0]); self.assertEqual(run(st, M=M), [])
    def test_lines(self):
        w.LINES['SRF'] = (1e4, 1e5); self.addCleanup(w.LINES.update, SRF=())
        st = {}; r = lambda mc: [a.split(chr(10))[0] for a in run(st, M={'SRF': m(mc)}) if '🎯' in a]
        self.assertEqual([r(x) for x in (5e4, 1.01e5, 9.8e4, 1.01e5, 9e4, 1.02e5, 1.06e5, 5e4, 9e3, 1.02e4, 1.1e4)],
                         [[], ['🎯 SRF ABOVE $100K'], [], [], ['🎯 SRF BELOW $100K'], [], ['🎯 SRF ABOVE $100K'],
                          ['🎯 SRF BELOW $100K'], ['🎯 SRF BELOW $10K'], [], ['🎯 SRF ABOVE $10K']])
    def test_failed_reads_are_silent(self):
        st = {}; T = {'SIR': {'a': 'owner1234'}}; run(st, B={'a': 5e7}, tops=T, W={D: 5e6})
        self.assertEqual(run(st, M={}, B=None, tops=T, W={D: None}), [])
        self.assertIn('BIG HOLDER OUT', run(st, B={'a': 0}, tops=T, W={D: 5e6})[0])
    def test_small_cut_ignored_but_adds_up(self):
        st = {}; T = {'SIR': {'a': 'owner1234'}}; r = lambda b: run(st, B={'a': b}, tops=T)
        r(1e7); self.assertEqual(r(8.5e6), []); self.assertIn('CUT', r(7.5e6)[0]); self.assertEqual(r(7.4e6), [])
    def test_wallet_and_lock(self):
        st = {}; run(st, W={D: 0, w.LOCK: 3.5e7}); a = run(st, W={D: 3.5e7, w.LOCK: 0})
        self.assertEqual(len(a), 2); self.assertIn('The dev wallet', a[0]); self.assertIn('came out of the lock', a[1])
    def test_where_it_went(self):
        b = lambda o, v, mint='M': dict(owner=o, mint=mint, uiTokenAmount=dict(uiAmountString=str(v)))
        def go(*metas): out = dict(sold=0., usd=0., to={}, bought=0.); [w.add(out, x, 'me', 'M', ['pool']) for x in metas]; return w.story(out, 1e-5)
        U = w.STABLE[0]
        sale = dict(preTokenBalances=[b('me', 5e6), b('pool', 1e7), b('me', 0, U)], postTokenBalances=[b('me', 1e6), b('pool', 1.4e7), b('me', 120, U)])
        sol = dict(preTokenBalances=[b('me', 5e6), b('pool', 1e7)], postTokenBalances=[b('me', 0), b('pool', 1.5e7)])
        sent = dict(preTokenBalances=[b('me', 5e6)], postTokenBalances=[b('me', 0), b('Friend12345', 5e6)])
        back = dict(preTokenBalances=[b('me', 0), b('pool', 1e7)], postTokenBalances=[b('me', 1e6), b('pool', 9e6)])
        self.assertEqual(go(sale), 'Sold 4.0M for $120.'); self.assertEqual(go(sol), 'Sold 5.0M (about $50).'); self.assertEqual(go(sent), 'Sent 5.0M to wallet Frie…2345, not a sale.')
        self.assertEqual(go(sale, sent, back), 'Sold 4.0M for $120. Sent 5.0M to wallet Frie…2345, not a sale. Bought 1.0M back.'); self.assertIsNone(go(back))
    def test_unlock_each_once(self):
        st = {}; n = sum(len(run(st, now=t)) for t in range(w.UNLOCK - 6 * 86400, w.UNLOCK + 7200, 300)); self.assertEqual(n, 4)
    def test_launches(self):
        st = {}; P = dict(l3=5, p3=40); self.assertEqual(len(run(st, P=P)), 1); self.assertEqual(run(st, now=N + 300, P=P), [])
        self.assertEqual(run({}, P=dict(l3=0, p3=4)), [])
    def test_engine(self): self.assertIn('SAM VOLUME', run({}, M={'SAM': dict(m(), v6=1e4)})[0])
    def test_flow(self):
        F = dict(buy=100., sell=1200., mins=20, last=N - 60); self.assertIn('REAL SELLING', run({}, F=F)[0]); self.assertEqual(run({}, F=dict(F, last=N - 9e3)), [])
    def test_split(self):
        t = lambda a, k, v: dict(attributes=dict(tx_from_address=a, kind=k, volume_in_usd=str(v), block_timestamp='2027-01-01T14:00:00Z'))
        r = w.split([t('bot', 'buy', 100), t('bot', 'sell', 95), t('x', 'buy', 50), t('y', 'sell', 20)])
        self.assertEqual((r['buy'], r['sell'], r['buyers']), (50, 20, 1)); self.assertAlmostEqual(r['churn'], 195 / 265)
unittest.main()

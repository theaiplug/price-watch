import unittest, fomo as f
N = 1798830000
def tx(payer, d): return dict(transaction=dict(message=dict(accountKeys=[dict(pubkey=payer)])), meta=dict(preTokenBalances=[dict(owner=o, mint=f.w.SRF, uiTokenAmount=dict(uiAmountString=str(a))) for o, a, b in d], postTokenBalances=[dict(owner=o, mint=f.w.SRF, uiTokenAmount=dict(uiAmountString=str(b))) for o, a, b in d]))
E = lambda who, usd, m=10: [N - m * 60, who, usd, usd * 1e4]
run = lambda L, st=None: f.check(st or dict(E=L, fired={}), N)
class X(unittest.TestCase):
    def test_user(self):
        D = [('pool', 1e8, 9e7), ('me', 0, 1e7)]
        self.assertEqual(f.user(tx(f.PAYER, D), ['pool']), ('me', 1e7)); self.assertIsNone(f.user(tx('me', D), ['pool']))
    def test_loading(self): self.assertIn('LOADING UP', run([E(k, 30) for k in 'abcd'])[0])
    def test_one_whale_is_not_loading(self): self.assertEqual(run([E('a', 900), E('b', 5)]), [])
    def test_selling(self): self.assertIn('SELLING', run([E(k, -40) for k in 'abcd'] + [E('z', 20)])[0])
    def test_back_and_forth_and_old(self): self.assertEqual(run([x for k in 'abcd' for x in (E(k, 30), E(k, -30))] + [E(k, 90, 70) for k in 'efgh']), [])
    def test_mixed(self): self.assertEqual(run([E(k, 30) for k in 'abcd'] + [E(k, -30) for k in 'efgh']), [])
    def test_once_an_hour(self): st = dict(E=[E(k, 30) for k in 'abcd'], fired={}); self.assertEqual((len(f.check(st, N)), len(f.check(st, N + 300))), (1, 0))
unittest.main()

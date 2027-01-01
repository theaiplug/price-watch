import unittest, paper as p
T = 1798820000
def play(caps, st=None, gap=60, t=T):
    st = st or p.new(t); out = []
    for i, c in enumerate(caps): hi, lo = c if isinstance(c, tuple) else (c, c); out += p.step(st, (t + i * gap, hi * 1e3, lo * 1e3, lo * 1e3))
    return st, out
class X(unittest.TestCase):
    def test_touch_is_no_fill(self): self.assertEqual(play([41, 43.2])[1], [])
    def test_round_trip(self):
        st, out = play([41, 43.5, 35, 30.6, 28, 27, 25.7], gap=600)
        self.assertEqual((st['trips'], st['sales'], len(out)), (1, 1, 3)); self.assertAlmostEqual(st['coins'], 8e5 + 2e5 * .85 * .975 ** 2 * (43 / 31 + 43 / 26) / 2, 3)
        self.assertAlmostEqual(st['cash'], 2e5 * 43e-6 * .975 * .15); self.assertIn('Round trip done', out[2])
        self.assertEqual(play([43.5], st, t=T + 9000)[0]['sales'], 2)      # the lot can sell again
    def test_same_candle_cannot_sell_and_buy(self): st, out = play([(44, 27)]); self.assertEqual((st['sales'], len(out)), (1, 1))
    def test_runaway_sells_all_three_and_waits(self):
        st, out = play([41, 44, 56, 76, 200]); self.assertEqual((st['sales'], st['coins'], st['trips']), (3, 5e5, 0))
        self.assertLess(p.value(st, 2e5), p.START * 2e5 / p.SUPPLY); self.assertIn('still waiting to buy back: 3', p.score(st, 2e5))
    def test_crash_cancels_what_is_left(self):
        st, out = play([76, 53, (32, 25.9)]); self.assertTrue(any('canceled' in o for o in out)); self.assertEqual(sum(len(l['open'] or []) for l in st['lots']), 0)
        st, out = play([76, 53, (32, 30.5), 26.5, 25.9], gap=600); self.assertFalse(any('canceled' in o for o in out))
    def test_floor_stops_trading(self):
        st, out = play([18] * 40); self.assertEqual(len(out), 1); self.assertEqual(play([50], st, t=T + 5000)[1], [])
    def test_end(self): st, out = play([41], t=p.END); self.assertTrue(st['done']); self.assertIn('FINISHED', out[0])
    def test_coins_and_cash_never_negative(self):
        import random
        for s in range(300):
            random.seed(s); c, L = 41., []
            for _ in range(800): n = max(5, c * random.gauss(1, .05)); L.append((max(c, n), min(c, n))); c = n
            st, _ = play(L); self.assertGreaterEqual(st['coins'], 5e5 - 1e-6); self.assertGreaterEqual(st['cash'], -1e-6)
unittest.main()

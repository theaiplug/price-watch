import unittest, rotate as r
N = 1798830000
S = lambda who, m, v: [N - m * 60, who, False, v]
B = lambda who, m, v: [N - m * 60, who, True, v]
class X(unittest.TestCase):
    def test_moves(self): self.assertEqual(r.crossed([S('a', 40, 100)], [B('a', 30, 60)], N), {'a': 60})
    def test_earlier_buys_do_not_hide_it(self): self.assertEqual(r.crossed([B('a', 90, 700), S('a', 10, 195), S('a', 8, 258)], [B('a', 10, 207), B('a', 8, 255)], N), {'a': 453})
    def test_wrong_order(self): self.assertEqual(r.crossed([S('a', 20, 100)], [B('a', 30, 60)], N), {})
    def test_too_far_apart_or_old(self): self.assertEqual(r.crossed([S('a', 110, 100), S('b', 118, 50)], [B('a', 30, 60), B('b', 70, 50)], N), {})
    def test_back_and_forth_and_dust(self): self.assertEqual(r.crossed([S('a', 40, 100), B('a', 39, 90), S('b', 40, 8)], [B('a', 30, 60), B('b', 30, 8)], N), {})
    def test_known_bot(self): k = next(iter(r.SKIP)); self.assertEqual(r.crossed([S(k, 40, 100)], [B(k, 30, 60)], N), {})
    def test_other_wallets(self): self.assertEqual(r.crossed([S('a', 40, 100)], [B('b', 30, 60)], N), {})
    def test_net(self): self.assertEqual(r.net([B('a', 5, 100), S('b', 5, 30), B('c', 5, 50), S('c', 4, 48), B('d', 90, 999)], N), 70)
unittest.main()

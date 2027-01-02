import contextlib, io, tempfile, time, unittest
import follow as g
A = g.WALLETS[0]
def tx(srf, usdc): b = lambda a, c: [dict(owner=A, mint=g.w.SRF, uiTokenAmount=dict(uiAmountString=str(a))), dict(owner=A, mint=g.f.USDC, uiTokenAmount=dict(uiAmountString=str(c)))]; return dict(meta=dict(preTokenBalances=b(2e7, 900), postTokenBalances=b(2e7 + srf, 900 + usdc), preBalances=[1], postBalances=[1]), transaction=dict(message=dict(accountKeys=[A])))
class X(unittest.TestCase):
    def test_words(self):
        for a, t in (((1e7, -200, 0), 'BOUGHT\n10.0M SRF for $200 at about $20.0K'), ((-1e7, 200, 0), 'SOLD\n10.0M SRF for $200'), ((-1e7, 0, 3), 'SOLD\n10.0M SRF for 3.00 SOL'), ((-1e7, 0, 0), 'SENT OUT'), ((1e7, 0, 0), 'RECEIVED')): self.assertIn(t, g.line(A, *a))
        self.assertIsNone(g.line(A, 5, -200, 0))
    def test_runs(self):
        g.SF = tempfile.mkdtemp() + '/s'; sent, S, T, down = [], ['old'], {}, []
        g.w.rpc = lambda m, p: (None if down else [dict(signature=s, blockTime=time.time()) for s in reversed(S)] if p[0] == A else []) if m == 'getSignaturesForAddress' else T.get(p[0])
        g.w.send = lambda b, n: sent.append(b) or True; g.w.wallet_balance = lambda *a: 3e7
        def go():
            with contextlib.redirect_stdout(io.StringIO()): g.main()
        go(); self.assertEqual(len(sent[0]), 2); go(); self.assertEqual(len(sent), 1)
        S.append('n'); go(); self.assertEqual(len(sent), 1); T['n'] = tx(1e7, -200); down.append(1); go(); down.clear(); go(); go()
        self.assertEqual(len(sent), 2); self.assertIn('BOUGHT', sent[1][0]); self.assertIn('Holds 30.0M', sent[1][0])
unittest.main()

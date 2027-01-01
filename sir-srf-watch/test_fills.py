import io, json, os, tempfile, unittest, contextlib
import fills as f, watch as w
ME = 'Me1111'
def tx(srf=0, usdc=0, sol=0, me=ME):
    b = lambda a, b: [dict(owner=me, mint=w.SRF, uiTokenAmount=dict(uiAmountString=str(a))), dict(owner=me, mint=f.USDC, uiTokenAmount=dict(uiAmountString=str(b))), dict(owner='other', mint=w.SRF, uiTokenAmount=dict(uiAmountString='9e9'))]
    return dict(meta=dict(preTokenBalances=b(5e6, 100), postTokenBalances=b(5e6 + srf, 100 + usdc), preBalances=[10**9, 0], postBalances=[10**9 + int(sol * 1e9), 0]), transaction=dict(message=dict(accountKeys=[dict(pubkey=me), 'x'])))
d = lambda **k: f.describe(*f.change(tx(**k), ME))
class X(unittest.TestCase):
    def test_words(self):
        for k, t in ((dict(srf=1e6, usdc=-31), 'BOUGHT\n1,000,000 SRF for $31.00 at about $31.0K'), (dict(srf=-2e6, usdc=86), 'SOLD\n2,000,000 SRF for $86.00 at about $43.0K'),
                     (dict(srf=1e6, sol=-.5), 'BOUGHT\n1,000,000 SRF for 0.500 SOL'), (dict(srf=-1e6), 'SRF WENT OUT'), (dict(usdc=45), 'USDC CAME IN'), (dict(usdc=-45), 'USDC WENT OUT'), (dict(srf=1e6), 'SRF CAME IN')): self.assertIn(t, d(**k))
        self.assertIsNone(d(sol=-.0001)); self.assertIsNone(d(srf=5, usdc=.01))
    def test_runs(self):
        D = tempfile.mkdtemp(); f.SF = D + '/s.json'; os.environ['SRF_WALLET'] = ME; sent, S, T = [], {'old': 1}, {}; down = []
        def rpc(m, p):
            if m in down: return None
            if m == 'getTokenAccountsByOwner': return dict(value=[dict(pubkey='acc', account=dict(data=dict(parsed=dict(info=dict(tokenAmount=dict(uiAmount=5.))))))])
            if m == 'getSignaturesForAddress': return [dict(signature=s, blockTime=f.time.time() if t else 1, err=None) for s, t in S.items()]
            return T.get(p[0])
        f.w.rpc, f.w.send, log = rpc, lambda b, n: sent.append(b) or True, io.StringIO()
        def go():
            with contextlib.redirect_stdout(log): f.main()
        go(); self.assertIn('ARE ON', sent[0][0]); go(); self.assertEqual(len(sent), 1)
        S['new'] = 1; go(); self.assertEqual(len(sent), 1)                     # not readable yet
        T['new'] = tx(srf=1e6, usdc=-31); go(); go(); self.assertEqual(len(sent), 2); self.assertIn('BOUGHT', sent[1][0])
        S['n2'] = 1; T['n2'] = tx(usdc=45); down.append('getSignaturesForAddress'); go(); down.clear(); go(); self.assertEqual(len(sent), 3)
        raw = open(f.SF).read() + log.getvalue()
        for x in (ME, 'new', 'acc', '31'): self.assertNotIn(f'"{x}"', raw)
unittest.main()

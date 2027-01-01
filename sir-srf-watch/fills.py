#!/usr/bin/env python3
"""Tells the owner on Telegram when SRF or USDC moves in one wallet: bought, sold, or moved into or out of an order.

Read only: a public address from a secret, no wallet key. Logs print counts only. The saved state holds only keyed
hashes of transactions already told (caches of a public repo are not private), never an address, amount or signature.
"""
import hashlib, hmac, json, os, time
from datetime import datetime
import watch as w

SF = os.environ.get('FILLS_FILE', os.path.join(w.HERE, 'fills.json'))
USDC = 'EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v'
mark = lambda s: hmac.new((os.environ.get('TELEGRAM_BOT_TOKEN') or 'local').encode(), s.encode(), hashlib.sha256).hexdigest()[:20]


def change(tx, me):
    """(SRF, USDC, SOL) gained by the wallet in one transaction. SOL includes the network fee."""
    m = tx['meta']; out = {w.SRF: 0., USDC: 0.}
    for side, sign in (('preTokenBalances', -1), ('postTokenBalances', 1)):
        for x in m.get(side) or []:
            if x.get('owner') == me and x['mint'] in out: out[x['mint']] += sign * float(x['uiTokenAmount'].get('uiAmountString') or 0)
    keys = [k['pubkey'] if isinstance(k, dict) else k for k in tx['transaction']['message']['accountKeys']]
    sol = (m['postBalances'][keys.index(me)] - m['preBalances'][keys.index(me)]) / 1e9 if me in keys else 0.
    return out[w.SRF], out[USDC], sol


def describe(srf, usdc, sol):
    """The line to send, or None for dust and fees."""
    srf, usdc, sol = (0 if abs(srf) < 1000 else srf), (0 if abs(usdc) < 1 else usdc), (0 if abs(sol) < .01 else sol)
    n, cash = f'{abs(srf):,.0f} SRF', f'${abs(usdc):,.2f}'
    at = lambda: f' at about {w.usd(abs(usdc / srf) * 1e9)} market cap'
    if srf > 0 and usdc < 0: return f'🟢 YOU BOUGHT\n{n} for {cash}{at()}.'
    if srf < 0 and usdc > 0: return f'🟠 YOU SOLD\n{n} for {cash}{at()}.'
    if srf > 0 and sol < 0: return f'🟢 YOU BOUGHT\n{n} for {-sol:.3f} SOL.'
    if srf < 0 and sol > 0: return f'🟠 YOU SOLD\n{n} for {sol:.3f} SOL.'
    if srf > 0: return f'📥 SRF CAME IN\n{n}. A buy filled, an order was canceled, or someone sent it.'
    if srf < 0: return f'📤 SRF WENT OUT\n{n}. Normal if you just placed a sell order. If you did nothing, check your wallet now.'
    if usdc > 0: return f'📥 USDC CAME IN\n{cash}. A sell filled, an order was canceled, or someone sent it.'
    if usdc < 0: return f'📤 USDC WENT OUT\n{cash}. Normal if you just placed a buy order. If you did nothing, check your wallet now.'


def main():
    me = os.environ.get('SRF_WALLET')
    if not me: print('{"wallet": false}'); return
    try: st = json.load(open(SF))
    except (OSError, ValueError): st = None
    now, hold, watch = time.time(), {}, [me]
    for mint in (w.SRF, USDC):
        r = w.rpc('getTokenAccountsByOwner', [me, {'mint': mint}, {'encoding': 'jsonParsed'}])
        if r is None: print('{"read": false}'); return          # nothing saved, the next run tries again
        watch += [x['pubkey'] for x in r['value']]; hold[mint] = sum(float(x['account']['data']['parsed']['info']['tokenAmount']['uiAmount'] or 0) for x in r['value'])
    sigs = {}
    for a in watch:
        r = w.rpc('getSignaturesForAddress', [a, {'limit': 25}])
        if r is None: print('{"read": false}'); return
        sigs.update({x['signature']: x for x in r})
    have = f"Wallet now: {hold[w.SRF]:,.0f} SRF and ${hold[USDC]:,.2f} USDC (open orders can sit outside the wallet)."
    out, seen = [], []
    if st is None: st, out, seen = dict(since=now), ['🔔 ORDER FILL ALERTS ARE ON\n' + have], [mark(s) for s in sigs]
    else:
        for s, x in sorted(sigs.items(), key=lambda i: i[1].get('blockTime') or 0):
            if mark(s) in st['seen'] or x.get('err') or (x.get('blockTime') or now) < st['since'] - 60: seen.append(mark(s)); continue
            tx = w.rpc('getTransaction', [s, {'encoding': 'jsonParsed', 'maxSupportedTransactionVersion': 1}])
            if not tx: continue                                   # not marked, so it is read again next time
            line = describe(*change(tx, me)); seen.append(mark(s))
            if line: out.append(f"{line}\n{datetime.fromtimestamp(x.get('blockTime') or now, w.CT).strftime('%I:%M %p').lstrip('0')} CT")
        if out: out.append(have)
    ok = w.send(out, now) if out else True
    print(json.dumps(dict(read=True, messages=len(out), sent=ok)))
    if not ok: raise SystemExit(1)
    json.dump(dict(since=st['since'], seen=seen), open(SF, 'w'))


if __name__ == '__main__': main()

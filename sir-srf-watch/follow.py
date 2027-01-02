#!/usr/bin/env python3
"""Telegram alert when one of these public wallets buys, sells or sends SRF. Public data, no key. Logs print counts only."""
import json, os, time
from datetime import datetime
import fills as f, watch as w

SF = os.environ.get('FOLLOW_FILE', os.path.join(w.HERE, 'follow.json'))
WALLETS = ['9DsjDSRwhw1z2Ab36Di5pDWnpREvxAhmaKwxpCHKXwW', '2HXb1tM1kyiE9KisfQErQB9MTZcH1zdyRZ5FPfVyXC5k']


def line(me, srf, usdc, sol):
    """One line for a wallet's transaction, or None when SRF did not really move."""
    if abs(srf) < 1000: return None
    got = f'{w.amt(abs(srf))} SRF'
    paid = f' for {w.usd(abs(usdc))}' if abs(usdc) >= 1 and usdc * srf < 0 else f' for {abs(sol):.2f} SOL' if abs(sol) >= .01 and sol * srf < 0 else None
    at = f' at about {w.usd(abs(usdc / srf) * 1e9)} market cap' if paid and abs(usdc) >= 1 else ''
    word = ('🟢', 'BOUGHT') if srf > 0 and paid else ('🔴', 'SOLD') if srf < 0 and paid else ('📥', 'RECEIVED') if srf > 0 else ('📤', 'SENT OUT')
    return f'{word[0]} {w.short(me)} {word[1]}\n{got}{paid or " (swapped for another coin, or a transfer)"}{at}.'


def main():
    now = time.time()
    try: st = json.load(open(SF))
    except (OSError, ValueError): st = {}
    out, bad = [], 0
    for me in WALLETS:
        sigs = w.rpc('getSignaturesForAddress', [me, {'limit': 40}])
        if sigs is None: bad += 1; continue
        new = me not in st; seen = [] if new else st[me]['seen']; since = now if new else st[me]['since']; keep, msgs = [], []
        for x in reversed(sigs):
            s = x['signature']
            if new or s in seen or x.get('err') or (x.get('blockTime') or now) < since - 60: keep.append(s); continue
            tx = w.rpc('getTransaction', [s, {'encoding': 'jsonParsed', 'maxSupportedTransactionVersion': 1}])
            if not tx: bad += 1; continue            # not kept, so it is read again next time
            keep.append(s); l = line(me, *f.change(tx, me))
            if l: msgs.append(f"{l}\n{datetime.fromtimestamp(x.get('blockTime') or now, w.CT).strftime('%I:%M %p').lstrip('0')} CT")
        st[me] = dict(seen=keep, since=since)
        if msgs or new:
            has = w.wallet_balance(me, w.SRF); hold = f'Holds {w.amt(has)} SRF now.' if has is not None else ''
            out += [f'👣 FOLLOWING {w.short(me)}\n{hold}'] if new else msgs[:-1] + [msgs[-1] + (f'\n{hold}' if hold else '')]
    ok = w.send(out, now) if out else True
    print(json.dumps(dict(wallets=len(WALLETS), unread=bad, messages=len(out), sent=ok)))
    if not ok: raise SystemExit(1)
    json.dump(st, open(SF, 'w'))


if __name__ == '__main__': main()

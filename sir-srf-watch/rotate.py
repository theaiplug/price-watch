#!/usr/bin/env python3
"""Rotation between FART and SRF: the same wallet sells one and buys the other within an hour. Public data, no key.

Trades of $5 or more from both main pools. A wallet that bought and sold similar sums of the same coin is a
back-and-forth wallet and does not count. Thresholds are starting points, not tested rules. Logs print counts only.
"""
import json, os, time
from datetime import datetime
import watch as w

SF = os.environ.get('ROTATE_FILE', os.path.join(w.HERE, 'rotate.json'))
FART, HOUR, KEEP = w.FART, 3600, 7200
SKIP = {'54bgtXFH6FfeYjffuXSaXsaUjCmohhZyfQYEMs4qikr2'}      # trades SRF back and forth all day


def trades(pool):
    d = w.http(f'https://api.geckoterminal.com/api/v2/networks/solana/pools/{pool}/trades?trade_volume_in_usd_greater_than=5')
    try: L = d['data']
    except (KeyError, TypeError): return None
    out = {}
    for x in L:
        a = x['attributes']; out[x['id']] = [datetime.fromisoformat(a['block_timestamp'].replace('Z', '+00:00')).timestamp(), a['tx_from_address'], a['kind'] == 'buy', float(a['volume_in_usd'] or 0)]
    return out


def crossed(A, B, now):
    """Wallets that bought B in the last hour and had sold A in the hour before that buy: {wallet: dollars moved}.
    Older trades do not count against them, back-and-forth wallets are left out."""
    out = {}
    for who in {x[1] for x in B if x[2] and x[0] >= now - HOUR} - SKIP:
        mine = lambda T, a, b, buy: sum(v for t, k, side, v in T if k == who and a <= t <= b and side == buy)
        times = [x[0] for x in B if x[1] == who and x[2] and x[0] >= now - HOUR]; a, b = min(times) - HOUR, max(times)
        sold, back = mine(A, a, b, False), mine(A, a, now, True); got, gone = mine(B, now - HOUR, now, True), mine(B, now - HOUR, now, False)
        if sold - back >= 10 and back < .5 * sold and got - gone >= 10 and gone < .5 * got: out[who] = min(sold - back, got - gone)
    return out


def net(T, now, span=HOUR):
    f = [x for x in T if x[0] >= now - span]; by = {}
    for _, who, b, v in f: by.setdefault(who, [0., 0.])[not b] += v
    return sum(b - s for b, s in by.values() if not (min(b, s) > 0 and abs(b - s) <= .35 * (b + s)))


def main():
    now = time.time()
    try: st = json.load(open(SF))
    except (OSError, ValueError): st = None
    first = st is None; st = st or dict(S={}, F={}, ratio=[], fired={})
    ms, mf = w.market(w.SRF), w.market(FART); ok = []
    for k, m in (('S', ms), ('F', mf)):
        t = trades(m['pool']) if m else None; ok.append(t is not None)
        if t: st[k].update(t)
        st[k] = {i: x for i, x in st[k].items() if x[0] >= now - KEEP}
    S, F = list(st['S'].values()), list(st['F'].values())
    inn, out = crossed(F, S, now), crossed(S, F, now); a, b = sum(inn.values()), sum(out.values())
    if ms and mf and ms['mc'] and mf['mc']: st['ratio'] = [x for x in st['ratio'] if x[0] >= now - 2 * HOUR] + [[now, mf['mc'] / ms['mc']]]
    R = st['ratio']; then = [x for x in R if x[0] <= now - .9 * HOUR]; msg = []
    span = min(HOUR, *(now - min((x[0] for x in T), default=now) for T in (S, F))); ns, nf = net(S, now, span), net(F, now, span)
    sign = lambda v: ('+' if v >= 0 else '-') + w.usd(abs(v))
    line = f"FART → SRF: {len(inn)} wallets, {w.usd(a)}\nSRF → FART: {len(out)} wallets, {w.usd(b)}\nOne-way money, last {span/60:.0f} min: SRF {sign(ns)}, FART {sign(nf)}"
    if R: line += f"\nFART is {R[-1][1]:.1f}x SRF" + (f" (was {then[-1][1]:.1f}x an hour ago)" if then else '')
    quiet = lambda k: now - st['fired'].get(k, 0) > HOUR
    if first and all(ok): msg = ['🔄 ROTATION WATCH IS ON (FART and SRF)\n' + line]
    elif all(ok):
        if (len(inn) >= 3 and a >= 75 or a >= 200) and a >= 2 * b and quiet('in'): st['fired']['in'] = now; msg = ['🔄🟢 MONEY MOVING FROM FART INTO SRF\n' + line]
        elif (len(out) >= 3 and b >= 75 or b >= 200) and b >= 2 * a and quiet('out'): st['fired']['out'] = now; msg = ['🔄🔴 MONEY MOVING FROM SRF INTO FART\n' + line]
    sent = w.send(msg, now) if msg else True
    print(json.dumps(dict(read=ok, srf=len(S), fart=len(F), into=len(inn), outof=len(out), messages=len(msg), sent=sent)))
    if not sent: raise SystemExit(1)
    if not first or all(ok): json.dump(st, open(SF, 'w'))


if __name__ == '__main__': main()

#!/usr/bin/env python3
"""FOMO app wallets in SRF: big single trades, and when they load up or sell off over an hour. Public data, no key.

FOMO pays the network fee for its users from one account (as listed by Bitquery, not confirmed by FOMO), so a trade
paid by that account is a FOMO user's. Trades of $5 or more. Thresholds are starting points. Logs print counts only.
"""
import json, os, time
from datetime import datetime
import watch as w

SF = os.environ.get('FOMO_FILE', os.path.join(w.HERE, 'fomo.json'))
PAYER, HOUR, BIG, READS = 'AgmLJBMDCqWynYnQiPCuj9ewsNNsBJXyzoUhD9LJzN51', 3600, 75, 60
when = lambda t: datetime.fromtimestamp(t, w.CT).strftime('%I:%M %p').lstrip('0')


def user(tx, pools):
    """(wallet, SRF change) of the FOMO user in this trade, or None when FOMO did not pay for it."""
    k = tx['transaction']['message']['accountKeys'][0]
    if (k['pubkey'] if isinstance(k, dict) else k) != PAYER: return None
    d = {}
    for side, sign in (('preTokenBalances', -1), ('postTokenBalances', 1)):
        for b in tx['meta'].get(side) or []:
            if b['mint'] == w.SRF and b.get('owner') not in pools: d[b.get('owner')] = d.get(b.get('owner'), 0) + sign * float(b['uiTokenAmount'].get('uiAmountString') or 0)
    return max(d.items(), key=lambda i: abs(i[1])) if d else None


def hour(E, now):
    """Last hour by wallet, net: ({buyer: dollars}, {seller: dollars})."""
    net = {}
    for t, who, usd, n in E:
        if t >= now - HOUR: net[who] = net.get(who, 0) + usd
    return {k: v for k, v in net.items() if v >= 5}, {k: -v for k, v in net.items() if v <= -5}


def summary(E, now, span=60):
    b, s = hour(E, now); x = max(s, key=s.get) if s else None
    return f"Last {span:.0f} min, net: {len(b)} wallets bought {w.usd(sum(b.values()))}, {len(s)} sold {w.usd(sum(s.values()))}" + (f"\nBiggest seller: {w.short(x)}, {w.usd(s[x])}" if x else '')


def check(st, now):
    b, s = hour(st['E'], now); B, S = sum(b.values()), sum(s.values()); out = []
    quiet = lambda k: now - st['fired'].get(k, 0) > HOUR
    if len(b) >= 4 and B >= 100 and B >= 2 * S and quiet('in'): st['fired']['in'] = now; out.append('📱🟢 FOMO WALLETS LOADING UP ON SRF\n' + summary(st['E'], now))
    if len(s) >= 4 and S >= 100 and S >= 2 * B and quiet('out'): st['fired']['out'] = now; out.append('📱🔴 FOMO WALLETS SELLING SRF\n' + summary(st['E'], now))
    return out


def main():
    now = time.time()
    try: st = json.load(open(SF))
    except (OSError, ValueError): st = None
    first = st is None; st = st or dict(seen={}, E=[], fired={})
    m = w.market(w.SRF); d = w.http(f"https://api.geckoterminal.com/api/v2/networks/solana/pools/{m['pool']}/trades?trade_volume_in_usd_greater_than=5") if m else None
    if not d or 'data' not in d: print('{"read": false}'); return
    T = {}
    for x in d['data']:
        a = x['attributes']; t = datetime.fromisoformat(a['block_timestamp'].replace('Z', '+00:00')).timestamp()
        if t >= now - HOUR and a['tx_hash'] not in st['seen']: y = T.setdefault(a['tx_hash'], [t, 0.]); y[1] += float(a['volume_in_usd'] or 0)
    msg, left = [], 0
    for h, (t, usd) in sorted(T.items(), key=lambda i: -i[1][0])[:READS]:
        tx = w.rpc('getTransaction', [h, {'encoding': 'jsonParsed', 'maxSupportedTransactionVersion': 1}])
        if not tx: left += 1; continue                         # read again next time
        st['seen'][h] = t; u = user(tx, m['pools'])
        if not u or abs(u[1]) < 1: continue
        st['E'].append([t, u[0], usd if u[1] > 0 else -usd, u[1]])
        if usd >= BIG and not first:
            has = w.wallet_balance(u[0], w.SRF)
            msg.append(f"📱{'🟢 BIG FOMO BUY' if u[1] > 0 else '🔴 BIG FOMO SELL'}\n{w.short(u[0])} {'bought' if u[1] > 0 else 'sold'} {w.amt(abs(u[1]))} SRF for {w.usd(usd)} at {when(t)}." + (f" Has {w.amt(has)} now." if has is not None else ''))
    st['seen'] = {h: t for h, t in st['seen'].items() if t >= now - 2 * HOUR}; st['E'] = sorted(e for e in st['E'] if e[0] >= now - 2 * HOUR)
    if first: msg = ['📱 FOMO WALLET ALERTS ARE ON\n' + summary(st['E'], now, min(60, (now - min(st['seen'].values(), default=now)) / 60))]
    else: msg += check(st, now)
    sent = w.send(msg, now) if msg else True
    print(json.dumps(dict(read=True, trades=len(T), unread=left, fomo=len(st['E']), messages=len(msg), sent=sent)))
    if not sent: raise SystemExit(1)
    json.dump(st, open(SF, 'w'))


if __name__ == '__main__': main()

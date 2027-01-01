#!/usr/bin/env python3
"""SIR + SRF watcher: Telegram alerts only. It holds no wallet key and cannot trade. Free, public data only.

Alerts
  - MOVE             market cap is 25% (SIR) / 35% (SRF) away from the last price card
  - LINE             SRF's market cap crosses one of LINES; the same line stays quiet until the price is 5% back
  - BIG HOLDER OUT   a top-20 holder's balance falls 20%+ and by 0.25% / 0.5%+ of the supply
  - WATCHED WALLET   a named SRF wallet or the token lock changes
  - UNLOCK           3 days, 1 day and 1 hour before the lock ends, and when it ends
  - LAUNCHES SLOWING fewer than half the launches in the last 3 hours than in the same 3 hours a day earlier
  - ENGINE FADING    faucet or SAM (the two coins that pay SIR holders most) trades at under half its daily pace
  - ONE-WAY FLOW     SRF buyers or sellers, without the back-and-forth wallets, move 8%+ of the pool
Cards: morning and evening (8 AM / 8 PM Central).
The thresholds are starting points, not tested rules. Logs are public: print counts only, never message text.
DRY_RUN=1 prints the messages instead of sending them (for local use).
"""
import json, os, time, urllib.parse, urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
SF = os.environ.get('STATE_FILE', os.path.join(HERE, 'state.json'))
CT = ZoneInfo('America/Chicago')
SIR, SRF = '9D1vMKCHxfQBju7bqTCMuYQTetGdkRZT4NZ3buHUpump', 'CvtYdhk24Wt33Mq6AB2ZiwP3GFvE388o9nv8ETFWxdz2'
COIN = {'SIR': dict(mint=SIR, move=.25, min_pct=.25), 'SRF': dict(mint=SRF, move=.35, min_pct=.5)}
LINES = {'SRF': tuple(float(x) for x in os.environ.get('SRF_LINES', '').split())}  # market caps, e.g. "10000 20000"; none set = no line alerts
ENGINE = {'faucet': '6Hk8DBCo4XBVBVQSCcLEDZfTqU6bRdP6GxL5pVtVpump', 'SAM': 'EsFhxXxbuvWbNUVbhmdXkCfVXV9n69ULfrHVBmiPCMmE'}
WALLETS = {'7XTcGUHf8vYp7MtRVVHrkBzbKxvnFjnjtwB6jpecsLGz': 'the dev wallet',
           '54bgtXFH6FfeYjffuXSaXsaUjCmohhZyfQYEMs4qikr2': 'the wallet that funded the dev'}
LOCK, UNLOCK = 'CAtpUFmj9LcgBhNXFcaJgM3L5W7L7FpDnTUXVRGcyHcG', 1799366400  # Jan 8 2027 00:00 UTC
STABLE = ('EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v', 'Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB')
RPCS = ['https://api.mainnet-beta.solana.com', 'https://solana-rpc.publicnode.com']
T0 = time.time()


def http(url, body=None, tries=3):
    for i in range(tries):
        if time.time() - T0 > 150: return None
        try:
            r = urllib.request.Request(url, json.dumps(body).encode() if body else None,
                                       {'User-Agent': 'price-watch/1.0', 'Accept': 'application/json', 'Content-Type': 'application/json'})
            with urllib.request.urlopen(r, timeout=20) as x: return json.loads(x.read())
        except Exception: time.sleep(1.5 * (i + 1))
    return None


def rpc(method, params):
    for i in range(6):
        d = http(RPCS[i % 2], dict(jsonrpc='2.0', id=1, method=method, params=params), 1)
        if d and 'result' in d: return d['result']
    return None


usd = lambda x: f'${x/1e6:.2f}M' if abs(x) >= 1e6 else f'${x/1e3:.1f}K' if abs(x) >= 1e3 else f'${x:.0f}'
amt = lambda x: f'{x/1e6:.1f}M' if abs(x) >= 1e6 else f'{x/1e3:.0f}K' if abs(x) >= 1e3 else f'{x:.0f}'
short = lambda a: f'{a[:4]}…{a[-4:]}'


def market(mint):
    """Main pool (most liquidity) plus every pool's address."""
    d = http(f'https://api.dexscreener.com/latest/dex/tokens/{mint}')
    ps = [p for p in (d or {}).get('pairs') or [] if p['baseToken']['address'] == mint]
    if not ps: return None
    m = max(ps, key=lambda p: (p.get('liquidity') or {}).get('usd') or 0)
    v = m.get('volume') or {}
    return dict(px=float(m['priceUsd']), mc=m.get('marketCap') or 0, liq=(m.get('liquidity') or {}).get('usd') or 0, pool=m['pairAddress'],
                v6=v.get('h6') or 0, v24=v.get('h24') or 0, age=time.time() - (m.get('pairCreatedAt') or 0) / 1000,
                h24=(m.get('priceChange') or {}).get('h24'), pools=[p['pairAddress'] for p in ps])


def holders(mint, pools):
    """Top holders as {token account: owner}, without pools and the lock. None when not read."""
    d = http(f'https://api.rugcheck.xyz/v1/tokens/{mint}/report')
    if not d or not d.get('topHolders'): return None
    skip = set(pools) | set(d.get('knownAccounts') or {}) | {LOCK} | set(WALLETS)
    return {h['address']: h['owner'] for h in d['topHolders'] if h['owner'] not in skip}


def balances(accounts):
    """{account: coins}. An account missing on chain counts as 0; a failed read returns None."""
    out = {}
    for i in range(0, len(accounts), 100):
        part = accounts[i:i + 100]
        r = rpc('getMultipleAccounts', [part, {'encoding': 'jsonParsed'}])
        if not r or len(r.get('value') or []) != len(part): return None
        for a, v in zip(part, r['value']):
            try: out[a] = float(v['data']['parsed']['info']['tokenAmount']['uiAmount'] or 0) if v else 0.0
            except (KeyError, TypeError): return None
    return out


def wallet_balance(owner, mint):
    r = rpc('getTokenAccountsByOwner', [owner, {'mint': mint}, {'encoding': 'jsonParsed'}])
    return None if r is None else sum(float(x['account']['data']['parsed']['info']['tokenAmount']['uiAmount'] or 0) for x in r['value'])


def went(account, owner, mint, pools, since):
    """Where a holder's coins went since a time: {'sold': n, 'usd': n, 'to': {owner: n}, 'bought': n}. None when it could not be read in full."""
    sigs = rpc('getSignaturesForAddress', [account, {'limit': 60}])
    if sigs is None: return None
    sigs = [x for x in sigs if not x.get('err') and (x.get('blockTime') or 0) >= since]
    if len(sigs) > 25: return None
    out = dict(sold=0., usd=0., to={}, bought=0.)
    for x in sigs:
        t = rpc('getTransaction', [x['signature'], {'encoding': 'jsonParsed', 'maxSupportedTransactionVersion': 1}])
        if not t: return None
        add(out, t['meta'], owner, mint, pools)
    return out


def add(out, meta, owner, mint, pools):
    d, cash = {}, 0.
    for side, sign in (('preTokenBalances', -1), ('postTokenBalances', 1)):
        for b in meta.get(side) or []:
            v = sign * float(b['uiTokenAmount'].get('uiAmountString') or 0)
            if b['mint'] == mint: d[b.get('owner')] = d.get(b.get('owner'), 0) + v
            elif b.get('owner') == owner and b['mint'] in STABLE: cash += v
    mine = d.pop(owner, 0)
    if mine > 0: out['bought'] += mine; return
    got = {k: v for k, v in d.items() if v > 0}; pool = sum(v for k, v in got.items() if k in pools)
    if pool > 0 or cash > 0: out['sold'] -= mine; out['usd'] += max(cash, 0)
    else:
        for k, v in got.items(): out['to'][k] = out['to'].get(k, 0) + v


def story(x, px):
    """Plain words for went()."""
    if not x or not (x['sold'] or x['to']): return None
    L = []
    if x['sold']: L.append(f"Sold {amt(x['sold'])}" + (f" for {usd(x['usd'])}" if x['usd'] >= 1 else f" (about {usd(x['sold']*px)})"))
    if x['to']: k = max(x['to'], key=x['to'].get); L.append(f"Sent {amt(sum(x['to'].values()))} to " + (f"{len(x['to'])} wallets, most to " if len(x['to']) > 1 else 'wallet ') + short(k) + ', not a sale')
    if x['bought'] >= .05 * (x['sold'] + sum(x['to'].values())): L.append(f"Bought {amt(x['bought'])} back")
    return '. '.join(L) + '.'


def flow(pool):
    """Last 300 SRF trades split into back-and-forth wallets (bought and sold similar sums) and one-way ones."""
    d = http(f'https://api.geckoterminal.com/api/v2/networks/solana/pools/{pool}/trades')
    return split(d['data']) if d and d.get('data') else None


def split(trades):
    w, ts = {}, []
    for x in trades:
        a = x['attributes']; b = w.setdefault(a['tx_from_address'], [0., 0.])
        b[a['kind'] != 'buy'] += float(a['volume_in_usd'] or 0); ts.append(a['block_timestamp'])
    tot = sum(map(sum, w.values())) or 1
    churn = {k for k, (b, s) in w.items() if min(b, s) > 0 and abs(b - s) <= .35 * (b + s)}
    one = [v for k, v in w.items() if k not in churn]
    t = lambda s: datetime.fromisoformat(s.replace('Z', '+00:00')).timestamp()
    return dict(churn=sum(sum(w[k]) for k in churn) / tot, buy=sum(b for b, _ in one), sell=sum(s for _, s in one),
                buyers=sum(b > s for b, s in one), mins=(t(max(ts)) - t(min(ts))) / 60, last=t(max(ts)))


def pad():
    d = http('https://sir.computer/api/coins')
    if not d or not d.get('L'): return None
    L = [x for x in d['L'] if x[1] != 'campaign']; now = d['now'] / 1000
    n = lambda a, b: sum(now - a <= x[6] / 1000 < now - b for x in L)
    s = [x for x in L if x[2] == SRF]
    rank = sorted(L, key=lambda x: -(x[11] or 0))
    return dict(coins=len(L), l3=n(10800, 0), p3=n(97200, 86400), l24=n(86400, 0), infected=s[0][13] if s else None,
                rank=next((i + 1 for i, x in enumerate(rank) if x[2] == SRF), None), awake=bool(s and s[0][7] == 'awake'))


def check(st, now, M, P, F, B, W, tops, why=lambda *a: None):
    """All alert rules. Changes st, returns the lines to send. why(coin, account or None, owner) says in words where coins went, or None."""
    al, ref, fired = [], st.setdefault('ref', {}), st.setdefault('fired', {})
    def once(key, on, hours):   # fires when a condition starts, then not again for `hours`
        if on and now - fired.get(key, 0) > hours * 3600: fired[key] = now; return True
    for n, c in COIN.items():
        m = M.get(n)
        if not m or not m['mc']: continue
        r = ref.setdefault(n, m['mc']); ch = m['mc'] / r - 1
        if abs(ch) >= c['move']:
            al.append(f"{'🚀' if ch > 0 else '🔻'} {n} {'UP' if ch > 0 else 'DOWN'} {abs(ch)*100:.0f}%\n{usd(r)} → {usd(m['mc'])} market cap"); ref[n] = m['mc']
        for x in LINES.get(n, ()):   # side +1 above, -1 below; changes back only once 5% past the line
            side, k = st.setdefault('side', {}), f'{n}{x:.0f}'
            if k not in side: side[k] = 1 if m['mc'] >= x else -1; continue
            up, down = m['mc'] >= x * (1.05 if side.get(k + 'hit') else 1), m['mc'] <= x * (.95 if side.get(k + 'hit') else 1)
            if (side[k] < 0 and up) or (side[k] > 0 and down):
                side[k] *= -1; side[k + 'hit'] = 1
                al.append(f"🎯 {n} {'ABOVE' if side[k] > 0 else 'BELOW'} {usd(x).replace('.0K', 'K')}\n{usd(m['mc'])} market cap now")
        old, sup = st.setdefault('top', {}).setdefault(n, {}), m['mc'] / m['px']
        for a, owner in tops.get(n, {}).items():
            if B is None or a not in B: continue
            was, is_ = old.get(a), B[a]
            if was is None or is_ > was: old[a] = is_; continue
            cut = was - is_
            if was and cut / was >= .2 and cut / sup * 100 >= c['min_pct']:
                old[a] = is_
                al.append(f"🐋 {n} BIG HOLDER {'OUT' if is_ < .02 * was else 'CUT'}\n{short(owner)}: {why(n, a, owner) or 'down ' + amt(cut) + ', and I could not read yet whether it was sold or sent.'} That is {cut/sup*100:.1f}% of supply. Has {amt(is_)} left.")
        for a in [a for a in old if a not in tops.get(n, {})]: old.pop(a)
    wb = st.setdefault('wallets', {})
    for w, bal in W.items():
        was = wb.get(w)
        if bal is None: continue
        if was is None: wb[w] = bal; continue
        d = bal - was
        if abs(d) >= 1e6:
            wb[w] = bal; px = (M.get('SRF') or {}).get('px') or 0
            name = 'The locked tokens' if w == LOCK else f'{WALLETS[w]} ({short(w)})'.replace('the ', 'The ', 1)
            said = why('SRF', None, w) if d < 0 and w != LOCK else None
            act = 'came out of the lock' if w == LOCK else ('went out, not read yet whether sold or sent' if d < 0 else 'came in')
            al.append(f"👀 SRF WATCHED WALLET\n{name}: {said or f'{amt(abs(d))} SRF {act} (about {usd(abs(d)*px)}).'} Now holds {amt(bal)}.")
    left = UNLOCK - now
    for h, txt in ((72, '3 days'), (24, '1 day'), (1, '1 hour')):
        if (h - (48 if h == 72 else 23 if h == 24 else 1)) * 3600 < left <= h * 3600 and not fired.get(f'unlock{h}'):
            fired[f'unlock{h}'] = now; al.append(f'⏰ SRF UNLOCK IN {txt.upper()} OR LESS\n35.9M SRF (3.7%) unlocks Thu Jan 7, 6:00 PM CT and goes back to the dev.')
    if left <= 0 and not fired.get('unlock0'):
        fired['unlock0'] = now; al.append('🔓 SRF LOCK HAS ENDED\n35.9M SRF (3.7%) can now be moved by the dev. A move will show here.')
    if P and once('launches', P['p3'] >= 15 and P['l3'] < .5 * P['p3'], 12):
        al.append(f"🐢 SIR LAUNCHES SLOWING\n{P['l3']} coins in the last 3 hours, {P['p3']} in the same hours yesterday. Launches feed SIR holder rewards.")
    for n in ENGINE:
        m = M.get(n)
        if m and once('engine' + n, m['age'] > 86400 and m['v24'] > 20000 and m['v6'] < .125 * m['v24'], 24):
            al.append(f"🪫 {n} VOLUME FADING\n{usd(m['v6'])} in 6 hours against {usd(m['v24'])} in 24. It is one of the two coins that pay SIR holders most.")
    s = M.get('SRF')
    if F and s and s['liq'] and now - F['last'] < 1800:
        net = F['buy'] - F['sell']
        if once('flow+' if net > 0 else 'flow-', abs(net) >= .08 * s['liq'] and abs(net) >= 400, 2):
            al.append(f"{'🟢 SRF REAL BUYING' if net > 0 else '🔴 SRF REAL SELLING'}\nNet {usd(abs(net))} {'in' if net > 0 else 'out'} over {F['mins']:.0f} minutes, back-and-forth wallets left out.")
    return al


def card(now, M, P, F, W):
    L = []
    for n in COIN:
        m = M.get(n)
        if m: L.append(f"{n}  {usd(m['mc'])}" + (f"  ({m['h24']:+.0f}% in 24h)" if m['h24'] is not None else '') + f"\nvolume {usd(m['v24'])} · pool {usd(m['liq'])}")
        else: L.append(f'{n}: price not read this time')
    if F: L.append(f"SRF trades, last {F['mins']:.0f} min\none-way buys {usd(F['buy'])} · one-way sells {usd(F['sell'])}\nback-and-forth: {F['churn']*100:.0f}% of volume")
    if P: L.append(f"SIR launchpad\n{P['l24']} launches in 24h, {P['l3']} in the last 3h" + (f"\nSRF is #{P['rank']} of {P['coins']}, {P['infected']:,} wallets infected" if P['rank'] and P['infected'] is not None else ''))
    x = [f"{WALLETS[w].replace('the ', '', 1)} {amt(b)}" for w, b in W.items() if w in WALLETS and b is not None]
    if now < UNLOCK: x.append(f'unlock in {(UNLOCK-now)/86400:.1f} days')
    if x: L.append('SRF watched: ' + ' · '.join(x))
    return L


def send(blocks, now):
    d = datetime.fromtimestamp(now, CT)
    text = '\n\n'.join([f"SIR + SRF · {d.strftime('%a %b')} {d.day}, {d.strftime('%I:%M %p').lstrip('0')} CT"] + blocks)
    if os.environ.get('DRY_RUN'): print(text); return True
    tok, chat = os.environ.get('TELEGRAM_BOT_TOKEN'), os.environ.get('TELEGRAM_CHAT_ID')
    if not tok or not chat: print('Telegram secrets missing'); return False
    body = urllib.parse.urlencode(dict(chat_id=chat, text=text[:4000], disable_web_page_preview='true')).encode()
    for i in range(3):
        try: urllib.request.urlopen(f'https://api.telegram.org/bot{tok}/sendMessage', body, timeout=20).read(); return True
        except Exception: time.sleep(3)
    print('Telegram send failed'); return False


def main():
    try: st = json.load(open(SF))
    except (OSError, ValueError): st = {}
    first, now = not st, time.time()
    M = {n: market(m) for n, m in [*((n, c['mint']) for n, c in COIN.items()), *ENGINE.items()]}
    if first or now - st.get('tops_at', 0) > 6 * 3600:
        new = {n: holders(c['mint'], M[n]['pools']) for n, c in COIN.items() if M.get(n)}
        st.setdefault('tops', {}).update({n: v for n, v in new.items() if v})
        if all(new.get(n) for n in COIN): st['tops_at'] = now
    tops = st.get('tops', {})
    B = balances([a for t in tops.values() for a in t] + [LOCK])
    W = {w: wallet_balance(w, SRF) for w in WALLETS}
    W[LOCK] = B.get(LOCK) if B else None
    P, F = pad(), flow(M['SRF']['pool']) if M.get('SRF') else None
    since = st.get('ran', now - 900) - 120
    def why(n, account, owner):
        m = M.get(n)
        if not account:
            r = rpc('getTokenAccountsByOwner', [owner, {'mint': COIN[n]['mint']}, {'encoding': 'jsonParsed'}]); account = r['value'][0]['pubkey'] if r and r['value'] else None
        return story(went(account, owner, COIN[n]['mint'], m['pools'], since), m['px']) if account and m else None
    al = check(st, now, M, P, F, B, W, tops, why); st['ran'] = now
    d = datetime.fromtimestamp(now, CT); slot = f"{d.date()}-{'am' if d.hour < 20 else 'pm'}" if d.hour >= 8 else None
    due = first or os.environ.get('SEND_TEST') == '1' or (slot and slot != st.get('slot'))
    blocks = al + (card(now, M, P, F, W) if due else [])
    ok = send(blocks, now) if blocks else True
    print(json.dumps(dict(alerts=len(al), card=bool(due), sent=ok, markets=sum(map(bool, M.values())), top=len(B or {}), wallets=sum(v is not None for v in W.values()),
                          pad=bool(P), flow=bool(F), secs=round(time.time() - T0))))
    if not ok: raise SystemExit(1)   # state is not saved, so the next run tries again
    if slot and due: st['slot'] = slot
    json.dump(st, open(SF, 'w'))


if __name__ == '__main__': main()

#!/usr/bin/env python3
"""SRF team moves: Telegram alerts when something is paid for, started or changed. Public data only, no key.

DexScreener payments (profile, ads, takeover), boosts (SRF and its rival FART), SRF's DexScreener links and pictures,
and SIR campaigns for SRF with the words they were given. The first run only sends where things stand.
Logs are public: counts only.
"""
import json, os, re, time
from datetime import datetime
import watch as w

SF = os.environ.get('MOVES_FILE', os.path.join(w.HERE, 'moves.json'))
COINS = {'SRF': w.SRF, 'FART': 'EHUK2zbKeDSX3L5nJdHrRUx6Lm6Ruf2kH2mmd1azCMQe'}
KIND = {'tokenProfile': 'DEX PAID (profile)', 'tokenAd': 'DEX AD', 'communityTakeover': 'COMMUNITY TAKEOVER', 'trendingBarAd': 'TRENDING BAR AD'}
when = lambda ts: datetime.fromtimestamp(ts, w.CT).strftime('%a %I:%M %p').replace(' 0', ' ')
tidy = lambda s: re.sub(r'\b[1-9A-HJ-NP-Za-km-z]{30,50}\b', lambda m: w.short(m[0]), re.sub(r'https?://\S+', '[link]', ' '.join(str(s or '').split())))[:160]


def read():
    """What is known now. A part that could not be read is None, so it never looks like a change."""
    now = dict(pay={}, boost={}, active={}, info=None, camp=None)
    for n, m in COINS.items():
        o = w.http(f'https://api.dexscreener.com/orders/v1/solana/{m}')
        ok = isinstance(o, dict) and isinstance(o.get('orders'), list)
        now['pay'][n] = {f"{x['type']}{x['paymentTimestamp']}": [x['type'], x['status'], x['paymentTimestamp'] / 1000] for x in o['orders']} if ok else None
        now['boost'][n] = {x['id']: [x['amount'], x['paymentTimestamp'] / 1000] for x in o.get('boosts') or []} if ok else None
        d = w.http(f'https://api.dexscreener.com/latest/dex/tokens/{m}')
        ps = [p for p in (d or {}).get('pairs') or [] if p['baseToken']['address'] == m]
        if not ps: continue
        p = max(ps, key=lambda p: (p.get('liquidity') or {}).get('usd') or 0); i = p.get('info') or {}
        now['active'][n] = (p.get('boosts') or {}).get('active') or 0
        if n == 'SRF' and i: now['info'] = dict(picture=(i.get('imageUrl') or '').split('?')[0], banner=(i.get('header') or '').split('?')[0],
                                                links=sorted(x['url'] for x in (i.get('websites') or []) + (i.get('socials') or [])))
    d = w.http('https://sir.computer/api/coins')
    if d and d.get('L'): now['camp'] = {x[0]: [x[5] or '', x[7], x[8] or 0, x[13] or 0, x[6] / 1000] for x in d['L'] if x[1] == 'campaign' and x[2] == w.SRF}
    return now


def compare(old, new):
    out = []
    for n in COINS:
        a, b = old['pay'].get(n), new['pay'].get(n)
        if a is not None and b is not None:
            for k, (t, s, ts) in b.items():
                name = KIND.get(t, t)
                if k not in a: out.append(f"💳 {n} {name}\nPaid {when(ts)}, {s}.")
                elif a[k][1] != s: out.append(f"💳 {n} {name}\nNow {s} (was {a[k][1]}).")
        a, b = old['boost'].get(n), new['boost'].get(n); act = new['active'].get(n)
        if a is not None and b is not None:
            for k, (x, ts) in b.items():
                if k not in a: out.append(f"⚡ {n} BOOSTED +{x}\nPaid {when(ts)}." + (f' {act} active now.' if act is not None else ''))
        was = old['active'].get(n)
        if was and act == 0: out.append(f"🪫 {n} BOOSTS RAN OUT\nIt had {was} active.")
    a, b = old['info'], new['info']
    if a and b:
        ch = [x for x in ('picture', 'banner') if a[x] != b[x]]
        add, gone = [x for x in b['links'] if x not in a['links']], [x for x in a['links'] if x not in b['links']]
        if ch or add or gone: out.append('🖼️ SRF DEXSCREENER PAGE CHANGED\n' + '\n'.join([f'New {x}' for x in ch] + [f'Added {x}' for x in add] + [f'Removed {x}' for x in gone]))
    a, b = old['camp'], new['camp']
    if a is not None and b is not None:
        for k, (who, state, goal, got, ts) in b.items():
            if k not in a: out.append(f"📣 SRF CAMPAIGN STARTED\n“{tidy(who)}”\nGoal {goal:,} wallets, started {when(ts)}.")
            elif a[k][1] != 'done' and state == 'done': out.append(f"✅ SRF CAMPAIGN DONE\n“{tidy(who)}”\nReached {got:,} wallets.")
    return out


def standing(s):
    L = []
    for n in COINS:
        p, b = s['pay'].get(n), s['boost'].get(n)
        if p is not None: L.append(f"{n}: " + (', '.join(f"{KIND.get(t, t)} {when(ts)}" for t, _, ts in p.values()) or 'nothing paid on DexScreener') + f" · boosts active {s['active'].get(n, '?')}")
    if s['camp'] is not None:
        on = [c for c in s['camp'].values() if c[1] != 'done']; L.append(f"SRF campaigns: {len(s['camp'])} so far, {len(on)} running")
    return '\n'.join(L)


def merge(old, new):   # keep the last good reading of each part that failed this time
    for k in ('pay', 'boost', 'active'): new[k] = {n: new[k].get(n) if new[k].get(n) is not None else old[k].get(n) for n in COINS}
    for k in ('info', 'camp'): new[k] = new[k] if new[k] is not None else old[k]
    return new


def main():
    try: old = json.load(open(SF))
    except (OSError, ValueError): old = None
    new, now = read(), time.time()
    out = compare(old, new) if old else ['👀 TEAM MOVES ALERTS ARE ON\n' + standing(new)]
    ok = w.send(out, now) if out else True
    print(json.dumps(dict(messages=len(out), pay=sum(v is not None for v in new['pay'].values()), info=bool(new['info']), campaigns=new['camp'] is not None, sent=ok)))
    if not ok: raise SystemExit(1)
    json.dump(merge(old, new) if old else new, open(SF, 'w'))


if __name__ == '__main__': main()

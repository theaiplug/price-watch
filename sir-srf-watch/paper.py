#!/usr/bin/env python3
"""SRF practice bot: pretend money only. It holds no wallet key and cannot trade.

It plays resting orders against real one-minute candles and sends each pretend fill and a score to Telegram.
Strict on purpose: a candle must trade 1% through an order to fill it, each side costs 2.5%, and an order that a fill
creates can only fill from the next candle on. Market caps use the 1 billion supply. Logs are public: counts only.
"""
import json, os, time
from datetime import datetime
import watch as w

SF = os.environ.get('PAPER_FILE', os.path.join(w.HERE, 'paper.json'))
SUPPLY, START, COST, THROUGH = 1e9, 1e6, .025, .01
LOTS = [dict(sell=43e3, part=.20, buys=(31e3, 26e3)), dict(sell=55e3, part=.15, buys=(40e3,)), dict(sell=75e3, part=.15, buys=(52e3,))]
REUSE = .85                     # part of each sale that goes into its buy-backs, the rest stays cash
CRASH = (31e3, 26e3, 900)       # from above the first to under the second in this many seconds: cancel the open buys
FLOOR = (18.5e3, 1800)          # under this for so long: no more buying
END = 1799280000                # Jan 6 2027, 6:00 PM CT, a day before the lock ends
k = lambda x: f'${x/1e3:.0f}K'


def new(now): return dict(last=now, start=now, coins=START, cash=0., lots=[dict(open=None, sold=0., back=0.) for _ in LOTS], trips=0, sales=0, high=[], low=None, nobuy=False, done=False)


def value(st, mc): return st['coins'] * mc / SUPPLY + st['cash']


def cancel(st):
    n = sum(len(l['open']) for l in st['lots'] if l['open'])
    for l in st['lots']:
        if l['open'] is not None: l['open'] = []     # the lot stays sold: its cash is kept
    return n


def step(st, c):
    """One finished candle (time, high cap, low cap, close cap). Returns the lines to send."""
    t, hi, lo, cl = c; out = []
    if t >= END:
        st['done'] = True; cancel(st); return ['🏁 PRACTICE BOT FINISHED\nIt stops a day before the unlock.\n' + score(st, cl)]
    for lot, l in zip(LOTS, st['lots']):
        if l['open'] is None:
            if hi >= lot['sell'] * (1 + THROUGH) and not st['nobuy']:
                n = START * lot['part']; got = n * lot['sell'] / SUPPLY * (1 - COST)
                st['coins'] -= n; st['cash'] += got; st['sales'] += 1
                l.update(open=[[b, got * REUSE / len(lot['buys'])] for b in lot['buys']], sold=n, back=0.)
                out.append(f"🟠 PRACTICE SELL at {k(lot['sell'])}\n{w.amt(n)} SRF for ${got:.2f}. Buy back at {' and '.join(k(b) for b in lot['buys'])}.")
            continue
        for o in [o for o in l['open'] if lo <= o[0] * (1 - THROUGH)]:
            n = o[1] * (1 - COST) / (o[0] / SUPPLY)
            l['open'].remove(o); st['coins'] += n; st['cash'] -= o[1]; l['back'] += n
            out.append(f"🟢 PRACTICE BUY at {k(o[0])}\n{w.amt(n)} SRF for ${o[1]:.2f}.")
            if not l['open']:
                st['trips'] += 1; out[-1] += f"\nRound trip done: sold {w.amt(l['sold'])}, got back {w.amt(l['back'])}."; l['open'] = None
    st['high'] = [h for h in st['high'] if h[0] > t - CRASH[2]] + [[t, hi]]
    if lo < CRASH[1] and max(h[1] for h in st['high']) > CRASH[0] and cancel(st):
        out.append(f"⛔ PRACTICE BOT: fell from above {k(CRASH[0])} to under {k(CRASH[1])} within 15 minutes, open buys canceled.")
    st['low'] = (st['low'] or t) if cl < FLOOR[0] else None
    if st['low'] and t - st['low'] >= FLOOR[1] and not st['nobuy']:
        st['nobuy'] = True; cancel(st); out.append('⛔ PRACTICE BOT: under $18.5K for 30 minutes. It stops trading and keeps what it has.')
    return out


def score(st, mc):
    v, h = value(st, mc), START * mc / SUPPLY; stuck = sum(l['open'] is not None for l in st['lots'])
    return (f"Score: {st['coins']:,.0f} SRF + ${st['cash']:.2f}, worth ${v:.2f}\nJust holding 1,000,000 SRF: ${h:.2f} ({(v/h-1)*100:+.1f}% against holding)\n"
            f"Round trips done: {st['trips']} · sold and still waiting to buy back: {stuck}")


def candles(pool, last, now):
    d = w.http(f'https://api.geckoterminal.com/api/v2/networks/solana/pools/{pool}/ohlcv/minute?aggregate=1&limit=1000&currency=usd')
    try: L = d['data']['attributes']['ohlcv_list']
    except (KeyError, TypeError): return None
    return sorted((t, h * SUPPLY, l * SUPPLY, c * SUPPLY) for t, _, h, l, c, _ in L if last < t <= now - 90)


def main():
    now = time.time()
    try: st = json.load(open(SF))
    except (OSError, ValueError): st = None
    if st and st['done']: print('{"done": true}'); return
    m = w.market(w.SRF); first = st is None; out = []
    if first:
        st = new(now)
        out = ['🧪 PRACTICE BOT IS ON (pretend money, no wallet)\nStarts with 1,000,000 SRF.\n' + '\n'.join(f"Sell {l['part']*100:.0f}% at {k(l['sell'])}, buy back at {' and '.join(k(b) for b in l['buys'])}" for l in LOTS)]
    C = candles(m['pool'], st['last'], now) if m and not first else []
    for c in C or []:
        if not st['done']: out += step(st, c)
        st['last'] = c[0]
    d = datetime.fromtimestamp(now, w.CT); day = str(d.date())
    if m and out and not first and not st['done']: out.append(score(st, m['mc']))
    elif m and not st['done'] and not first and d.hour >= 8 and st.get('day') != day: out.append('🧪 PRACTICE BOT, daily\n' + score(st, m['mc']))
    ok = w.send(out, now) if out else True
    print(json.dumps(dict(market=bool(m), candles=None if C is None else len(C), messages=len(out), sent=ok)))
    if not ok: raise SystemExit(1)   # state is not saved, so the next run plays the same candles again
    if out or first: st['day'] = day
    json.dump(st, open(SF, 'w'))


if __name__ == '__main__': main()

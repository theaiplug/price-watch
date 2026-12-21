#!/usr/bin/env python3
"""5-minute JOB + CHUMP price watcher that sends Telegram alerts. Free data only (GeckoTerminal, DexScreener).

Alerts:
  - SELL LEVEL n HIT      a ladder sell price is reached (once per level)
  - MARKET CAP LEVEL      a market-cap line is crossed upward (once; re-arms 25% below)
  - REBALANCE             JOB's share of the JOB+CHUMP value leaves its band
  - JOB PUMP MODE ON      JOB closes >20% above its prior-7-day high (days 8..1 back)
  - JOB VOLUME FADING     pump mode only, market cap >= $4M: a run >= +40% from its low whose last-2h
                          volume falls under 60% of the run's peak hourly volume (5-minute candles, rolling hour)
  - JOB PUSH BATCH / TEAM SELLING METER  new wallets buying only; count of listed team wallets selling
  - JOB BOTS SELLING/BUYING  a watched wallet group (WATCH_CONFIG "bots") net-sells or net-buys past its line
                          in the last ~15 minutes of public trades (30-minute cooldown per group and side)

Levels, the holdings RATIO and the market-cap lines come from the WATCH_CONFIG secret (JSON), never from
this repo. No coin amounts are stored anywhere. State lives in state.json (kept between runs by actions/cache).
Run with DRY_RUN=1 to print alerts instead of sending them.
"""
import calendar, json, os, time, urllib.request, urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
SF = os.environ.get('STATE_FILE', os.path.join(HERE, 'state.json'))
JOB_SUP, CHUMP_SUP, FLOOR = 974.09e6, 1e9, 4e6
GTP = {'JOB': ('solana', 'HAUVBmNthCFmG9SRXMvZ1GAXNpU955hkPdSAsC2cx4C8', '9Pq7aLAbhDG2tTnS22cm6kuysZVcZpLFE368HWuypump'),
       'CHUMP': ('robinhood', '0x714442e9a611f8561a7df108d6d925132937cfb8', '0x0e0d2c89a5a019fe1cf762e5e33187631dacc21b')}
DS = {'CHUMP': 'https://api.dexscreener.com/latest/dex/pairs/robinhood/0x714442e9a611f8561a7df108d6d925132937cfb8',
      'JOB': 'https://api.dexscreener.com/latest/dex/pairs/solana/HAUVBmNthCFmG9SRXMvZ1GAXNpU955hkPdSAsC2cx4C8'}
SUP = {'CHUMP': CHUMP_SUP, 'JOB': JOB_SUP}

def get(url, tries=4):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'price-watch/1.0', 'Accept': 'application/json'})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read())
        except Exception:
            time.sleep(3 * (i + 1))
    return None

def price(name):
    d = get(DS[name])
    try:
        p = d['pairs'][0] if isinstance(d, dict) else d[0]
        return float(p['priceUsd'])
    except Exception:
        return None

def candles(kind, agg, limit, coin='JOB'):
    net, pool, tok = GTP[coin]
    d = get(f'https://api.geckoterminal.com/api/v2/networks/{net}/pools/{pool}/ohlcv/{kind}?aggregate={agg}&limit={limit}&currency=usd&token={tok}')
    try:
        return sorted(d['data']['attributes']['ohlcv_list'])  # [t, o, h, l, c, v]
    except Exception:
        return None

def send(lines):
    text = '\n\n'.join(lines)
    if os.environ.get('DRY_RUN'):
        print(text); return
    tok, chat = os.environ.get('TELEGRAM_BOT_TOKEN'), os.environ.get('TELEGRAM_CHAT_ID')
    if not tok or not chat:
        print('Telegram secrets missing:', 'TELEGRAM_BOT_TOKEN' if not tok else '', 'TELEGRAM_CHAT_ID' if not chat else '', '; alerts were:\n' + text); return
    body = urllib.parse.urlencode({'chat_id': chat, 'text': text}).encode()
    for i in range(3):
        try:
            urllib.request.urlopen(urllib.request.Request(f'https://api.telegram.org/bot{tok}/sendMessage', data=body), timeout=30)
            return
        except Exception:
            time.sleep(5)
    raise SystemExit('Telegram send failed')

def ct_now():
    # America/Chicago: CST (UTC-6) from the first Sunday of Nov to the second Sunday of Mar, else CDT (UTC-5)
    u = time.gmtime()
    def nth_sunday(y, m, n):
        d = 1 + (6 - time.gmtime(time.mktime((y, m, 1, 12, 0, 0, 0, 0, 0)) - time.timezone).tm_wday) % 7
        return d + 7 * (n - 1)
    y = u.tm_year
    start = (3, nth_sunday(y, 3, 2), 8)  # 2 AM CST = 08:00 UTC
    end = (11, nth_sunday(y, 11, 1), 7)  # 2 AM CDT = 07:00 UTC
    cur = (u.tm_mon, u.tm_mday, u.tm_hour)
    off = 5 if start <= cur < end else 6
    t = time.gmtime(time.time() - off * 3600)
    return time.strftime('%a %b %d, %I:%M %p', t).replace(' 0', ' ') + (' CDT' if off == 5 else ' CT')

def main():
    if not os.environ.get('WATCH_CONFIG'):
        print('WATCH_CONFIG secret not set yet; nothing to check'); return
    cfg = json.loads(os.environ['WATCH_CONFIG'])
    st = json.load(open(SF)) if os.path.exists(SF) else {}
    st.setdefault('hit', {'CHUMP': [], 'JOB': []}); st.setdefault('mc_fired', {}); st.setdefault('rebal', 'in')
    st.setdefault('mode', 'default'); st.setdefault('tr', None); st.setdefault('tr_t', None)
    st.setdefault('below', {}); st.setdefault('crash_t', {}); st.setdefault('low7', {})
    st.setdefault('run', False); st.setdefault('pk', 0); st.setdefault('last_sig_t', 0)
    if cfg.get('pump_mode') is True: st['mode'] = 'pump'
    if cfg.get('pump_mode') is False: st['mode'] = 'default'
    al = []
    px = {n: price(n) for n in ('CHUMP', 'JOB')}

    # 1. ladder sell levels
    for n in ('CHUMP', 'JOB'):
        p = px[n]
        if p is None: continue
        for i, lv in enumerate(cfg.get('sells', {}).get(n, [])):
            if p >= lv and i not in st['hit'][n]:
                st['hit'][n].append(i)
                al.append(f'💰 {n} SELL LEVEL {i+1} HIT: ${p:.6f} ≥ ${lv:.6f} (market cap ${p*SUP[n]/1e6:.2f}M). '
                          f'Sell {i+1} should be filling; place its 3 rebuys now.')

    # 2. market-cap lines, e.g. {"JOB": [4000000, 7660000]}
    for n, levels in cfg.get('mcap_levels', {}).items():
        p = px.get(n)
        if p is None: continue
        mc = p * SUP[n]
        for lv in levels:
            k = f'{n}:{lv}'
            if mc >= lv and not st['mc_fired'].get(k):
                st['mc_fired'][k] = True
                al.append(f'📈 {n} MARKET CAP ${mc/1e6:.2f}M crossed ${lv/1e6:.2f}M.')
            elif mc < 0.75 * lv:
                st['mc_fired'][k] = False

    # 2b. downside lines, e.g. {"JOB": [1450000, 1150000]}: fire once when market cap falls to the line, re-arm 15% above it
    for n, levels in cfg.get('below', {}).items():
        p = px.get(n)
        if p is None: continue
        mc = p * SUP[n]
        for lv in levels:
            k = f'{n}:{lv}'
            if mc <= lv and not st['below'].get(k):
                st['below'][k] = True
                al.append(f'🔻 {n} MARKET CAP DOWN TO ${mc/1e6:.2f}M (line ${lv/1e6:.2f}M).')
            elif mc > 1.15 * lv:
                st['below'][k] = False

    # 2c. crash check and new 7-day low, per coin, from 5-minute and hourly candles
    cr = cfg.get('crash', {'h1': -0.20, 'h4': -0.30})
    for n in ('CHUMP', 'JOB'):
        f5 = candles('minute', 5, 60, n)
        if f5 and len(f5) >= 49:
            p = f5[-1][4]; d1 = p / f5[-13][4] - 1; d4 = p / f5[-49][4] - 1
            if (d1 <= cr['h1'] or d4 <= cr['h4']) and time.time() - st['crash_t'].get(n, 0) >= 2 * 3600:
                st['crash_t'][n] = time.time()
                al.append(f'🚨 {n} FAST DROP: {d1*100:+.0f}% in 1h, {d4*100:+.0f}% in 4h, now ${p*SUP[n]/1e6:.2f}M. '
                          f'Rarer than 99% of hours in its history. Check for a hack, a team-wallet sell or a rug before buying the dip.')
        h1 = candles('hour', 1, 180, n)
        if h1 and len(h1) > 30:
            p = h1[-1][4]; ref = [x[3] for x in h1[-169:-6]]
            lo = min(ref) if ref else None
            if lo and p < lo and not st['low7'].get(n):
                st['low7'][n] = True
                al.append(f'📉 {n} NEW 7-DAY LOW: ${p*SUP[n]/1e6:.2f}M, under the week\'s low of ${lo*SUP[n]/1e6:.2f}M.')
            elif lo and p > 1.1 * lo:
                st['low7'][n] = False

    # 3. rebalance (k = holdings ratio, never amounts)
    r = cfg.get('rebal')
    if r and px['CHUMP'] and px['JOB']:
        R = px['JOB'] / px['CHUMP']; w = r['k'] * R / (r['k'] * R + 1); t = r['target']; b = r['band']
        if w > t + b and st['rebal'] != 'hi':
            st['rebal'] = 'hi'
            al.append(f'⚖️ REBALANCE: JOB is {w*100:.0f}% of your JOB+CHUMP value (target {t*100:.0f}%). '
                      f'Sell about {100*(w-t)/w:.0f}% of your JOB and buy CHUMP with it.')
        elif w < t - b and st['rebal'] != 'lo':
            st['rebal'] = 'lo'
            al.append(f'⚖️ REBALANCE: JOB is {w*100:.0f}% of your JOB+CHUMP value (target {t*100:.0f}%). '
                      f'Sell about {100*(t-w)/(1-w):.0f}% of your CHUMP and buy JOB with it.')
        elif abs(w - t) < b / 2:
            st['rebal'] = 'in'

    # 4. JOB pump mode (breakout) and 5. volume fade
    c1 = candles('hour', 1, 200)
    c5 = candles('minute', 5, 1000)
    if c1 and c5 and len(c5) > 30:
        p, t = c5[-1][4], c5[-1][0]
        mc = p * JOB_SUP
        if st['mode'] == 'default':
            prior = [x[2] for x in c1 if t - 8 * 86400 <= x[0] < t - 86400]
            if prior and p > 1.2 * max(prior):
                st['mode'] = 'pump'
                al.append(f'🚀 JOB PUMP MODE ON: ${mc/1e6:.2f}M market cap, >20% above the prior 7-day high '
                          f'(${max(prior)*JOB_SUP/1e6:.2f}M). Cancel the JOB ladder sells under $4M; from here sell on '
                          f'volume fades above $4M (25% slow / 50% fast).')
        done = c5[:-1]  # leave out the still-open 5-minute candle
        if st['tr'] is None or p < st['tr']:
            st.update(tr=p, tr_t=t, run=False, pk=0)
        if not st['run'] and p >= st['tr'] * 1.4:
            st.update(run=True, pk=0)
        if st['run']:
            since = [x for x in done if x[0] >= st['tr_t']]
            for i in range(11, len(since)):
                st['pk'] = max(st['pk'], sum(x[5] for x in since[i-11:i+1]))  # rolling 1-hour volume
            v2 = sum(x[5] for x in done[-24:]) / 2
            if v2 < 0.6 * st['pk'] and mc >= FLOOR and st['mode'] == 'pump' and t - st['last_sig_t'] >= 3 * 3600:
                hrs = (t - st['tr_t']) / 3600; gain = p / st['tr'] - 1; fast = hrs <= 6 and gain >= 0.6
                al.append(f"⚠️ JOB VOLUME FADING: ${mc/1e6:.2f}M market cap, run +{gain*100:.0f}% in {hrs:.0f}h "
                          f"({'FAST' if fast else 'slow'}). Last 2h volume ${v2:,.0f}/h vs run peak ${st['pk']:,.0f}/h. "
                          f"Tested rule: sell {'50%' if fast else '25%'} now; rebuy that cash in thirds at -20/-30/-40%.")
                st.update(last_sig_t=t, tr=p, tr_t=t, run=False, pk=0)
    else:
        print('JOB candles not read this run; pump checks skipped')

    # 6. JOB bot flow: net buying/selling by watched wallet groups over the last ~15 minutes of trades.
    #    Wallet lists come from WATCH_CONFIG "bots" (never this repo), e.g.
    #    {"bots": {"outside": [...], "team": [...]}, "bot_alert": {"outside": 500000, "team": 300000, "mins": 15}}
    bots = cfg.get('bots') or {}
    if bots:
        ba = cfg.get('bot_alert', {}); mins = ba.get('mins', 15)
        net, pool, _ = GTP['JOB']
        d = None
        for i in range(3):
            try:
                req = urllib.request.Request(f'https://api.geckoterminal.com/api/v2/networks/{net}/pools/{pool}/trades',
                                             headers={'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json'})
                with urllib.request.urlopen(req, timeout=30) as r:
                    d = json.loads(r.read()); break
            except Exception:
                time.sleep(10 * (i + 1))
        if d and d.get('data'):
            tr = [t['attributes'] for t in d['data']]
            ts = lambda a: calendar.timegm(time.strptime(a['block_timestamp'][:19], '%Y-%m-%dT%H:%M:%S'))
            since = time.time() - mins * 60
            oldest = min(ts(a) for a in tr)
            cover = min(mins, (time.time() - oldest) / 60)
            st.setdefault('bot_t', {})
            sets = {g: set(ws) for g, ws in bots.items()}
            flows = {}
            for g, ws in sets.items():
                n_ = 0.0; usd = 0.0; k = 0
                for a in tr:
                    if a['tx_from_address'] in ws and ts(a) >= since:
                        buy = a['kind'] == 'buy'
                        amt = float(a['to_token_amount'] if buy else a['from_token_amount'])
                        n_ += amt if buy else -amt; usd += float(a['volume_in_usd']) * (1 if buy else -1); k += 1
                flows[g] = (n_, usd, k)
            label = {'outside': 'OUTSIDE BOTS', 'team': 'TEAM BOTS'}
            for g, (n_, usd, k) in flows.items():
                th = ba.get(g, 500000)
                side = 'sell' if n_ <= -th else ('buy' if n_ >= th else None)
                if side and time.time() - st['bot_t'].get(f'{g}:{side}', 0) >= 30 * 60:
                    st['bot_t'][f'{g}:{side}'] = time.time()
                    others = ', '.join(f"{label.get(o, o)} {v[0]/1e6:+.2f}M" for o, v in flows.items() if o != g)
                    jm = px['JOB'] * JOB_SUP / 1e6 if px['JOB'] else 0
                    al.append(f"{'⚠️' if side == 'sell' else '🟢'} JOB {label.get(g, g.upper())} "
                              f"{'SELLING' if side == 'sell' else 'BUYING'}: net {n_/1e6:+.2f}M JOB ({'-' if usd < 0 else '+'}${abs(usd):,.0f}) "
                              f"in the last {cover:.0f} min, {k} trades. JOB ${jm:.2f}M. Others: {others or 'none'}.")
            print(json.dumps({'bot_flow': {g: round(v[0]) for g, v in flows.items()}, 'cover_min': round(cover, 1)}))

            # 7. JOB push batch + team-selling meter, from the same trades (WATCH_CONFIG "meter" wallets, "push" thresholds).
            #    Push batch: several wallets outside every known list each buying only, in more than one clip.
            #    Meter: how many of the listed team wallets net sold in the window.
            per = {}
            for a in tr:
                if ts(a) < since: continue
                buy = a['kind'] == 'buy'
                amt = float(a['to_token_amount'] if buy else a['from_token_amount'])
                x = per.setdefault(a['tx_from_address'], [0.0, 0, 0, 0.0])  # net JOB, buys, sells, usd
                x[0] += amt if buy else -amt; x[1 if buy else 2] += 1
                x[3] += float(a['volume_in_usd']) * (1 if buy else -1)
            jm = px['JOB'] * JOB_SUP / 1e6 if px['JOB'] else 0
            meter = set(cfg.get('meter') or [])
            known = meter.union(*sets.values()) if sets else meter
            pc = cfg.get('push', {})
            batch = [(w, x) for w, x in per.items() if w not in known and x[2] == 0
                     and x[1] >= pc.get('min_trades', 2) and x[0] >= pc.get('min_net', 150000)]
            bnet = sum(x[0] for _, x in batch); allbuy = sum(x[0] for x in per.values() if x[0] > 0)
            if (len(batch) >= pc.get('min_wallets', 5) and bnet >= pc.get('min_total', 1500000)
                    and time.time() - st['bot_t'].get('push', 0) >= 60 * 60):
                st['bot_t']['push'] = time.time()
                al.append(f"🚀 JOB PUSH BATCH? {len(batch)} new wallets bought only, {bnet/1e6:.2f}M JOB "
                          f"(${sum(x[3] for _, x in batch):,.0f}) in the last {cover:.0f} min = "
                          f"{100*bnet/max(allbuy,1):.0f}% of net buying. JOB ${jm:.2f}M. "
                          f"Wallets: {', '.join(w[:6] for w, _ in sorted(batch, key=lambda b: -b[1][0])[:8])}.")
            if meter:
                sellers = [(w, x) for w, x in per.items() if w in meter and x[0] < 0]
                n = len(sellers); sold = -sum(x[0] for _, x in sellers)
                tier = next((t for t in (20, 12, 5) if n >= t), 0)
                if tier and (tier > st.get('meter_tier', 0) or time.time() - st['bot_t'].get('meter', 0) >= 60 * 60):
                    st['bot_t']['meter'] = time.time()
                    al.append(f"📉 JOB TEAM SELLING METER: {n} team wallets net sold {sold/1e6:.2f}M JOB in the last "
                              f"{cover:.0f} min. JOB ${jm:.2f}M. (Past runs: about 9 selling early, 15 mid-run, 25 at the top.)")
                st['meter_tier'] = tier
                print(json.dumps({'meter_sellers': n, 'meter_sold': round(sold), 'push_batch': len(batch), 'push_net': round(bnet)}))
            else:
                print(json.dumps({'push_batch': len(batch), 'push_net': round(bnet)}))
        else:
            print('JOB trade feed not read this run; bot-flow check skipped')

    json.dump(st, open(SF, 'w'))
    status = {n: (round(px[n] * SUP[n]) if px[n] else None) for n in px}
    print(json.dumps({'mcap': status, 'mode': st['mode'], 'alerts': len(al)}))
    if al:
        send([f'🕐 {ct_now()}'] + al)
    if os.environ.get('SEND_TEST'):
        send([f'🕐 {ct_now()}', f"✅ Watcher is live. CHUMP ${status['CHUMP']/1e6:.2f}M · JOB ${status['JOB']/1e6:.2f}M · mode {st['mode']}"])

if __name__ == '__main__':
    main()

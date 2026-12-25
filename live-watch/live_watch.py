#!/usr/bin/env python3
"""5-minute JOB + CHUMP price watcher that sends Telegram alerts. Free data only (GeckoTerminal, DexScreener).

Alerts:
  - SELL LEVEL n HIT      a ladder sell price is reached (once per level)
  - MARKET CAP LEVEL      a market-cap line is crossed upward (once; re-arms 25% below)
  - REBALANCE             JOB's share of the JOB+CHUMP value leaves its band
  - JOB PUMP MODE ON      JOB closes >20% above its prior-7-day high (days 8..1 back)
  - JOB VOLUME FADING     pump mode only, market cap >= $4M: a run >= +40% from its low whose last-2h
                          volume falls under 60% of the run's peak hourly volume (5-minute candles, rolling hour)
  - JOB PUSH BATCH / TEAM SELLING METER  new wallets buying only (must hold for two checks in a row, see push_confirm);
                          count of listed team wallets selling
  - CHUMP <GROUP> BUY       a wallet in a WATCH_CONFIG "chump_groups" list adds 500,000+ CHUMP within an hour
  - JOB BOTS SELLING/BUYING  a watched wallet group (WATCH_CONFIG "bots") net-sells or net-buys past its line
                          in the last ~15 minutes of public trades (30-minute cooldown per group and side);
                          groups that trade both ways all day are folded into one hourly "JOB bots" line
  - <COIN> STALLING / QUIET BOTTOM? / BOUNCE ON VOLUME   buying or selling pressure changing after a run-up
                          or a drop, from 15-minute candles and the live price (see flow_eval)
  - <COIN> FAST DROP        price down 8%+ within 15 minutes (see fast_drop); the older, rarer -20%-in-an-hour
                          alert is kept and takes its place when both would fire
  - CHUMP BIG SALE          one wallet sold 3,000,000+ CHUMP within 15 minutes (see chump_big_sales)
  - JOB TWO-WALLET TRADE    private notes for two trading wallets: which one sells on a JOB STALLING alert, the
                          buy-back price once a sale is seen, when that price is reached, and when the wallet is
                          back in JOB (see trade_check)

  - JOB GO                 private card for the two trading wallets when the push-batch alert fires while JOB is low:
                          a wallet that is out buys back at market, and no sell card follows for 24 hours (see go_eval)
  - JOB BIG BUY / BIG BUYER SOLD   one wallet outside every watched list buys $2,000+ of JOB in a single trade;
                          the wallet is then followed and a message goes out when it buys again, sells a
                          quarter or more, or is out (see big_buyers)

Every Telegram message is a set of short cards (see short_cards): the time with the market caps; per card one line
saying what happened and, when there is something to do, one 👉 DO line (plus the boxes of a Jupiter step); then the
owner's money in one line. Team and bot moves wait and go out together, at most once an hour (see digest). A
"holdings" message to the bot (or the Holdings button) brings the holdings card: the money and its parts, the JOB
count, every order with its next step, where the coins sit, the gains and the far alert lines.

Levels, the holdings RATIO and the market-cap lines come from the WATCH_CONFIG secret (JSON), never from
this repo. Coin amounts are never stored in the clear (the last balance reading is kept sealed, as a fall-back;
so is the ledger of coins gained by trading: finished round trips only, see tally).
State lives in state.json (kept between runs by actions/cache).
Run with DRY_RUN=1 to print alerts instead of sending them.
"""
import calendar, hashlib, json, math, os, re, time, urllib.error, urllib.request, urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
SF = os.environ.get('STATE_FILE', os.path.join(HERE, 'state.json'))
JOB_SUP, CHUMP_SUP, FLOOR = 974.09e6, 1e9, 4e6
GTP = {'JOB': ('solana', 'HAUVBmNthCFmG9SRXMvZ1GAXNpU955hkPdSAsC2cx4C8', '9Pq7aLAbhDG2tTnS22cm6kuysZVcZpLFE368HWuypump'),
       'CHUMP': ('robinhood', '0x714442e9a611f8561a7df108d6d925132937cfb8', '0x0e0d2c89a5a019fe1cf762e5e33187631dacc21b')}
DS = {'CHUMP': 'https://api.dexscreener.com/latest/dex/pairs/robinhood/0x714442e9a611f8561a7df108d6d925132937cfb8',
      'JOB': 'https://api.dexscreener.com/latest/dex/pairs/solana/HAUVBmNthCFmG9SRXMvZ1GAXNpU955hkPdSAsC2cx4C8'}
SUP = {'CHUMP': CHUMP_SUP, 'JOB': JOB_SUP}
PAIR = {}   # the last DexScreener pair record per coin (USD price and price in the pool's other coin)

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
        PAIR[name] = p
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

RH_RPC = 'https://rpc.mainnet.chain.robinhood.com'
CHUMP_T = '0x0e0d2c89a5a019fe1cf762e5e33187631dacc21b'
XFER = '0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'

def rh(body, tries=4):
    for i in range(tries):
        try:
            req = urllib.request.Request(RH_RPC, json.dumps(body).encode(), {'Content-Type': 'application/json', 'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read())
        except Exception:
            time.sleep(2 * (i + 1))
    return None

def chump_bals(ws):
    """CHUMP balance (whole tokens) per wallet, read from the public chain RPC in batches. Missing = read failed."""
    out = {}
    for i in range(0, len(ws), 20):
        part = ws[i:i + 20]
        d = rh([{'jsonrpc': '2.0', 'id': j, 'method': 'eth_call',
                 'params': [{'to': CHUMP_T, 'data': '0x70a08231' + '0' * 24 + w[2:].lower()}, 'latest']} for j, w in enumerate(part)])
        for x in d if isinstance(d, list) else []:
            try: out[part[x['id']]] = int(x['result'], 16) / 1e18
            except Exception: pass
        time.sleep(0.5)
    return out

def chump_sources(w, secs):
    """Who sent CHUMP to wallet w over the last `secs` seconds: {sender: amount}. Best effort."""
    try:
        head = int(rh({'jsonrpc': '2.0', 'id': 1, 'method': 'eth_blockNumber', 'params': []})['result'], 16)
        b = head - int(secs / 0.12); src = {}
        while b < head:
            e = min(b + 4999, head)
            d = rh({'jsonrpc': '2.0', 'id': 1, 'method': 'eth_getLogs', 'params': [{'address': CHUMP_T, 'fromBlock': hex(b), 'toBlock': hex(e),
                    'topics': [XFER, None, '0x' + '0' * 24 + w[2:].lower()]}]})
            for l in (d or {}).get('result') or []:
                f = '0x' + l['topics'][1][26:]
                src[f] = src.get(f, 0) + int(l['data'], 16) / 1e18
            b = e + 1
        return src
    except Exception:
        return {}

V4_T = '0x8366a39cc670b4001a1121b8f6a443a643e40951'  # Uniswap v4 pool manager (holds the v4 pools' CHUMP)

def chump_big_sales(cfg, st, now, back_cap=11000):
    """CHUMP sold by one wallet adding up to big_sale.min (default 3,000,000) within big_sale.mins (15), read from the
    token's public transfer logs into the pools since the last run (at most ~20 minutes back; blocks are ~0.11 s).
    Returns [{'w', 'amt', 'n', 't', 'held'}], or None when a read failed (the same blocks are read again next run).
    Wallets in the private config's "mine" list are skipped. State keeps the last block and hashed wallet keys only."""
    bc = cfg.get('big_sale', {}); thr = bc.get('min', 3e6); win = bc.get('mins', 15) * 60; mtx = bc.get('min_tx', thr / 6)
    bs = st.setdefault('bs', {})
    pool = GTP['CHUMP'][1]
    try:
        head = int(rh({'jsonrpc': '2.0', 'id': 1, 'method': 'eth_blockNumber', 'params': []})['result'], 16) - 5
        b = max(bs.get('blk', head - 3300) + 1, head - back_cap)
        dest = ['0x' + '0' * 24 + a[2:] for a in (pool, V4_T)]
        txs = {}
        while b <= head:
            e = min(b + 4999, head)
            d = rh({'jsonrpc': '2.0', 'id': 1, 'method': 'eth_getLogs', 'params': [{'address': CHUMP_T, 'fromBlock': hex(b), 'toBlock': hex(e),
                    'topics': [XFER, None, dest]}]})
            for l in d['result']:
                txs[l['transactionHash']] = txs.get(l['transactionHash'], 0) + int(l['data'], 16) / 1e18
            b = e + 1
        mine = {w.lower() for w in (cfg.get('mine') or {}).get('CHUMP', [])}
        skip = {pool, V4_T, '0x' + '0' * 40}
        new = []  # (wallet, time, amount) for each big single sale in the blocks just read
        for h in sorted((h for h, v in txs.items() if v >= mtx), key=lambda h: -txs[h])[:12]:
            rc = rh({'jsonrpc': '2.0', 'id': 1, 'method': 'eth_getTransactionReceipt', 'params': [h]})['result']
            net = {}
            for l in rc['logs']:
                if l['address'].lower() == CHUMP_T and l['topics'][0] == XFER and len(l['topics']) == 3:
                    f, t, v = '0x' + l['topics'][1][26:], '0x' + l['topics'][2][26:], int(l['data'], 16) / 1e18
                    net[f] = net.get(f, 0) - v; net[t] = net.get(t, 0) + v
            if not net: continue
            w = min(net, key=net.get)  # whoever ends the transaction with the most CHUMP gone is the seller
            if w in skip or w in mine or -net[w] < mtx: continue
            new.append((w, now - (head - int(rc['blockNumber'], 16)) * 0.11, -net[w]))
    except Exception:
        return None
    key = lambda w: hashlib.sha256(w.encode()).hexdigest()[:12]
    hist = {k: [x for x in v if now - x[0] <= win] for k, v in (bs.get('w') or {}).items()}
    for w, t, amt in new:
        hist.setdefault(key(w), []).append([round(t), round(amt)])
    out = []
    for w in {w for w, _, _ in new}:
        rows = hist.get(key(w), [])
        if sum(x[1] for x in rows) >= thr:
            out.append({'w': w, 'amt': sum(x[1] for x in rows), 'n': len(rows), 't': max(x[0] for x in rows),
                        'held': chump_bals([w]).get(w)})
            hist[key(w)] = []  # start over, so the next 3M from the same wallet is a new alert
    bs['blk'] = head; bs['w'] = {k: v for k, v in hist.items() if v}
    bs['seen'] = len(txs)
    return out

def fast_drop(n, f5, p, st, dc, now):
    """Price down fast_drop.pct (default 8%) or more within fast_drop.mins (15): the live price p against the highest
    open/close of the 5-minute candles in that window and this watcher's own price samples from earlier runs.
    Returns (pct, ref, ref_time, volume) when it should alert (once per cool_min, or again after another leg down)."""
    if not p: return None
    pct, win, cool = dc.get('pct', 0.08), dc.get('mins', 15) * 60, dc.get('cool_min', 60) * 60
    h = [x for x in st.setdefault('pxh', {}).get(n, []) if now - x[0] <= win + 150]
    refs = [(x[1], x[0]) for x in h]
    recent = [c for c in f5 or [] if c[0] >= now - win - 300]
    refs += [(max(c[1], c[4]), c[0]) for c in recent]
    h.append([round(now), p]); st['pxh'][n] = h
    if not refs: return None
    ref, rt = max(refs)
    d = p / ref - 1
    prev = (st.setdefault('fd', {})).get(n)
    if d <= -pct and (not prev or now - prev[0] >= cool or p <= prev[1] * (1 - pct)):
        st['fd'][n] = [round(now), p]
        return d, ref, rt, sum(c[5] for c in recent)
    return None

def push_confirm(ps, ok, now, wait=240):
    """A push batch only counts once it has shown up in two checks in a row, at least `wait` seconds apart: dip-buying
    bots that sell straight back are out of the buy-only list by the next 5-minute run. ps = saved {'t0', 'last'}.
    Returns how many seconds the batch has held when it is confirmed, else None."""
    if not ok:
        ps['t0'] = ps['last'] = 0
        return None
    if now - ps.get('last', 0) > 12 * 60: ps['t0'] = now  # a new batch starts its own clock
    ps['last'] = now
    held = now - ps['t0']
    return held if held >= wait else None

TW_LV = {}   # trading wallet -> its buy-back price in dollars a coin, set by trade_check for this run only (memory)

def my_cash(cfg, px, bal=None):
    """What the owner's wallets hold besides the two coins, i.e. what there is to buy with: USDC/USDT and SOL (plus
    wrapped SOL) in the "mine" JOB wallets, ETH (plus wrapped ETH) in the "mine" CHUMP wallets. Read live; private
    text, never logged or saved. Token look-alikes are not counted: only the real USDC and USDT mints and the pool's
    own wrapped-ETH contract. Returns (text, dollars) or None when nothing could be read."""
    mine = cfg.get('mine') or {}; tc = cfg.get('trade') or {}
    nm = dict(zip(tc.get('wallets') or [], [str(x) for x in tc.get('names') or []]))
    lab = lambda w: nm.get(w) or f'{w[:4]}…{w[-4:]}'
    parts, usd_all, ok = [], 0.0, False
    try:   # Solana side
        ws = mine.get('JOB') or []
        pj = PAIR.get('JOB') or {}; solusd = float(pj['priceUsd']) / float(pj['priceNative']) if pj.get('priceNative') else None
        sol = 0.0; stable = []
        if ws and bal is not None:   # already read this run (see balances)
            sol = sum(bal[w]['SOL'] for w in ws)
            stable = [(w, bal[w]['USD'], 'USDC') for w in ws if bal[w]['USD'] >= 1]
        elif ws:
            r, good = sol_rpc('getMultipleAccounts', [ws, {'encoding': 'base64', 'dataSlice': {'offset': 0, 'length': 0}}])
            if not good or r is None: raise RuntimeError('read failed')
            sol += sum((a or {}).get('lamports', 0) for a in r['value']) / 1e9
            for w in ws:
                r, good = sol_rpc('getTokenAccountsByOwner', [w, {'programId': 'TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA'}, {'encoding': 'jsonParsed'}])
                if not good or r is None: raise RuntimeError('read failed')
                st_ = {}
                for a in r['value']:
                    i = a['account']['data']['parsed']['info']; v = float(i['tokenAmount']['uiAmount'] or 0)
                    if i['mint'] in STABLE: k_ = 'USDC' if i['mint'] == STABLE[0] else 'USDT'; st_[k_] = st_.get(k_, 0.0) + v
                    elif i['mint'] == WSOL: sol += v
                stable += [(w, v, k_) for k_, v in st_.items() if v >= 1]
        if ws:
            ok = True
            for w, v, kind in stable:
                p = TW_LV.get(w) or px.get('JOB')
                buys = f" = about {v * (1 - COST['JOB']) / p / 1e6:.2f}M JOB at {'your buy-back price' if TW_LV.get(w) else 'the price now'}" if p else ''
                parts.append(f"${v:,.0f} {kind} in {lab(w)}{buys}"); usd_all += v
            if sol >= 0.01:
                parts.append(f"{sol:.2f} SOL" + (f" (${sol * solusd:,.0f})" if solusd else '')); usd_all += sol * (solusd or 0)
    except Exception:
        pass
    try:   # Robinhood Chain side
        ws = mine.get('CHUMP') or []
        pc = PAIR.get('CHUMP') or {}; ethusd = float(pc['priceUsd']) / float(pc['priceNative']) if pc.get('priceNative') else None
        weth = ((pc.get('quoteToken') or {}).get('address') or '').lower()
        if ws:
            body = [{'jsonrpc': '2.0', 'id': j, 'method': 'eth_getBalance', 'params': [w, 'latest']} for j, w in enumerate(ws)]
            if weth: body += [{'jsonrpc': '2.0', 'id': 100 + j, 'method': 'eth_call', 'params': [{'to': weth, 'data': '0x70a08231' + '0' * 24 + w[2:].lower()}, 'latest']} for j, w in enumerate(ws)]
            d = rh(body)
            if not isinstance(d, list) or len(d) != len(body): raise RuntimeError('read failed')
            eth = sum(int(x['result'], 16) for x in d) / 1e18
            ok = True
            if ethusd and eth * ethusd >= 1:
                parts.append(f"{eth:.4f} ETH (${eth * ethusd:,.0f})"); usd_all += eth * ethusd
    except Exception:
        pass
    if not ok: return None
    return ('💵 Cash to buy with: ' + (' · '.join(parts) if parts else 'none'), usd_all)

def my_holdings(cfg, px, amts=None, resting=None, bal=None, buying=None, asof=None, info=None):
    """Owner's own coin totals, read live from the chain each time an alert is sent.
    Wallets come from the private config ("mine": {"CHUMP": [...], "JOB": [...]}); amounts are never logged or saved.
    `resting` = [(wallet label, JOB coins)] for coins that sit in a resting sell order: they are not in any wallet, so
    they get a line of their own and a total that counts them, or the coin total would look as if it had dropped.
    `bal` = this run's reading from balances() (when given, JOB and the cash come from it: one request, not one per
    wallet); `buying` = [(wallet label, SOL, dollars)] waiting inside resting buy orders; `asof` = the time of the
    reading when it is the last good one and not a fresh one; `info` = a dict that gets the dollar totals (for the
    one-line version, see money_line)."""
    mine = cfg.get('mine') or {}
    out, total = [], 0.0
    try:
        ws = mine.get('CHUMP') or []
        if ws:
            b = chump_bals(ws); amt = sum(b.get(w.lower(), b.get(w, 0)) for w in ws) if len(b) == len(ws) else None
            if amt is not None and px.get('CHUMP'):
                out.append(f"{amt/1e6:.3f}M CHUMP (${amt*px['CHUMP']:,.0f})"); total += amt * px['CHUMP']
                if info is not None: info['chump'] = (amt, amt * px['CHUMP'])
                if amts is not None: amts['CHUMP'] = amt
    except Exception:
        pass
    try:
        ws = mine.get('JOB') or []
        if ws:
            amt = 0.0
            for w in ([] if bal is not None else ws):
                body = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'getTokenAccountsByOwner',
                                   'params': [w, {'mint': GTP['JOB'][2]}, {'encoding': 'jsonParsed'}]}).encode()
                d = None
                for i in range(3):
                    try:
                        d = json.load(urllib.request.urlopen(urllib.request.Request('https://api.mainnet-beta.solana.com', data=body,
                                      headers={'Content-Type': 'application/json'}), timeout=20))
                        if 'result' in d: break
                    except Exception:
                        d = None
                    time.sleep(2)
                if not d or 'result' not in d: raise RuntimeError('read failed')
                amt += sum(float(a['account']['data']['parsed']['info']['tokenAmount']['uiAmount'] or 0) for a in d['result']['value'])
            if bal is not None: amt = sum(bal[w]['JOB'] for w in ws)
            if px.get('JOB'):
                out.append(f"{amt/1e6:.3f}M JOB (${amt*px['JOB']:,.0f})"); total += amt * px['JOB']
                if info is not None: info['job'] = (amt, amt * px['JOB'])
                if amts is not None: amts['JOB'] = amt
    except Exception:
        pass
    if not out: return None
    missed = [n for n in ('CHUMP', 'JOB') if (mine.get(n) or []) and not any(f'M {n} ' in o for o in out)]
    both = len(out) > 1
    if missed: out.append(' and '.join(missed) + ' balance not read this time')
    caps = ' · '.join(f"{n} ${px[n]*SUP[n]/1e6:.2f}M" for n in ('CHUMP', 'JOB') if px.get(n))
    cash = my_cash(cfg, px, bal) if cfg.get('cash', True) is not False else None
    cline = ''
    if cash:
        cline = '\n' + cash[0] + (f" · coins + cash ${total + cash[1]:,.0f}" if not missed and cash[1] >= 1 else '')
    rline = bline = allin = btext = ''; rusd = busd = rt = 0.0
    if resting and px.get('JOB'):
        rt = sum(c for _, c in resting); rusd = rt * px['JOB']
        rline = (f"\n📦 In your sell orders, not counted above: {rt/1e6:.3f}M JOB (${rusd:,.0f}): "
                 + ' · '.join(f"{n} {c/1e6:.3f}M" for n, c in resting))
    if buying:
        pj = PAIR.get('JOB') or {}; solusd = float(pj['priceUsd']) / float(pj['priceNative']) if pj.get('priceNative') else 0.0
        busd = sum(s_ * solusd + u for _, s_, u in buying)
        one = lambda s_, u: ' + '.join(x for x in ((f"{s_:.2f} SOL" if s_ >= 0.01 else ''), (f"${u:,.0f}" if u >= 1 else '')) if x)
        btext = one(sum(s_ for _, s_, _u in buying), sum(u for _, _s, u in buying))
        bline = (f"\n🛒 In your buy orders, not counted above: ${busd:,.0f}: "
                 + ' · '.join(f"{n} {one(s_, u)}" for n, s_, u in buying))
    if (rline or bline) and not missed: allin = f"\n🧮 Everything together: ${total + rusd + busd + (cash[1] if cash else 0):,.0f}"
    aline = f"\n⏱ Balances as of {ct_hm(asof)} (the chain was busy just now)" if asof else ''
    if info is not None: info.update(rest=rusd, rest_coins=rt, buy=busd, buy_text=btext, cash=cash[1] if cash else 0.0, missed=missed)
    return ('👛 You hold ' + ' · '.join(out) + (f' · together ${total:,.0f}' if both else '') + rline + bline + cline + allin + aline
            + (f'\n📊 Market cap now: {caps}' if caps else ''))

COST = {'CHUMP': 0.015, 'JOB': 0.012}   # rough cost of one trade (fee + slippage), used only for the buy-back estimate

def copy_spans(text):
    """A value written as ⟦value⟧ becomes a tap-to-copy value in Telegram. Returns the text without the marks and
    the Telegram entity list (offsets count UTF-16 units, as Telegram does)."""
    u16 = lambda x: len(x.encode('utf-16-le')) // 2
    plain, ents = '', []
    for i, part in enumerate(text.replace('⟧', '⟦').split('⟦')):
        if i % 2 and part: ents.append({'type': 'code', 'offset': u16(plain), 'length': u16(part)})
        plain += part
    return plain, ents

KEYS = ('Holdings', 'Orders', 'Gains')   # buttons under the chat: a tap sends the word, and the next run answers it

def send(lines, private=None, top=None):
    """lines[0] is the time line. `top` (the owner's holdings) goes right under it, before the alerts;
    `private` goes at the end. Both are private: they are sent to Telegram only and never printed."""
    public_text = '\n\n'.join(lines)
    text = '\n\n'.join([lines[0] + ('\n' + top if top else '')] + lines[1:] + ([private] if private else []))
    if os.environ.get('DRY_RUN'):
        print(public_text); return
    tok, chat = os.environ.get('TELEGRAM_BOT_TOKEN'), os.environ.get('TELEGRAM_CHAT_ID')
    if not tok or not chat:
        print('Telegram secrets missing:', 'TELEGRAM_BOT_TOKEN' if not tok else '', 'TELEGRAM_CHAT_ID' if not chat else '', '; alerts were:\n' + public_text); return
    plain, ents = copy_spans(text)
    keys = json.dumps({'keyboard': [[{'text': x} for x in KEYS]], 'resize_keyboard': True, 'is_persistent': True})
    forms = ([{'chat_id': chat, 'text': plain, 'entities': json.dumps(ents), 'reply_markup': keys}] if ents else []) + [
        {'chat_id': chat, 'text': plain, 'reply_markup': keys}, {'chat_id': chat, 'text': plain}]
    for form in forms:  # with tap-to-copy values and the buttons first; the same text without them if Telegram refuses that
        body = urllib.parse.urlencode(form).encode()
        for i in range(3):
            try:
                urllib.request.urlopen(urllib.request.Request(f'https://api.telegram.org/bot{tok}/sendMessage', data=body), timeout=30)
                if os.environ.get('SEND_TEST') and ents: print(json.dumps({'tap_to_copy_sent': 'entities' in form}))
                return
            except urllib.error.HTTPError as e:
                if e.code == 400: break
                time.sleep(5)
            except Exception:
                time.sleep(5)
    raise SystemExit('Telegram send failed')

def owner_requests():
    """Texts the owner sent to the bot since the last run. Only messages from the configured chat count; anyone else is ignored.
    Returns a list of message texts, or None when the read failed. Nothing from the messages is logged."""
    tok, chat = os.environ.get('TELEGRAM_BOT_TOKEN'), os.environ.get('TELEGRAM_CHAT_ID')
    if not tok or not chat or os.environ.get('DRY_RUN'):
        return []
    try:
        base = f'https://api.telegram.org/bot{tok}/getUpdates?timeout=0'
        ups = (json.load(urllib.request.urlopen(base, timeout=20)).get('result')) or []
        if ups:  # mark them read so each request is answered once
            urllib.request.urlopen(base + f"&offset={ups[-1]['update_id'] + 1}", timeout=20)
        return [((u.get('message') or {}).get('text') or '') for u in ups
                if str(((u.get('message') or {}).get('chat') or {}).get('id')) == str(chat)]
    except Exception:
        return None

def wants_holdings(text):
    t = text.strip().lower().lstrip('/').split('@')[0]
    return t in ('h', 'bal', 'balance', 'bags', 'my bags', 'coins', 'status') or t.startswith('hold')

def wants_where(text):
    t = text.strip().lower().lstrip('/').split('@')[0].rstrip('?')
    return t in ('w', 'map', 'breakdown', 'whats where', "what's where", 'what is where') or t.startswith('where')

def lines_cmd(text):
    """The owner's own buy-back lines for the trading wallet that is out, sent to the bot as JOB market caps:
    "lines 2000000 1900000 2300000" = buy lines, plus a chase line when the last number is the biggest (or the number
    after the word "chase"). "2.0m" and "2000k" are read too. The word "hold" at the end = no sell card for the other
    wallet until this one is back in. "lines off" clears them.
    Returns None (not a lines message), {'off': True}, {'bad': True} or {'b': [buy lines, high to low], 'c': chase, 'hold': bool}."""
    t = text.strip().lower().lstrip('/')
    if not t.startswith('lines'): return None
    rest = t[5:]
    if rest.strip() in ('off', 'clear', 'none'): return {'off': True}
    num = lambda a, u: float(a.replace(',', '')) * {'m': 1e6, 'k': 1e3, '': 1}[u]
    pat = r'(\d[\d,]*(?:\.\d+)?)\s*([mk]?)\b'
    chase = None
    m = re.search(r'chase\D*?' + pat, rest)
    if m: chase = num(*m.groups()); rest = rest[:m.start()] + ' ' + rest[m.end():]
    try:
        vals = [num(a, u) for a, u in re.findall(pat, rest)]
    except ValueError:
        return {'bad': True}
    if chase is None and len(vals) >= 2 and vals[-1] > max(vals[:-1]): chase = vals.pop()
    if (not vals and chase is None) or len(vals) > 4 or any(not 2e4 <= v <= 1e9 for v in vals + ([chase] if chase else [])) \
            or (chase and vals and chase <= max(vals)):
        return {'bad': True}
    return {'b': sorted(vals, reverse=True), 'c': chase, 'hold': bool(re.search(r'\bhold\b', rest))}

def alert_cmd(text):
    """The owner's own alert lines, sent to the bot as market caps: "alert 2000000" (JOB), "alert chump 1500000",
    several in one message ("alert 2000000 1800000"); "2.0m" and "2000k" are read too. "alerts" lists them.
    "alert off" clears them all (or one coin's: "alert chump off"); "alert off 2000000" removes one line.
    A word can fix the side the line is watched from, whatever the price is now: "alert 2000000 drop" / "... rise".
    Returns None (not an alert message), {'list': True}, {'bad': True}, {'coin': 'JOB'|'CHUMP'|None, 'off': [caps]}
    (an empty list = all) or {'coin': 'JOB'|'CHUMP', 'caps': [...]} (with 'dir': 'down'|'up' when a side was named)."""
    t = text.strip().lower().lstrip('/').split('@')[0]
    m = re.match(r'alerts?\b(.*)$', t, re.S)
    if not m: return None
    rest = m.group(1)
    if rest.strip() in ('', 'list', 'show'): return {'list': True}
    named = 'CHUMP' if re.search(r'\bchump\b', rest) else 'JOB' if re.search(r'\bjob\b', rest) else None
    num = lambda a, u: float(a.replace(',', '')) * {'m': 1e6, 'k': 1e3, '': 1}[u]
    try:
        vals = [num(a, u) for a, u in re.findall(r'(\d[\d,]*(?:\.\d+)?)\s*([mk]?)\b', rest)]
    except ValueError:
        return {'bad': True}
    if any(not 2e4 <= v <= 1e11 for v in vals) or len(vals) > 6: return {'bad': True}
    if re.search(r'\b(off|clear|none|remove|delete|stop)\b', rest): return {'coin': named, 'off': vals}
    if not vals: return {'bad': True}
    out = {'coin': named or 'JOB', 'caps': vals}
    if re.search(r'\b(drops?|down|below|under|dips?|falls?)\b', rest): out['dir'] = 'down'
    elif re.search(r'\b(rises?|up|above|over|pumps?)\b', rest): out['dir'] = 'up'
    return out

def _oc_key(cfg):
    return hashlib.sha256(('owner-cmd|' + json.dumps(cfg.get('mine') or cfg, sort_keys=True, separators=(',', ':'))).encode()).digest()

def helper_requests(cfg, st, now):
    """Owner messages handed to this run by the owner's helper (the workflow's owner_cmd input), for when the owner
    asks the helper to set something instead of messaging the bot. The note is sealed with a key made from the private
    config, so the public run log shows no level; it is taken once, and only within 20 minutes of being made.
    Returns (message texts, 'ok' | 'unread' | 'old' | None when there is no note)."""
    blob = (os.environ.get('OWNER_CMD') or '').strip()
    if not blob: return [], None
    d = unseal(blob, _oc_key(cfg))
    if not d or not isinstance(d.get('cmds'), list): return [], 'unread'
    t = d.get('t') or 0
    if not now - 1200 <= t <= now + 300 or t <= st.get('oc_t', 0): return [], 'old'
    st['oc_t'] = t
    return [str(c)[:200] for c in d['cmds'][:6]], 'ok'

def _oa_key(cfg):
    return hashlib.sha256(('owner-alerts|' + json.dumps(cfg.get('mine') or cfg, sort_keys=True, separators=(',', ':'))).encode()).digest()

def owner_alerts(cfg, st, px, f5s, cmds, now, since=600):
    """The owner's own alert lines, set by messages to the bot (see alert_cmd) and kept sealed in the saved state, so
    neither the repo, the log nor the public cache shows a level. A line set above the price fires when the coin RISES
    to it, a line set under the price when it DROPS to it; it is judged on the highest and lowest price since the last
    check (5-minute candles that began after the line was set), so a short spike or dip still fires it. A line that
    fired arms again once the price is 3% away from it on the side it started from. A line set on a named side while
    the price is already past it waits the same way before its first alert.
    Returns (private messages, what the owner's message did or None, how many lines are kept)."""
    key = _oa_key(cfg); s = unseal(st.get('oa') or '', key) or {'v': 1, 'L': {}}
    L = s.setdefault('L', {}); msgs = []; did = None
    fm = lambda mc: f'${mc/1e6:.3f}M'
    mcs = {n: (px[n] * SUP[n] if px.get(n) else None) for n in ('JOB', 'CHUMP')}
    how = lambda x: 'on a drop' if x['d'] == 'down' else 'on a rise'
    show = lambda: '\n'.join(f"{n}: " + (', '.join(f"{fm(x['c'])} ({how(x)})" for x in sorted(L.get(n) or [], key=lambda x: -x['c'])) or 'none')
                             for n in ('JOB', 'CHUMP'))
    for c in [x for x in (alert_cmd(t) for t in (cmds or [])) if x]:
        if c.get('bad'):
            did = 'not set'
            msgs.append("⚪ ALERT NOT SET: I could not read it\n"
                        "Send a market cap like this: ⟦alert 2000000⟧ (JOB) or ⟦alert chump 1500000⟧\n"
                        "⟦alerts⟧ lists your lines. ⟦alert off⟧ clears them.")
        elif c.get('list'):
            did = 'list'; msgs.append('🔔 YOUR ALERT LINES\n' + show())
        elif 'off' in c:
            did = 'off'
            for n in ([c['coin']] if c['coin'] else ['JOB', 'CHUMP']):
                L[n] = [x for x in L.get(n) or [] if c['off'] and not any(abs(x['c'] / v - 1) <= 0.002 for v in c['off'])]
            msgs.append('✅ ALERT LINES ' + ('REMOVED' if c['off'] else 'CLEARED') + '\nYour lines now:\n' + show())
        else:
            n = c['coin']
            if not mcs.get(n):
                did = 'not set'
                msgs.append("⚪ ALERT NOT SET this time\nI could not read the price. Send the same message again in a few minutes."); continue
            cur = [x for x in L.get(n) or [] if not any(abs(x['c'] / v - 1) <= 0.002 for v in c['caps'])]
            side = lambda v: c.get('dir') or ('down' if mcs[n] > v else 'up')
            past = lambda v: mcs[n] <= v if side(v) == 'down' else mcs[n] >= v
            cur += [{'c': v, 'd': side(v), 'f': int(past(v)), 't': round(now)} for v in c['caps']]
            L[n] = cur[-10:]
            did = 'set'
            msgs.append('✅ ALERT SET\n'
                        + '\n'.join((f"{n} {fm(v)}: it is already {'under' if side(v) == 'down' else 'over'} this line ({fm(mcs[n])} now). "
                                      f"I will tell you the next time it {'drops' if side(v) == 'down' else 'rises'} to it."
                                      if past(v) else
                                      f"{n} {fm(v)}: I will tell you when it {'drops' if side(v) == 'down' else 'rises'} to it. It is {fm(mcs[n])} now.")
                                     for v in c['caps'])
                        + '\nYour lines now:\n' + show())
    for n in ('JOB', 'CHUMP'):
        mc = mcs.get(n)
        if not mc: continue
        for x in L.get(n) or []:
            cs = [y for y in (f5s.get(n) or []) if y[0] >= max(now - since, x.get('t', 0))]
            lo = min(([y[3] * SUP[n], y[0]] for y in cs if y[3]), default=None); hi = max(([y[2] * SUP[n], y[0]] for y in cs if y[2]), default=None)
            if x['d'] == 'down':
                low, at = (lo[0], lo[1]) if lo and lo[0] < mc else (mc, None)
                if low <= x['c'] and not x.get('f'):
                    x['f'] = 1
                    msgs.append(f"🔔 YOUR ALERT: {n} dropped to {fm(x['c'])}\n"
                                + (f"Low {fm(low)} at about {ct_hm(at)}. Now {fm(mc)}." if at and mc > x['c'] else f"Now {fm(mc)}."))
                elif x.get('f') and mc >= 1.03 * x['c']: x['f'] = 0
            else:
                high, at = (hi[0], hi[1]) if hi and hi[0] > mc else (mc, None)
                if high >= x['c'] and not x.get('f'):
                    x['f'] = 1
                    msgs.append(f"🔔 YOUR ALERT: {n} rose to {fm(x['c'])}\n"
                                + (f"High {fm(high)} at about {ct_hm(at)}. Now {fm(mc)}." if at and mc < x['c'] else f"Now {fm(mc)}."))
                elif x.get('f') and mc <= 0.97 * x['c']: x['f'] = 0
    st['oa'] = seal(s, key)
    return msgs, did, sum(len(v or []) for v in L.values())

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

def ct_hm(ts):
    """Clock time in Central for a unix time, e.g. '7:35 AM' (same daylight-saving rule as ct_now)."""
    off = 5 if ct_now().endswith('CDT') else 6
    return time.strftime('%I:%M %p', time.gmtime(ts - off * 3600)).lstrip('0')

def agg15(c5):
    """5-minute candles -> 15-minute candles [t, o, h, l, c, v] (the last one may still be open)."""
    out = {}
    for t, o, h, l, c, v in c5 or []:
        k = int(t // 900 * 900); x = out.get(k)
        if x is None: out[k] = [k, o, h, l, c, v]
        else: x[2] = max(x[2], h); x[3] = min(x[3], l); x[4] = c; x[5] += v
    return [out[k] for k in sorted(out)]

def flow_eval(n, c15, p, fs, fc, now):
    """Buying/selling-pressure signals for coin n from 15-minute candles (last one still open) and the live price p.
    fs = this coin's saved signal state (changed in place); fc = WATCH_CONFIG "flow" settings (all optional).
    Returns [(kind, text)] with kind in 'sell' | 'quiet' | 'bounce'. Public market data only.
      STALLING        after a run of stretch+ (20%) off the 6-hour low: the first finished red 15 minutes on volume
                      <= vfrac (50%) of the biggest of the three before it, or the live price turn (5%) under the high
      QUIET BOTTOM    after a drop of drop+ (20%) off the 12-hour high: a finished green 15 minutes, no new low,
                      on volume <= vfrac of the biggest of the three before it
      BOUNCE ON VOLUME  same drop, a finished candle up 2%+ on bounce_mult+ (1.5x) the average of the four before it
    Thresholds come from a 52-day test on 15-minute candles. Cooldowns: cool_min (120) for STALLING, buy_cool_min
    (240) for each of the two buy-side signals separately; min_vol skips signals built on near-empty candles."""
    out = []
    if not c15 or len(c15) < 30 or not p: return out
    X, vf, tn, near = fc.get('stretch', 0.20), fc.get('vfrac', 0.5), fc.get('turn', 0.05), fc.get('near', 0.12)
    D, bm, cool = fc.get('drop', 0.20), fc.get('bounce_mult', 1.5), fc.get('cool_min', 120) * 60
    bcool = fc.get('buy_cool_min', 240) * 60  # each buy-side signal at most once per coin per 4 hours: they are weak signals
    if 'buy_t' in fs: fs.setdefault('bounce_t', fs.pop('buy_t'))  # older state kept one shared clock for both
    mv = (fc.get('min_vol') or {}).get(n, {'CHUMP': 1500, 'JOB': 3000}.get(n, 1500))  # ignore signals on near-empty candles
    m = lambda x: f'${x*SUP[n]/1e6:.2f}M'
    done, cur = c15[:-1], c15[-1]
    last = done[-1]; vmax = max(x[5] for x in done[-4:-1]) or 1e-9

    # sell side: stall on the finished candle (as tested), or the live price turning under the spike high
    def spike(seq):
        hc = max(seq, key=lambda x: x[2]); i = c15.index(hc)
        return hc, min(x[3] for x in c15[max(0, i - 24):i + 1])
    hc, lo = spike(done[-4:])
    stall = (hc[2] >= lo * (1 + X) and last[4] < last[1] and last[5] <= vf * vmax and last[4] >= hc[2] * (1 - near))
    hl, lol = spike(done[-6:] + [cur]); hil = max(hl[2], p)
    turn = hil >= lol * (1 + X) and hil * (1 - near) <= p <= hil * (1 - tn)
    if stall or turn:
        hi, hc_, lo_ = (hc[2], hc, lo) if stall else (hil, hl, lol)
        prev = fs.get('sell')
        pk = max(x[5] for x in done[-4:] + [cur])
        if pk >= mv and (not prev or hi > prev[0] * 1.02 or now - prev[1] >= cool):
            fs['sell'] = [hi, now]
            vol = (f"Volume last 15 min ${last[5]:,.0f} (peak ${pk:,.0f})" if stall else
                   f"Volume this 15 min ${cur[5]:,.0f} so far (peak ${pk:,.0f})")
            out.append(('sell', f"🔻 {n} STALLING: buying has dropped\n"
                                f"High {m(hi)} at {ct_hm(hc_[0])}, now {m(p)} ({(p/hi-1)*100:+.0f}%)\n"
                                f"{vol}\n"
                                f"Up {(hi/lo_-1)*100:.0f}% off the 6-hour low. Test: about 8 in 10 could be bought back 10%+ lower within a day."))

    # buy side: quiet bottom (selling dried up) and bounce on volume (usually not the bottom)
    lc = min(done[-4:], key=lambda x: x[3]); i = c15.index(lc)
    hi12 = max(x[2] for x in c15[max(0, i - 48):i + 1])
    if lc[3] <= hi12 * (1 - D) and now - (fs.get('sell') or [0, 0])[1] >= 45 * 60:  # not right after a stall alert
        quiet = last[4] > last[1] and lc is not last and last[5] <= vf * vmax and last[4] <= lc[3] * 1.10 and vmax >= mv
        va = sum(x[5] for x in done[-5:-1]) / 4 or 1e-9
        bounce = last[4] >= last[1] * 1.02 and last[5] >= bm * va and last[4] <= lc[3] * 1.12 and last[5] >= mv
        if quiet and now - fs.get('quiet_t', 0) >= bcool:  # its own clock: a bounce alert must not hold this one back
            fs['quiet_t'] = now
            out.append(('quiet', f"🟢 {n} QUIET BOTTOM? selling has dropped\n"
                                 f"Low {m(lc[3])} at {ct_hm(lc[0])}, now {m(p)} ({(p/lc[3]-1)*100:+.0f}%)\n"
                                 f"Volume last 15 min ${last[5]:,.0f} (was ${vmax:,.0f})\n"
                                 f"Down {(1-lc[3]/hi12)*100:.0f}% from the 12-hour high. Weak signal: in the test price fell another 10%+ first about half the time. Buy back in pieces."))
        elif bounce and now - fs.get('bounce_t', 0) >= bcool:
            fs['bounce_t'] = now
            out.append(('bounce', f"⚠️ {n} BOUNCE ON VOLUME: usually not the bottom\n"
                                  f"Up {(last[4]/last[1]-1)*100:.0f}% in 15 min on ${last[5]:,.0f} ({last[5]/va:.1f}x normal). Low {m(lc[3])} at {ct_hm(lc[0])}, now {m(p)}\n"
                                  f"Test: it fell another 10%+ first about {'6' if n == 'JOB' else '5'} times in 10."))
    return out

def dump_eval(c15, h1, ds, dc, now):
    """JOB bounce in a downtrend, from finished 15-minute candles (c15, last one still open) and hourly candles (h1).
    Fires once when a finished 15 minutes closes `bounce`+ (12%) above the low of the last 6 hours, the 15 minutes
    before it did not, and the close is under the price of 24 hours ago and of 3 days ago. In a 52-day test about
    9 in 10 such sales could be bought back 8% lower within 3 days; the misses were the starts of pumps.
    ds = saved state (changed in place); dc = WATCH_CONFIG "trade" -> "dump" settings (all optional).
    Returns None or {'lo', 'px', 'up', 'heavy'} (heavy = last hour's volume vs the average hour before it).
    Public market data only."""
    if not c15 or len(c15) < 28 or not h1 or len(h1) < 74: return None
    b, cool = dc.get('bounce', 0.12), dc.get('cool_min', 60) * 60
    done = c15[:-1]; last, prev = done[-1], done[-2]
    lo = min(x[3] for x in done[-24:]); lo_prev = min(x[3] for x in done[-25:-1])
    if not (last[4] >= (1 + b) * lo and prev[4] < (1 + b) * lo_prev): return None
    if ds.get('c') == last[0] or now - ds.get('t', 0) < cool: return None
    ago = lambda secs: next((x[4] for x in reversed(h1) if x[0] <= now - secs), None)
    p24, p72 = ago(24 * 3600), ago(72 * 3600)
    if not p24 or not p72 or not (last[4] < p24 and last[4] < p72): return None
    ds.update(c=last[0], t=round(now))
    before = done[-100:-4]; hour = sum(x[5] for x in done[-4:])
    avg = sum(x[5] for x in before) / len(before) * 4 if before else 0
    return {'lo': lo, 'px': last[4], 'up': last[4] / lo - 1, 'heavy': (hour / avg) if avg else None}

def touch_eval(c5, h1, ts, dc, now, since=600):
    """JOB reaching the sell number between two checks. The number is `bounce` (12%) above the low of the 6 hours
    before it: the same number the bounce card uses, but that card waits for a finished 15 minutes, so a short spike
    to the number sends nothing. This fires when a 5-minute candle since the last check reached the number (the low
    came first), the number is under the price of 3 days ago, and it has not fired in the last `cool_min` (60).
    ts = saved state (changed in place); dc = WATCH_CONFIG "trade" -> "dump" settings (all optional).
    Returns None or {'num', 'lo', 'hi', 'at', 'px', 'b'} (prices of one coin). Public market data only."""
    if not c5 or len(c5) < 80 or not h1 or len(h1) < 74: return None
    b, cool = dc.get('bounce', 0.12), dc.get('cool_min', 60) * 60
    if now - ts.get('t', 0) < cool: return None
    p72 = next((x[4] for x in reversed(h1) if x[0] <= now - 72 * 3600), None)
    if not p72: return None
    for x in [y for y in c5 if y[0] >= now - since]:   # oldest first
        six = [y[3] for y in c5 if x[0] - 6 * 3600 <= y[0] < x[0] and y[3]]
        if len(six) < 60: continue
        lo = min(six); num = (1 + b) * lo
        if x[2] >= num and num < p72:
            ts['t'] = round(now)
            return {'num': num, 'lo': lo, 'hi': x[2], 'at': x[0], 'px': c5[-1][4], 'b': b}
    return None

def fresh_wallet(w, hours=72):
    """True when the wallet's first transaction is under `hours` old (a newly made wallet), False when it is older
    or already has 1,000+ transactions (a busy bot, not a wallet that was just funded), None when not read."""
    r, ok = sol_rpc('getSignaturesForAddress', [w, {'limit': 1000}], tries=2)
    if not ok or r is None: return None
    ts = [x.get('blockTime') or 0 for x in r]
    if not ts: return True
    if min(ts) < time.time() - hours * 3600: return False
    return len(r) < 1000

def go_eval(push_n, fresh, p, h1, gc):
    """GO = the push-batch alert fired this run (several new wallets buying JOB and only buying, confirmed on a second
    check), at least `min_fresh` (3) of those wallets are newly made (first transaction under 3 days old; a wallet
    whose age could not be read counts as new), and JOB is still low: market cap under `max_mcap` ($2.5M) and not
    already up `max_up` (35%) or more on the price 24 hours ago. In the past, batch buying by newly funded wallets
    that began low after a flat or down day was the start of a run; the same buying after a big rise was not, and a
    batch of old wallets was a false alarm. WATCH_CONFIG "trade": {"go": {"on": false | "min_fresh" | "max_mcap" |
    "max_up" | "hold_h"}}. Returns {'n': wallets, 'fresh': newly made ones} or None."""
    if not push_n or not p or gc.get('on', True) is False: return None
    if fresh < min(push_n, gc.get('min_fresh', 3)): return None
    if p * JOB_SUP >= gc.get('max_mcap', 2500000): return None
    if h1 and len(h1) >= 26 and h1[-25][4] and p / h1[-25][4] - 1 >= gc.get('max_up', 0.35): return None
    return {'n': push_n, 'fresh': fresh}

# ---- Two-wallet JOB trade tracker --------------------------------------------------------------------------------
SOL_RPC = os.environ.get('SOL_RPC', 'https://api.mainnet-beta.solana.com')
WSOL = 'So11111111111111111111111111111111111111112'
DUST = 20000   # a trading wallet "holds JOB" from this many coins up
STABLE = ('EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v', 'Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB')   # USDC, USDT
ACCTS = {}     # wallet -> its JOB token accounts, filled by job_bal (addresses stay in memory)

def sol_rpc(method, params, tries=3):
    body = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}).encode()
    for i in range(tries):
        try:
            d = json.load(urllib.request.urlopen(urllib.request.Request(SOL_RPC, data=body, headers={'Content-Type': 'application/json'}), timeout=15))
            if 'result' in d: return d['result'], True
        except Exception:
            pass
        time.sleep(1.5 * (i + 1))
    return None, False

def job_bal(w):
    r, ok = sol_rpc('getTokenAccountsByOwner', [w, {'mint': GTP['JOB'][2]}, {'encoding': 'jsonParsed'}])
    if not ok or r is None: return None
    if r['value']: ACCTS[w] = [a['pubkey'] for a in r['value']]
    return sum(float(a['account']['data']['parsed']['info']['tokenAmount']['uiAmount'] or 0) for a in r['value'])

def stable_bal(w):
    """Dollars of USDC + USDT in a wallet (the real mints only), or None when the chain was not read."""
    r, ok = sol_rpc('getTokenAccountsByOwner', [w, {'programId': 'TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA'}, {'encoding': 'jsonParsed'}])
    if not ok or r is None: return None
    try:
        info = [a['account']['data']['parsed']['info'] for a in r['value']]
        return sum(float(i['tokenAmount']['uiAmount'] or 0) for i in info if i['mint'] in STABLE)
    except Exception:
        return None

SOL_PLAIN = ('https://solana-rpc.publicnode.com',)   # a second public source; it serves plain account reads only (no owner look-ups)

def sol_plain(method, params):
    """A plain account read (no owner look-up): the usual source first, then a second public one."""
    r, ok = sol_rpc(method, params)
    if ok and r is not None: return r, True
    body = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}).encode()
    for u in SOL_PLAIN:
        try:
            d = json.load(urllib.request.urlopen(urllib.request.Request(u, data=body, headers={'Content-Type': 'application/json'}), timeout=15))
            if 'result' in d: return d['result'], True
        except Exception:
            pass
    return None, False

def tok_accounts(owner):
    """The token accounts of one owner that count here (JOB, USDC/USDT, wrapped SOL), or None when not read."""
    r, ok = sol_rpc('getTokenAccountsByOwner', [owner, {'mint': GTP['JOB'][2]}, {'encoding': 'jsonParsed'}])
    if not ok or r is None: return None
    try:
        out = [a['pubkey'] for a in r['value']]
        r, ok = sol_rpc('getTokenAccountsByOwner', [owner, {'programId': 'TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA'}, {'encoding': 'jsonParsed'}])
        if not ok or r is None: return None
        return out + [a['pubkey'] for a in r['value'] if a['account']['data']['parsed']['info']['mint'] in STABLE + (WSOL,)]
    except Exception:
        return None

_B58 = '123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz'
_P25 = 2 ** 255 - 19; _D25 = -121665 * pow(121666, _P25 - 2, _P25) % _P25
TOKEN_PROG, TOKEN22_PROG = 'TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA', 'TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb'
ATA_PROG = 'ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL'

def b58d(text):
    n = 0
    for ch in text: n = n * 58 + _B58.index(ch)
    return b'\x00' * (len(text) - len(text.lstrip('1'))) + n.to_bytes((n.bit_length() + 7) // 8, 'big')

def b58e(raw):
    n = int.from_bytes(raw, 'big'); out = ''
    while n: n, r = divmod(n, 58); out = _B58[r] + out
    return '1' * (len(raw) - len(raw.lstrip(b'\x00'))) + out

def usual_account(owner, mint, prog=TOKEN_PROG):
    """The address of an owner's usual token account for one coin (its "associated token account"), worked out from
    the two addresses alone, so no look-up is needed: the first hash of (owner, token program, mint, bump) that is
    not a point on the ed25519 curve."""
    seeds = b58d(owner) + b58d(prog) + b58d(mint)
    for bump in range(255, -1, -1):
        h = hashlib.sha256(seeds + bytes([bump]) + b58d(ATA_PROG) + b'ProgramDerivedAddress').digest()
        y = (int.from_bytes(h, 'little') & ((1 << 255) - 1)) % _P25
        x2 = (y * y - 1) * pow(_D25 * y * y + 1, _P25 - 2, _P25) % _P25
        if not (x2 == 0 or pow(x2, (_P25 - 1) // 2, _P25) == 1): return b58e(h)

def balances(cfg, st, owners, now, find=tok_accounts, read=sol_plain, fresh=()):
    """What each owner holds right now, as ({owner: {'JOB': coins, 'USD': USDC + USDT, 'SOL': SOL + wrapped SOL,
    'WSOL': the wrapped part, 'ord': [[kind, amount] for each token account that holds something]}}, None).
    Everything is read with ONE plain request. The usual token accounts of every owner are worked out from its
    address (see usual_account), so a wallet needs no look-up. `fresh` = the order accounts: every resting order
    keeps its coins or cash in a token account of its own, which cannot be worked out, so those owners are looked
    up on every run (a new order is then counted on the next card, and 'ord' lists the open orders); the other
    owners are looked up about once an hour, one a run, for anything unusual. The lists are kept sealed.
    When the read fails, the last good reading comes back with its time: (reading, time). (None, None) = nothing.
    Private: addresses and amounts are kept only sealed and are never printed."""
    key = _tw_key(cfg); bk = unseal(st.get('ab') or '', key) or {'v': 1}
    bk.setdefault('a', {}); bk.setdefault('d', {})
    owners = [o for o in dict.fromkeys(owners) if o]; fresh = [o for o in owners if o in set(fresh)]
    old = sorted((o for o in owners if o not in fresh), key=lambda o: bk['d'].get(o, 0))
    for o in fresh + ([old[0]] if old and now - bk['d'].get(old[0], 0) >= 3600 else []):
        lst = find(o)
        if lst is not None: bk['a'][o] = lst
        if lst is not None or o not in fresh: bk['d'][o] = now   # a wallet is tried once an hour, read or not
    out = None
    if owners and all(o in bk['a'] for o in fresh):
        pubs = list(owners); idx = {}
        for o in owners:
            usual = [usual_account(o, GTP['JOB'][2], TOKEN22_PROG)] + [usual_account(o, m) for m in STABLE + (WSOL,)]
            for p in dict.fromkeys(usual + list(bk['a'].get(o) or [])):
                if p not in idx: idx[p] = o; pubs.append(p)
        try:
            vals = []
            for i in range(0, len(pubs), 100):
                r, ok = read('getMultipleAccounts', [pubs[i:i + 100], {'encoding': 'jsonParsed'}])
                if not ok or r is None or len(r['value']) != len(pubs[i:i + 100]): raise RuntimeError('read failed')
                vals += r['value']
            out = {o: {'JOB': 0.0, 'USD': 0.0, 'SOL': 0.0, 'WSOL': 0.0, 'ord': []} for o in owners}
            for n, (p, a) in enumerate(zip(pubs, vals)):
                if n < len(owners): out[p]['SOL'] += ((a or {}).get('lamports') or 0) / 1e9; continue
                if not a: continue   # a token account that does not exist (yet) holds nothing
                i = a['data']['parsed']['info']; v = float(i['tokenAmount']['uiAmount'] or 0); o = idx[p]
                if i['mint'] == GTP['JOB'][2]:
                    out[o]['JOB'] += v
                    if v >= 1: out[o]['ord'].append(['JOB', v])
                elif i['mint'] in STABLE:
                    out[o]['USD'] += v
                    if v >= 0.5: out[o]['ord'].append(['USD', v])
                elif i['mint'] == WSOL:
                    out[o]['SOL'] += v; out[o]['WSOL'] += v
                    if v >= 0.001: out[o]['ord'].append(['SOL', v])
        except Exception:
            out = None
    if out is not None:
        bk['last'] = {'t': now, 'b': out}; st['ab'] = seal(bk, key); return out, None
    st['ab'] = seal(bk, key)
    last = bk.get('last') or {}
    if last.get('b') and all(o in last['b'] for o in owners): return {o: last['b'][o] for o in owners}, last.get('t')
    return None, None

def open_orders(cfg, st, bal):
    """The owner's resting orders as [(wallet label, 'sell' | 'buy', kind, amount)], one per order, read from each
    trading wallet's order account in a reading of balances(). Private: for the owner's text only, never printed."""
    tc = cfg.get('trade') or {}; ws = list(tc.get('wallets') or [])[:2]
    if len(ws) < 2 or not bal: return []
    va = (unseal(st.get('ok') or '', _tw_key(cfg)) or {}).get('va') or {}
    names = [str(x) for x in (tc.get('names') or [])[:2]]
    return [(names[k] if len(names) == 2 and names[k] else f'wallet {k+1}', 'sell' if kind == 'JOB' else 'buy', kind, amt)
            for k in (0, 1) for kind, amt in (bal.get(va.get(str(k)) or '') or {}).get('ord') or []]

def buying_orders(cfg, st, bal):
    """The trading wallets with money waiting inside a resting BUY order, as [(label, SOL, dollars)], read from each
    wallet's order account (see order_cmd). Private: used only in the owner's holdings text, never printed."""
    tc = cfg.get('trade') or {}; ws = list(tc.get('wallets') or [])[:2]
    if len(ws) < 2 or not bal: return []
    va = (unseal(st.get('ok') or '', _tw_key(cfg)) or {}).get('va') or {}
    names = [str(x) for x in (tc.get('names') or [])[:2]]
    out = []
    for k in (0, 1):
        b = bal.get(va.get(str(k)) or '') or {}
        if b.get('WSOL', 0) >= 0.01 or b.get('USD', 0) >= 1:
            out.append((names[k] if len(names) == 2 and names[k] else f'wallet {k+1}', b.get('WSOL', 0.0), b.get('USD', 0.0)))
    return out

def job_tx(sig, w):
    """One transaction seen from wallet w: (JOB before, JOB after, SOL gained incl. wrapped SOL, block time,
    dollars gained in USDC/USDT). None when it could not be read; () when it failed on chain and so changed nothing."""
    t, ok = sol_rpc('getTransaction', [sig, {'encoding': 'jsonParsed', 'maxSupportedTransactionVersion': 1, 'commitment': 'confirmed'}])
    if not ok or not t or not t.get('meta'): return None
    if t['meta'].get('err'): return ()
    m = t['meta']
    tok = lambda side, mint: sum(float(b['uiTokenAmount']['uiAmount'] or 0) for b in (m.get(side) or [])
                                 if b.get('owner') == w and b.get('mint') == mint)
    keys = [k['pubkey'] if isinstance(k, dict) else k for k in t['transaction']['message']['accountKeys']]
    sol = 0.0
    if w in keys:
        i = keys.index(w); sol = (m['postBalances'][i] - m['preBalances'][i]) / 1e9
        if i == 0: sol += m.get('fee', 0) / 1e9   # the network fee the wallet paid is not part of the trade price
    sol += tok('postTokenBalances', WSOL) - tok('preTokenBalances', WSOL)
    stable = sum(tok('postTokenBalances', s) - tok('preTokenBalances', s) for s in STABLE)
    return tok('preTokenBalances', GTP['JOB'][2]), tok('postTokenBalances', GTP['JOB'][2]), sol, t.get('blockTime') or 0, stable

def last_job_out(w, accts=None, limit=8, budget=40):
    """The newest transaction in which wallet w's JOB went down by DUST or more: (signature, before, after, SOL gained,
    time, dollars gained in USDC/USDT). () when none is among its newest transactions; None when the chain could not be read. Looks through the
    wallet's JOB token accounts when they are known (only its JOB moves show up there), else through the wallet itself."""
    sigs = []
    for a in (accts or [w]):
        r, ok = sol_rpc('getSignaturesForAddress', [a, {'limit': limit}])
        if not ok or r is None: return None
        sigs += r
    t0 = time.time(); seen = set()
    for x in sorted(sigs, key=lambda x: -(x.get('blockTime') or 0)):
        if x.get('err') or x['signature'] in seen: continue
        seen.add(x['signature'])
        if time.time() - t0 > budget: return None
        r = job_tx(x['signature'], w)
        if r is None: return None   # never skip an unread transaction: an older sale must not stand in for the newest
        if r and r[0] - r[1] >= DUST: return (x['signature'],) + r
    return ()

def _tw_key(cfg):
    return hashlib.sha256(('two-wallet|' + json.dumps(cfg.get('mine'), sort_keys=True, separators=(',', ':'))).encode()).digest()

def _tw_xor(data, key, nonce):
    ks = b''; i = 0
    while len(ks) < len(data):
        ks += hashlib.sha256(key + nonce + i.to_bytes(4, 'big')).digest(); i += 1
    return bytes(a ^ b for a, b in zip(data, ks))

def seal(obj, key):
    nonce = os.urandom(8)
    return (nonce + _tw_xor(json.dumps(obj, separators=(',', ':')).encode(), key, nonce)).hex()

def unseal(text, key):
    try:
        raw = bytes.fromhex(text)
        d = json.loads(_tw_xor(raw[8:], key, raw[:8]).decode())
        return d if isinstance(d, dict) and d.get('v') == 1 else None
    except Exception:
        return None

def sig4(x):
    """A small number with four meaningful digits and no exponent, e.g. 0.00001672."""
    return f'{x:.{max(0, 3 - int(math.floor(math.log10(abs(x)))))}f}' if x else '0'

def p5(x):
    """A dollar price with five meaningful digits and no exponent, the form a limit-order box takes, e.g. 0.0012345."""
    return f'{x:.{max(2, 4 - int(math.floor(math.log10(abs(x)))))}f}' if x else '0'

def trade_check(cfg, st, px, f5, fired, al, now, bal=job_bal, last_out=last_job_out, tx=job_tx, dump=None, go=None,
                cmds=None, cash=None):
    """Private notes for two JOB trading wallets: on a JOB STALLING alert, which wallet sells; once a sale is seen,
    the buy-back price (`back` under the market price at the sale); when that price is reached; and when the wallet
    holds JOB again. The second wallet sells only on a later alert at or above the first one's sale while that one is out.

    Wallets: WATCH_CONFIG "trade": {"wallets": [first, second], "names": ["...", "..."]} (names are the owner's own
    labels, optional) or, without it, the two "mine" JOB wallets holding the fewest coins when the tracker first runs
    (three or more wallets needed). Optional "trade": {"back": 0.08, "cost": 0.012, "on": false}. What is saved between runs (which wallet is out, its sale price and time) is kept
    sealed with a key made from the private wallet list, so the public cache shows nothing; no coin amount is saved.
    `dump` (from dump_eval: a JOB bounce while the trend is down) adds a sell card for ONE wallet, the second of the
    pair unless "trade": {"dump": {"wallet": 0}}; it comes first, so a stall alert in the same run adds no second card,
    and with the other wallet out it is sent only when JOB is above that wallet's sale.
    "trade": {"dump": {"on": false}} turns it off. A sale paid in USDC/USDT is read in dollars. Every card says what
    to do, which wallet, and one number: the buy-back level is given as a market cap.
    `go` (from go_eval: the push-batch buying started while JOB is low) sends a 🟢 GO card: a wallet that is out buys
    back at market at once; and for "trade": {"go": {"hold_h": 24}} hours after it no sell card is sent.
    `cmds` = the texts the owner sent to the bot this run. A "lines ..." message (see lines_cmd) replaces the one
    buy-back price of the wallet that is out with the owner's own buy lines and chase line (market caps, kept in the
    sealed state only): a 🎯 card at each buy line, a 🟢 card when a finished 15 minutes closes above the chase line.
    A wallet that sold for USDC/USDT and bought back only part stays "out" until the rest is used: while a quarter or
    more of its value is still dollars (read with `cash`), or while it shows no dollars but holds far fewer coins than
    it sold and its lines (or, without lines, its buy-back price) were not reached yet: the dollars then sit in a
    resting order. "lines off" ends that wait. The word "hold" in the message stops sell cards for the other wallet
    meanwhile.
    A buy-back price or a buy line counts as reached when the lowest price since the last check (5-minute candle lows of
    the last 10 minutes) touched it, not only when the price at this moment is there.
    A wallet whose JOB left with nothing paid for it (under a quarter of its value in SOL or dollars in that transaction)
    is read as a RESTING SELL ORDER, not a sale: no buy-back price is guessed. When dollars for most of those coins show
    up in the wallet, the order has filled and the buy-back card goes out with the real sale price (dollars in the wallet
    over the coins that left; dollars it already held would overstate it). If the JOB comes back instead, the order ended.
    While it waits: no sell card for the other wallet, and a GO card says to cancel the order.
    Returns (messages, the plan for the pair, read_ok); the texts are private: Telegram only, never printed. The plan
    (where each wallet stands and what it does next) is sent under every card and on a "holdings" request."""
    tc = cfg.get('trade') or {}
    mine = (cfg.get('mine') or {}).get('JOB') or []
    if tc.get('on', True) is False or not (tc.get('wallets') or len(mine) >= 3): return [], None, None
    cash = cash or stable_bal
    key = _tw_key(cfg); s = unseal(st.get('tw') or '', key) or {'v': 1, 'w': {}}
    back, cost = tc.get('back', 0.08), tc.get('cost', COST['JOB'])
    ws = list(tc.get('wallets') or [])[:2]
    if len(ws) < 2:
        pick = s.get('pick')
        if not pick or max(pick) >= len(mine):
            allb = [bal(w) for w in mine]
            if any(b is None for b in allb): return [], None, False
            two = sorted(range(len(mine)), key=lambda i: allb[i])[:2]
            pick = s['pick'] = sorted(two, key=lambda i: -allb[i])   # the bigger of the two goes first
            s['w'] = {}
        ws = [mine[i] for i in pick]
    pid = hashlib.sha256('|'.join(ws).encode()).hexdigest()[:16]
    if s.get('id') != pid: s.update(id=pid, w={})   # a different pair of wallets: nothing saved about the old pair applies
    b = [bal(w) for w in ws]
    try:
        pn = float(PAIR['JOB']['priceNative']); usd = px['JOB'] / pn   # JOB in SOL, and dollars per SOL
    except Exception:
        pn = usd = None
    # the lowest JOB price since the last check (5-minute candle lows of the last 10 minutes): a dip that came and went
    # between two checks still counts as reaching a buy-back price or a buy line
    lo_usd = px.get('JOB')
    if lo_usd and f5:
        dips = [x[3] for x in f5 if x[0] >= now - 600 and x[3]]
        if dips: lo_usd = min(lo_usd, min(dips))
    tag = lambda k: f'{ws[k][:4]}…{ws[k][-4:]}'   # start and end of the address, the way wallet apps show it
    names = [str(x) for x in (tc.get('names') or [])[:2]]
    name = lambda k, first=False: (f'{names[k]} ({tag(k)})' if len(names) == 2 and names[k]
                                   else ('W' if first else 'w') + f'allet {k+1} ({tag(k)})')
    cap = lambda sol_px: f'${sol_px*usd*JOB_SUP/1e6:.3f}M' if usd else f'{sig4(sol_px)} SOL a coin'
    level = lambda r: r['sp'] / (1 - cost) * (1 - back)   # 8% under the market price at the sale
    gross = lambda r: r['spu'] / (1 - (0 if r.get('lim') else cost))   # market price at a dollar sale (a filled limit order was paid at its own price)
    lvu = lambda r: gross(r) * (1 - back)                 # the same in dollars a coin, for a sale paid in USDC/USDT
    mcu = lambda x: f'${x*JOB_SUP/1e6:.3f}M'
    lcap = lambda r: mcu(lvu(r)) if r.get('spu') else cap(level(r))
    fm = lambda mc: f'${mc/1e6:.3f}M'   # a market cap
    share = lambda n: {1: 'all', 2: 'half', 3: 'a third'}.get(n, f'1/{n}')
    paid_of = lambda r: 'USDC' if r.get('spu') else 'money' if r.get('est') or not r.get('sp') else 'SOL'
    open_lines = lambda ln: [x for i, x in enumerate(ln['b']) if i not in ln['h']]
    msgs, empty = [], set()
    def set_lines(c):   # the owner's own lines for the wallet that is out (a "lines ..." message to the bot)
        out_k = sorted((k for k in (0, 1) if s['w'].get(str(k), {}).get('out')), key=lambda k: -s['w'][str(k)].get('t', 0))
        if c.get('bad'):
            msgs.append("⚪ LINES NOT SET: I could not read them\n"
                        "Send market caps like this: ⟦lines 2000000 1900000 2300000⟧\n"
                        "The last number is the chase line. ⟦lines off⟧ clears them.")
        elif not out_k:
            msgs.append("⚪ LINES NOT SET\nNo trading wallet is out right now. Send them again after a sale.")
        elif c.get('off'):
            s['w'][str(out_k[0])].pop('ln', None); s['w'][str(out_k[0])]['fin'] = 1   # and no more waiting on a part buy-back
            msgs.append(f"✅ LINES CLEARED\nWallet: {name(out_k[0])}")
        else:
            r = s['w'][str(out_k[0])]; nb = len(c['b'])
            r['ln'] = {'b': c['b'], 'c': c['c'], 'h': [], 't': round(now), 'hold': c['hold']}
            msgs.append("✅ LINES SET\n"
                        f"Wallet: {name(out_k[0])}\n"
                        + (f"Buy line{'s' if nb > 1 else ''}: {' and '.join(fm(x) for x in c['b'])}" + (f", {share(nb)} of its {paid_of(r)} at each.\n" if nb > 1 else ".\n") if nb else '')
                        + (f"Chase line: {fm(c['c'])}. If JOB closes 15 minutes above it, buy back at market.\n" if c['c'] else '')
                        + ("No 🔴 sell card for the other wallet until this one is back in.\n" if c['hold'] else '')
                        + "I will send a card at each line.")
    pend = [x for x in (lines_cmd(t) for t in (cmds or [])) if x][-1:]   # the last one sent wins
    if pend and any(s['w'].get(str(k), {}).get('out') for k in (0, 1)): set_lines(pend.pop())   # before the balances are judged
    for k in (0, 1):
        r = s['w'].setdefault(str(k), {})
        if b[k] is None: continue
        if b[k] >= DUST and ACCTS.get(ws[k]): r['ta'] = ACCTS[ws[k]]   # remembered (sealed) in case the account is closed by a sale
        if b[k] < DUST and not r.get('out'):
            mv = last_out(ws[k], ACCTS.get(ws[k]) or r.get('ta'))
            if mv is None: b[k] = None; empty.add(k); continue          # chain not read: try again next run
            r.clear(); r.update(out=True, t=round(now))
            if mv:
                sold = mv[1] - mv[2]; r.update(sig=mv[0], t=mv[4] or round(now))
                got_usd = mv[5] if len(mv) > 5 else 0
                val = sold * px['JOB'] if px.get('JOB') and sold > 0 else None   # what those coins are worth now
                if val and usd and max(mv[3] * usd, got_usd) < 0.25 * val:
                    r['rest'] = 1   # nothing was paid for them: they sit in a resting sell order (or were moved)
                elif got_usd > 1 and sold > 0 and usd and got_usd >= mv[3] * usd: r.update(sp=got_usd / usd / sold, spu=got_usd / sold)   # paid in USDC/USDT
                elif mv[3] > 0.001 and sold > 0: r['sp'] = mv[3] / sold
                elif f5 and usd:   # no SOL came back in that transaction: use the market price at that time
                    c = [x for x in f5 if x[0] <= r['t']]
                    if c: r.update(sp=c[-1][4] * (1 - cost) / usd, est=True)
            if r.get('rest'):
                msgs.append("🟡 RESTING SELL ORDER\n"
                            f"Wallet: {name(k)}\n"
                            "Its JOB left the wallet and nothing was paid for it yet, so I read it as a resting sell order.\n"
                            "Nothing to do. I will send the buy-back number when it sells.\n"
                            "If a 🟢 GO card comes first: cancel the order.")
            elif r.get('sp'):   # one number to type: the market cap to buy back at (in dollars)
                lu = lvu(r) if r.get('spu') else (level(r) * usd if usd else None)
                paid = 'USDC' if r.get('spu') else 'money' if r.get('est') else 'SOL'
                num = (f"Price: ⟦{p5(lu)}⟧ (tap to copy)\nMarket cap: ⟦{round(lu*JOB_SUP, -3):.0f}⟧ (tap to copy)\n" if lu else
                       f"Price: ⟦{sig4(level(r))}⟧ SOL per JOB (tap to copy)\n")
                msgs.append('🟢 PLACE YOUR BUY-BACK\n'
                            f"Wallet: {name(k)}\n"
                            f"Limit buy JOB with all the {paid} from your sale.\n"
                            f"{num}"
                            "Then leave it. If JOB runs, do not chase.")
            else:
                msgs.append(f"⚪ CHECK: {name(k)} no longer holds JOB\n"
                            "I could not read a sale price, so I have no buy-back price for it.")
        elif b[k] >= DUST and r.get('out') and r.get('rest'):
            x = tx(r['sig'], ws[k]) if r.get('sig') else ()
            if x is None: continue   # chain not read: decide next run
            if x and x[0] >= DUST and abs(b[k] / x[0] - 1) > 0.01:   # a different coin count: it sold and bought back between two runs
                q = lambda v: f'{v/1e6:.3f}M'
                msgs.append(f"✅ DONE: {name(k)} is back in JOB\nThis trip: {(b[k]/x[0]-1)*100:+.1f}% coins ({q(x[0])} → {q(b[k])})\nNothing to do now.")
            else:
                msgs.append(f"✅ SELL ORDER ENDED: {name(k)} holds its JOB again\n"
                            "The resting sell was cancelled or ran out without selling. Nothing to do now.")
            r.clear()
        elif r.get('out') and r.get('rest'):   # still empty: has the resting sell paid out?
            left = cash(ws[k])
            x = tx(r['sig'], ws[k]) if left and left >= 1 and r.get('sig') else None
            q = (x[0] - x[1]) if x else 0
            if q > 0 and px.get('JOB') and usd and left >= 0.6 * q * px['JOB']:   # the dollars for (nearly) all of it are in
                r.pop('rest'); r.update(sp=left / usd / q, spu=left / q, t=round(now), lim=1)
                msgs.append('🟢 YOUR SELL ORDER FILLED: PLACE YOUR BUY-BACK\n'
                            f"Wallet: {name(k)}\n"
                            f"Sold at about {mcu(gross(r))}.\n"
                            "Limit buy JOB with all the USDC from your sale.\n"
                            f"Price: ⟦{p5(lvu(r))}⟧ (tap to copy)\n"
                            f"Market cap: ⟦{round(lvu(r)*JOB_SUP, -3):.0f}⟧ (tap to copy)\n"
                            "Then leave it. If JOB runs, do not chase.")
        elif b[k] >= DUST and r.get('out'):
            ln = r.get('ln') or {}
            left = cash(ws[k]) if r.get('spu') else 0   # sold for USDC/USDT: are dollars from the sale still waiting?
            if left is None: continue   # dollars not read: decide next run
            wait = left >= 1 and px.get('JOB') and left >= 0.25 * (left + b[k] * px['JOB'])
            if not wait and r.get('spu') and r.get('sig') and not r.get('fin'):
                # No dollars in the wallet. With its lines (or its buy-back price) not reached yet and far fewer coins
                # than it sold, the rest sits in a resting order: still out.
                still = (now - ln['ch'] < 1800 if ln.get('ch') else (len(ln['h']) < len(ln['b']) or not ln['b'])) if ln else not r.get('hit')
                if still:
                    x = tx(r['sig'], ws[k])
                    if x is None and r.get('part'): continue   # chain not read: keep waiting, decide next run
                    wait = bool(x) and x[0] >= DUST and b[k] < 0.6 * x[0]
            if wait:
                if not r.get('part'):   # bought back part: the rest of its dollars still wait at the next line
                    r['part'] = 1
                    msgs.append(f"✅ PART DONE: {name(k)} bought some JOB back\n"
                                "The rest of its USDC is still waiting. Its next line is in the plan below.")
                continue
            gain = ''
            if r.get('sig'):
                x = tx(r['sig'], ws[k])
                if x and x[0] >= DUST:
                    q = lambda v: f'{v/1e6:.3f}M'
                    gain = f"This trip: {(b[k]/x[0]-1)*100:+.1f}% coins ({q(x[0])} → {q(b[k])})\n"
            msgs.append(f"✅ DONE: {name(k)} is back in JOB\n{gain}Nothing to do now.")
            r.clear()
        elif r.get('out') and r.get('est') and r.get('sig') and not r.get('rx'):
            x = tx(r['sig'], ws[k])   # a sale first recorded without a price (paid in USDC/USDT): read it once more, quietly
            if x is not None:
                r['rx'] = 1
                if x and len(x) > 4 and x[4] > 1 and x[0] - x[1] > 0 and usd:
                    r.update(sp=x[4] / usd / (x[0] - x[1]), spu=x[4] / (x[0] - x[1])); r.pop('est', None)
        elif r.get('out') and not r.get('hit') and not r.get('ln') and ((r.get('spu') and lo_usd and lo_usd <= lvu(r)) or
                                                   (not r.get('spu') and r.get('sp') and pn and (pn <= level(r) or (usd and lo_usd and lo_usd / usd <= level(r))))):
            r['hit'] = True
            msgs.append(f"🎯 JOB IS AT YOUR BUY-BACK PRICE ({lcap(r)})\n"
                        f"Wallet: {name(k)}\n"
                        "If you placed the order: nothing to do.\n"
                        f"If you did not: buy JOB now with the {'USDC' if r.get('spu') else 'money'} from your sale.")
    if pend: set_lines(pend.pop())   # nothing was out before this run
    c15 = agg15(f5) if f5 else []
    mc_now = lo_usd * JOB_SUP if lo_usd else None   # judged on the low since the last check
    for k in (0, 1):
        r = s['w'].get(str(k), {}); ln = r.get('ln')
        if not (r.get('out') and ln): continue
        nb = len(ln['b'])
        for i, lv in enumerate(ln['b']):
            if i in ln['h'] or not mc_now or mc_now > lv: continue
            ln['h'].append(i)
            amt = 'the rest of the' if r.get('part') or (nb > 1 and len(ln['h']) == nb) else 'all the' if nb == 1 else f'{share(nb)} of the'
            msgs.append((f"🎯 BUY LINE {i+1} OF {nb}: JOB is at {fm(lv)}\n" if nb > 1 else f"🎯 JOB IS AT YOUR BUY LINE ({fm(lv)})\n")
                        + f"Wallet: {name(k)}\n"
                        "If your order is resting: nothing to do.\n"
                        f"If not: buy JOB now with {amt} {paid_of(r)} from your sale.")
        done = [x for x in c15[:-1] if x[0] + 900 > ln.get('t', 0)]   # 15-minute candles that closed after the lines were set
        if ln.get('c') and not ln.get('ch') and done and now - done[-1][0] < 2700 and done[-1][4] * JOB_SUP >= ln['c']:
            ln['ch'] = round(now)
            msgs.append(f"🟢 CHASE LINE: JOB closed above {fm(ln['c'])}\n"
                        f"Wallet: {name(k)}\n"
                        f"Buy JOB at market now with all the {paid_of(r)} it has left. Cancel its resting buys first.\n"
                        "Why: JOB kept rising without coming back to your buy lines.")
    held = any(s['w'].get(str(k), {}).get('out') and (s['w'][str(k)].get('ln') or {}).get('hold') for k in (0, 1))
    gcf = tc.get('go') or {}; hold_s = gcf.get('hold_h', 24) * 3600
    if go and gcf.get('on', True) is not False:
        s['go_t'] = round(now)
        outs_now = [k for k in (0, 1) if s['w'].get(str(k), {}).get('out')]
        why = (f"No 🔴 sell cards for the next {gcf.get('hold_h', 24):g} hours.\n"
               f"Why: {go['n']} wallets are buying JOB and only buying, {go['fresh']} of them newly made. Past runs started this way.")
        for k in outs_now:
            r = s['w'][str(k)]
            if r.get('rest'):
                msgs.append("🟢 GO: CANCEL YOUR SELL ORDER\n"
                            f"Wallet: {name(k)}\n"
                            "Cancel its resting sell now, so it keeps its JOB for the run.\n"
                            f"{why}")
                continue
            paid = 'USDC' if r.get('spu') else 'money' if r.get('est') or not r.get('sp') else 'SOL'
            msgs.append("🟢 GO: BUY BACK NOW\n"
                        f"Wallet: {name(k)}\n"
                        f"Buy JOB at market with all the {paid} from your sale. Cancel its limit order first.\n"
                        f"{why}")
        if not outs_now:
            msgs.append("🟢 GO: HOLD YOUR JOB\n"
                        "Both trading wallets are in JOB. Nothing to buy.\n"
                        f"{why}")
    go_on = bool(s.get('go_t')) and now - s['go_t'] < hold_s   # after a GO: no sell cards for a while
    if go_on or held: dump = None; fired = [x for x in fired if x != ('JOB', 'sell')]
    dcard = None   # the wallet told to sell on a bounce in a downtrend (this run)
    dcf = tc.get('dump') or {}
    if dump and tc.get('wallets') and dcf.get('on', True) is not False:
        dk = 1 if dcf.get('wallet', 1) else 0
        o = s['w'].get(str(1 - dk), {}); why = ''; go = True
        if o.get('out'):   # the other wallet is out: this one sells only above that sale
            if o.get('rest'): go = False   # one at a time: its sell order is still waiting
            elif not o.get('sp') or not pn: why = f"Only if JOB is above the price {name(1 - dk)} sold at.\n"
            elif pn < o['sp'] / (1 - cost): go = False
        if go and not s['w'].get(str(dk), {}).get('out') and dk not in empty and (b[dk] is None or b[dk] >= DUST):
            dcard = dk
            mc = lambda x: f'${x*JOB_SUP/1e6:.2f}M'
            extra = why
            if dump.get('heavy') and dump['heavy'] >= 1.5:
                extra += "⚠️ Riskier than usual: volume is heavy, so this bounce may keep running.\n"
            msgs.append("🔴 SELL NOW\n"
                        f"Wallet: {name(dk)}\n"
                        "Sell all its JOB.\n"
                        f"{extra}"
                        f"Good until {ct_hm(now + dcf.get('good_min', 45) * 60)}. After that, skip it.\n"
                        f"Why: JOB bounced {dump['up']*100:.0f}% in a downtrend ({mc(dump['lo'])} → {mc(dump['px'])}).")
    if ('JOB', 'sell') in fired:   # a STALLING alert: which wallet sells, if any
        outs = [k for k in (0, 1) if s['w'].get(str(k), {}).get('out')]
        # a wallet whose balance was not read this time counts as holding JOB unless it is known to be out
        ins = [k for k in (0, 1) if k not in outs and (b[k] is None or b[k] >= DUST) and k not in empty and k != dcard]
        m = re.search(r'Up (\d+)% off', next((a for a in al if a.startswith('🔻 JOB STALLING')), ''))
        strong = bool(m and int(m.group(1)) >= 30)
        until = f"Good until {ct_hm(now + (3600 if strong else 1200))}. After that, skip it."
        do = None
        if len(ins) == 2: do = (0, '')
        elif len(ins) == 1 and outs:
            o = s['w'][str(outs[0])]
            if o.get('rest'): msgs.append("⚪ NOTHING TO DO on this alert\n"
                                          f"{name(outs[0], True)} has a resting sell order waiting.")
            elif not o.get('sp') or not pn: do = (ins[0], f"Only if JOB is above the price {name(outs[0])} sold at.\n")
            elif pn >= o['sp'] / (1 - cost): do = (ins[0], '')
            else: msgs.append("⚪ NOTHING TO DO on this alert\n"
                              f"{name(outs[0], True)} is still waiting to buy back.")
        if do:
            msgs.append("🔴 SELL NOW\n"
                        f"Wallet: {name(do[0])}\n"
                        "Sell all its JOB.\n"
                        f"{do[1]}{until}\n"
                        "Why: JOB ran up and is stalling.")
    st['tw'] = seal(s, key)
    # The plan for the pair, in one place: where each wallet stands and what it does next. It goes under every card.
    sold_at = lambda r: mcu(gross(r)) if r.get('spu') else cap(r['sp'] / (1 - cost))
    outs = [k for k in (0, 1) if s['w'].get(str(k), {}).get('out')]
    parts = []; TW_LV.clear()
    for k in (0, 1):
        r = s['w'].get(str(k), {})
        ln = r.get('ln') if r.get('out') else None
        rem = open_lines(ln) if ln and not ln.get('ch') else []
        if rem and not go_on:
            TW_LV[ws[k]] = len(rem) / sum(JOB_SUP / x for x in rem)   # dollars a coin when the rest is split evenly over the open lines
        elif r.get('out') and r.get('sp') and not go_on and not ln:
            lv = lvu(r) if r.get('spu') else (level(r) * usd if usd else None)
            if lv: TW_LV[ws[k]] = lv
        if r.get('out') and r.get('rest'):
            parts.append(f"• {name(k)}: RESTING SELL ORDER. Its JOB sits in the order, so it is not in your coin total. "
                         + ('GO is on: cancel the order.' if go_on else 'Nothing to do until it sells.'))
        elif r.get('out'):
            if go_on: what = 'GO is on: buy back at market now.'
            elif ln and ln.get('ch'): what = 'Chase line passed: buy back at market now.'
            elif ln:
                what = (('Part bought back. ' if r.get('part') else '')
                        + (f"Buys back at {' and '.join(fm(x) for x in rem)}." if rem else 'All buy lines reached: buy back now if you have not.')
                        + (f" If JOB closes above {fm(ln['c'])}: buy back at market." if ln.get('c') else ''))
            else: what = ('Part bought back. ' if r.get('part') else '') + (f"Buys back at {lcap(r)}." if r.get('sp') else 'No buy-back price read.')
            parts.append(f"• {name(k)}: SOLD" + (f" at {sold_at(r)}. " if r.get('sp') else f" at {ct_hm(r['t'])}. ") + what)
        elif b[k] is None:
            parts.append(f"• {name(k)}: not read this time.")
        elif go_on:
            parts.append(f"• {name(k)}: HOLDING.")
        elif held:
            parts.append(f"• {name(k)}: HOLDING. No sell card for it until the other wallet is back in.")
        elif len(outs) == 1:
            o = s['w'][str(outs[0])]
            parts.append(f"• {name(k)}: HOLDING. " + ("No sell card for it while the other wallet's sell order waits." if o.get('rest') else
                                                       'Sells next, only if JOB is above ' + (f"{sold_at(o)}." if o.get('sp') else 'the other sale.')))
        else:
            parts.append(f"• {name(k)}: HOLDING.")
    resting = any(s['w'][str(k)].get('rest') for k in outs)
    todo = (f"GO is on until {ct_day(s['go_t'] + hold_s)}: no sell cards. A wallet that is out buys back at market." if go_on else
            'One at a time: when the sell order fills, I send its buy-back number. If a 🟢 GO card comes first, cancel the order.' if resting else
            'Nothing to sell. Each one buys back at its own price.' if len(outs) == 2 else
            'One at a time: the wallet that is out buys back first. No sell cards until then.' if held else
            'One at a time: the wallet that sold waits for its buy-back; the other sells only higher, on a 🔴 card.' if outs else
            'Next: a 🔴 SELL NOW card names ONE wallet. The other sells only if JOB goes higher after that.')
    return msgs, '📋 YOUR TWO TRADING WALLETS\n' + '\n'.join(parts) + '\n' + todo, all(x is not None for x in b)

def resting_orders(cfg, st, tx=job_tx, bal=job_bal):
    """The trading wallets whose JOB sits in a resting sell order, as [(label, coins)]. Where the wallet's order
    account is known (see order_cmd) the coins are read there, which also covers an order for part of the wallet and
    an order that has sold in part; otherwise from the tracker's sealed notes and the transaction that moved the coins
    out. Private: used only in the owner's holdings text, never printed."""
    tc = cfg.get('trade') or {}; ws = list(tc.get('wallets') or [])[:2]
    if len(ws) < 2: return []
    w = (unseal(st.get('tw') or '', _tw_key(cfg)) or {}).get('w') or {}
    va = (unseal(st.get('ok') or '', _tw_key(cfg)) or {}).get('va') or {}
    names = [str(x) for x in (tc.get('names') or [])[:2]]
    out = []
    for k in (0, 1):
        if va.get(str(k)):
            vj = bal(va[str(k)])
            if vj is not None:
                if vj >= 1: out.append((names[k] if len(names) == 2 and names[k] else f'wallet {k+1}', vj))
                continue
        r = w.get(str(k)) or {}
        if not (r.get('out') and r.get('rest') and r.get('sig')): continue
        x = tx(r['sig'], ws[k])
        if x and x[0] - x[1] > 0: out.append((names[k] if len(names) == 2 and names[k] else f'wallet {k+1}', x[0] - x[1]))
    return out

# ---- Order keeper: the price a resting sell order should stand at ---------------------------------------------------
def order_cmd(text):
    """A message to the bot about a resting sell order: "sell order <wallet name> <percent>" = that wallet's sell order
    stands <percent> above JOB's 6-hour low ("at <price>" after it = the price the order holds now); "sell orders"
    lists them; "sell orders off" forgets them all ("sell order <wallet name> off" one).
    "sell order <wallet name> vault <address>" = the account that holds this wallet's open orders at the order service,
    so an order for part of the wallet and a part fill can be read too.
    Returns None (not such a message), {'list': True}, {'off': True, 'who': text}, {'who': text, 'vault': address}
    or {'who': text, 'pct': 0.12, 'p': price|None}."""
    t = text.strip().lower().lstrip('/').split('@')[0]
    m = re.match(r'sell orders?\b(.*)$', t, re.S)
    if not m: return None
    rest = m.group(1).strip()
    if rest in ('', 'list', 'show'): return {'list': True}
    mv = re.search(r'\b(?i:vault)\s+([1-9A-HJ-NP-Za-km-z]{32,44})\s*$', text.strip())   # the address keeps its own letter case
    if mv: return {'who': re.sub(r'\s*\bvault\b.*$', '', rest, flags=re.S).strip(), 'vault': mv.group(1)}
    if re.search(r'\b(off|clear|none|remove|stop)\b', rest):
        return {'off': True, 'who': re.sub(r'\b(off|clear|none|remove|stop)\b', ' ', rest).strip()}
    price = None
    ma = re.search(r'\bat\s+\$?(\d*\.\d+)\s*$', rest)
    if ma: price = float(ma.group(1)); rest = rest[:ma.start()].strip()
    mp = re.search(r'(\d+(?:\.\d+)?)\s*%?\s*$', rest)
    if not mp or not 1 <= float(mp.group(1)) <= 60: return {'bad': True}
    return {'who': rest[:mp.start()].strip(), 'pct': float(mp.group(1)) / 100, 'p': price}

def order_keeper(cfg, st, px, f5, cmds, now, bal=job_bal, cash=None):
    """Keeps a resting sell order's price current. Each trading wallet can have a rule "its sell order stands N% above
    JOB's 6-hour low" (set with order_cmd; kept sealed, like the tracker's notes). While the tracker reads that wallet
    as a RESTING SELL ORDER, this works out the price the rule gives now (5-minute candle lows of the last 6 hours)
    and, when it differs from the price last given by "trade": {"keeper": {"move": 0.04}} (4%) or more and no card went
    out for that wallet in the last "gap_min" (30) minutes, sends one card with the new price to type.
    With the wallet's order account known (a "... vault <address>" message; the address is kept sealed), an order counts
    as waiting while that account holds JOB, so an order for only part of the wallet is kept too; and when such an
    order is gone from the account while the wallet holds dollars, the buy-back card goes out (the tracker sends it
    itself when a whole wallet was sold): the buy-back price is `back` (8%) under the order's price.
    Returns (private messages, what the owner's message did or None, how many wallets have a rule)."""
    tc = cfg.get('trade') or {}; ws = list(tc.get('wallets') or [])[:2]
    if len(ws) < 2: return [], None, 0
    kc = tc.get('keeper') or {}; move, gap = kc.get('move', 0.04), kc.get('gap_min', 30) * 60
    key = _tw_key(cfg); o = unseal(st.get('ok') or '', key) or {'v': 1, 'w': {}}
    va = o.setdefault('va', {})   # wallet number -> its order account
    cash = cash or stable_bal; back = tc.get('back', 0.08)
    tw = (unseal(st.get('tw') or '', key) or {}).get('w') or {}
    names = [str(x) for x in (tc.get('names') or [])[:2]]
    tag = lambda k: f'{ws[k][:4]}…{ws[k][-4:]}'
    name = lambda k: f'{names[k]} ({tag(k)})' if len(names) == 2 and names[k] else f'Wallet {k+1} ({tag(k)})'
    mcap = lambda p: f'${p*JOB_SUP/1e6:.3f}M'
    def who(text):   # which of the two wallets a message names: its label, "1"/"2", or the start of its address
        t = text.strip().lower()
        hit = [k for k in (0, 1) if (len(names) == 2 and names[k] and names[k].lower() == t) or t in (str(k + 1), f'wallet {k+1}') or (len(t) >= 4 and ws[k].lower().startswith(t))]
        return hit[0] if len(hit) == 1 else None
    six = [x[3] for x in (f5 or []) if x[0] >= now - 6 * 3600 and x[3]]
    lo = min(six) if len(six) >= 60 else None
    msgs, did = [], None
    show = lambda: '\n'.join(f"• {name(int(k))}: {r['pct']*100:g}% above the 6-hour low" + (f", price ⟦{p5(r['p'])}⟧ ({mcap(r['p'])})" if r.get('p') else '')
                             for k, r in sorted(o['w'].items())) or 'none'
    for c in [x for x in (order_cmd(t) for t in (cmds or [])) if x]:
        if c.get('list'):
            did = 'list'; msgs.append('✏️ YOUR SELL ORDER RULES\n' + show())
        elif c.get('vault'):
            k = who(c['who'])
            if k is None: did = 'not set'; msgs.append("⚪ ORDER ACCOUNT NOT SET: I could not tell which wallet"); continue
            va[str(k)] = c['vault']; did = 'set'
            msgs.append("✅ ORDER ACCOUNT NOTED\n"
                        f"Wallet: {name(k)}\n"
                        "I now read this wallet's open sell orders directly: an order for part of the wallet and a part fill are followed too.")
        elif c.get('off'):
            k = who(c['who']) if c['who'] else None
            if c['who'] and k is None: did = 'not set'; msgs.append("⚪ SELL ORDER RULE NOT CHANGED: I could not tell which wallet"); continue
            for j in ([str(k)] if k is not None else list(o['w'])): o['w'].pop(j, None)
            did = 'off'; msgs.append('✅ SELL ORDER RULES ' + ('REMOVED' if k is not None else 'CLEARED') + '\nNow:\n' + show())
        elif c.get('bad') or who(c['who']) is None:
            did = 'not set'
            msgs.append("⚪ SELL ORDER RULE NOT SET: I could not read it\n"
                        "Send it like this: ⟦sell order wallet 1 12⟧ (12% above the 6-hour low).")
        else:
            k = who(c['who']); p = c.get('p') or ((1 + c['pct']) * lo if lo else None)
            o['w'][str(k)] = {'pct': c['pct'], **({'p': p} if p else {})}
            did = 'set'
            msgs.append("✅ SELL ORDER RULE SET\n"
                        f"Wallet: {name(k)}\n"
                        f"Its sell order stands {c['pct']*100:g}% above JOB's 6-hour low."
                        + (f" Price now: ⟦{p5(p)}⟧ ({mcap(p)}).\n" if p else '\n')
                        + f"I send a card when that price moves {move*100:g}% or more.")
    for k, r in o['w'].items():
        t_rest = bool((tw.get(k) or {}).get('rest'))
        vj = bal(va[k]) if va.get(k) else None   # JOB inside this wallet's open sell orders (None: account not known, or not read)
        if va.get(k) and vj is None and not t_rest: continue   # not read this time: decide next run
        if vj is not None and vj >= DUST: r['vo'] = 1          # an order is open at the order account
        if not (vj >= DUST if vj is not None else t_rest):     # no sell order waiting for this wallet (the order account, when read, decides)
            if r.pop('vo', None) and r.get('p') and not (tw.get(k) or {}).get('out'):
                # an order for part of the wallet is gone from the order account: with dollars in the wallet, it filled
                left = cash(ws[int(k)])
                if left is None: r['vo'] = 1; continue   # dollars not read: decide next run
                if left >= 50:
                    bp = r['p'] * (1 - back)
                    msgs.append('🟢 YOUR SELL ORDER FILLED: PLACE YOUR BUY-BACK\n'
                                f"Wallet: {name(int(k))}\n"
                                f"Sold at about {mcap(r['p'])}.\n"
                                "Limit buy JOB with all the USDC from this sale.\n"
                                f"Price: ⟦{p5(bp)}⟧ (tap to copy)\n"
                                f"Market cap: ⟦{round(bp*JOB_SUP, -3):.0f}⟧ (tap to copy)\n"
                                "Then leave it. If a 🟢 GO card comes, buy back at market instead.")
            if did != 'set': r.pop('p', None)   # nothing to keep: start fresh next time
            r.pop('t', None); continue
        if not lo: continue
        num = (1 + r['pct']) * lo
        if not r.get('p'): r['p'] = num; continue   # first sight of the order: taken as placed at the rule's price
        if abs(num / r['p'] - 1) >= move and now - r.get('t', 0) >= gap:
            was = r['p']; r.update(p=num, t=round(now))
            msgs.append("✏️ EDIT YOUR SELL ORDER\n"
                        f"Wallet: {name(int(k))}\n"
                        f"New price: ⟦{p5(num)}⟧ (tap to copy)\n"
                        f"That is a market cap of {mcap(num)} (it was {mcap(was)}).\n"
                        f"Why: the 6-hour low moved to {mcap(lo)}, and this order stands {r['pct']*100:g}% above it.\n"
                        "In Jupiter: Your Limit Orders → Edit → type the price.")
    st['ok'] = seal(o, key)
    return msgs, did, len(o['w'])

# ---- Big JOB buyers -----------------------------------------------------------------------------------------------
def big_feed(min_usd):
    """Public JOB pool trades of min_usd or more, newest first (GeckoTerminal). None when not read."""
    net, pool, _ = GTP['JOB']
    d = get(f'https://api.geckoterminal.com/api/v2/networks/{net}/pools/{pool}/trades?trade_volume_in_usd_greater_than={min_usd:.0f}', tries=3)
    try:
        return [x['attributes'] for x in d['data']]
    except Exception:
        return None

def job_recv(sig):
    """Who ended up with the JOB in one pool buy: (wallet, JOB gained, JOB it held before). The sender shown in the
    trade feed can be a relayer, so the wallet is read from the transaction itself. None when it could not be read;
    () when the transaction failed or nobody gained JOB."""
    t, ok = sol_rpc('getTransaction', [sig, {'encoding': 'jsonParsed', 'maxSupportedTransactionVersion': 1, 'commitment': 'confirmed'}])
    if not ok or not t or not t.get('meta'): return None
    m = t['meta']
    if m.get('err'): return ()
    mint, pool = GTP['JOB'][2], GTP['JOB'][1]; pre, post = {}, {}
    for k, d in (('preTokenBalances', pre), ('postTokenBalances', post)):
        for b in m.get(k) or []:
            if b.get('mint') == mint and b.get('owner'):
                d[b['owner']] = d.get(b['owner'], 0.0) + float(b['uiTokenAmount']['uiAmount'] or 0)
    ch = {o: post.get(o, 0.0) - pre.get(o, 0.0) for o in set(pre) | set(post) if o != pool}
    if not ch: return ()
    w = max(ch, key=ch.get)
    return (w, ch[w], pre.get(w, 0.0)) if ch[w] > 0 else ()

def _bb_key(cfg):
    return hashlib.sha256(('big-buyers|' + json.dumps(cfg.get('mine') or cfg, sort_keys=True, separators=(',', ':'))).encode()).digest()

def ct_day(ts):
    """'Dec 23 9:29 PM' in Central for a unix time."""
    off = 5 if ct_now().endswith('CDT') else 6
    g = time.gmtime(ts - off * 3600)
    return time.strftime('%b ', g) + str(g.tm_mday) + ' ' + time.strftime('%I:%M %p', g).lstrip('0')

def big_buyers(cfg, st, px, al, now, feed=big_feed, recv=job_recv, bal=job_bal, last_out=last_job_out):
    """One wallet outside every watched list buying a lot of JOB in a single trade, and what it does afterwards.
    WATCH_CONFIG "big_buyers" is optional: {"on": false} turns it off; "min_usd" (2000) is the size of one buy;
    "sell_pct" (0.25) is the fall in the wallet's JOB that counts as selling; "days" (14) and "max" (12) bound the list.
    The first run only starts following the buyers of the last 24 hours, without a message for each.
    The followed wallets belong to other people; the list is kept sealed in the state (no address in the clear), the
    owner's own wallets and the watched bot and team lists are never added, and the log prints counts only."""
    bc = cfg.get('big_buyers') or {}
    if bc.get('on', True) is False: return None
    lim = float(bc.get('min_usd', 2000)); cut = float(bc.get('sell_pct', 0.25)); key = _bb_key(cfg)
    s = unseal(st.get('bb') or '', key)
    if s is None: s = {'v': 1, 'w': {}, 'seen': [], 't0': now}   # t0: buys before it are followed without a message
    mine = {w for ws in (cfg.get('mine') or {}).values() for w in ws} | set((cfg.get('trade') or {}).get('wallets') or [])
    known = set(cfg.get('meter') or []).union(*[set(ws) for ws in (cfg.get('bots') or {}).values()])
    jm = (px.get('JOB') or 0) * JOB_SUP / 1e6
    lab = lambda w: f'{w[:4]}…{w[-4:]}'
    new = again = sold = 0; t_start = time.time()
    tr = feed(lim)
    for a in sorted(tr or [], key=lambda a: a['block_timestamp']):
        try:
            if a['kind'] != 'buy' or float(a['volume_in_usd']) < lim: continue
            ts = calendar.timegm(time.strptime(a['block_timestamp'][:19], '%Y-%m-%dT%H:%M:%S')); usd = float(a['volume_in_usd'])
        except Exception:
            continue
        h = hashlib.sha256(a['tx_hash'].encode()).hexdigest()[:12]
        if h in s['seen']: continue
        old = ts < s['t0']
        if now - ts > (86400 if old else 6 * 3600): s['seen'].append(h); continue
        if time.time() - t_start > 25: break                 # the rest is read on the next run
        r = recv(a['tx_hash'])
        if r is None: continue                               # not read: try again next run
        s['seen'].append(h)
        if not r: continue
        w, got, had = r
        if w in mine or w in known: continue                 # never the owner's wallets, never a watched list
        rec = s['w'].get(w)
        if rec is None:
            s['w'][w] = {'t': ts, 'usd': round(usd), 'job': round(got), 'mc': round(usd / got * JOB_SUP) if got else 0, 'n': 1, 'last': round(had + got)}
            if old: s['w'][w]['bf'] = 1                       # followed from an older buy: its first balance read is silent
            else:
                new += 1
                al.append(f"🐳 JOB BIG BUY: ${usd:,.0f} in one buy ({got/1e6:.2f}M JOB) at {ct_hm(ts)}\n"
                          f"Wallet {lab(w)} · {'already held ' + format(had/1e6, '.2f') + 'M JOB' if had >= DUST else 'held no JOB before'} · JOB ${jm:.2f}M\n"
                          f"I will tell you when it sells.")
        else:
            rec['n'] += 1; rec['usd'] += round(usd); rec['job'] += round(got)
            rec['last'] = max(rec['last'], round(had + got))
            if not old:
                again += 1
                al.append(f"🐳 JOB BIG BUYER BOUGHT AGAIN: ${usd:,.0f} more ({got/1e6:.2f}M JOB) at {ct_hm(ts)}\n"
                          f"Wallet {lab(w)} · {rec['n']} big buys, ${rec['usd']:,.0f} in all · JOB ${jm:.2f}M")
    s['seen'] = s['seen'][-200:]
    # what the followed wallets hold now ('last' is the most JOB seen since the last message about the wallet)
    read = 0
    for w, rec in sorted(s['w'].items(), key=lambda x: -x[1]['t']):
        if time.time() - t_start > 50: break
        b = bal(w)
        if b is None: continue
        read += 1
        if rec.pop('bf', None):
            rec['last'] = round(b)
            if b < DUST: rec['gone'] = True                  # it was already out before it was followed
            continue
        if rec['last'] >= DUST and b < rec['last'] * (1 - cut):
            out = b < DUST; how = None
            try:
                mv = last_out(w, ACCTS.get(w))
                if mv: how = 'sold' if (mv[3] > 0.01 or (len(mv) > 5 and mv[5] > 1)) else 'left'
            except Exception:
                pass
            head = (('SOLD ALL' if out else f"SOLD {100 * (1 - b / rec['last']):.0f}%") if how != 'left'
                    else ('IS OUT (JOB left the wallet: sold for another coin, or moved)' if out else f"CUT {100 * (1 - b / rec['last']):.0f}% (JOB left the wallet: sold for another coin, or moved)"))
            al.append(f"🐳 JOB BIG BUYER {head}" + ('' if out else f" · {rec['last']/1e6:.2f}M → {b/1e6:.2f}M JOB") + '\n'
                      f"Wallet {lab(w)} · it bought ${rec['usd']:,.0f} at ${rec['mc']/1e6:.2f}M ({ct_day(rec['t'])})\n"
                      f"JOB ${jm:.2f}M now.")
            sold += 1; rec['last'] = round(b)
            if out: rec['gone'] = True
        elif b > rec['last']:
            rec['last'] = round(b)
    keep = sorted(((w, r) for w, r in s['w'].items() if not r.get('gone') and now - r['t'] <= float(bc.get('days', 14)) * 86400), key=lambda x: -x[1]['t'])
    s['w'] = dict(keep[:int(bc.get('max', 12))])
    st['bb'] = seal(s, key)
    return {'feed': tr is not None, 'followed': len(s['w']), 'read': read, 'new': new, 'again': again, 'sold': sold}

# ---- Short cards: what happened, what to do, what you have -----------------------------------------------------------
JUP = 'https://jup.ag/?tab=limit'
# answers to a message the owner sent: shown whole
REPLY = ('✅ LINES', '⚪ LINES', '✅ ALERT', '⚪ ALERT', '🔔 YOUR ALERT LINES', '✏️ YOUR SELL ORDER RULES', '✅ SELL ORDER RULE',
         '⚪ SELL ORDER RULE', '✅ ORDER ACCOUNT', '⚪ ORDER ACCOUNT')
# team and bot moves: nothing to act on, so they wait and go out together (see digest)
CHATTER = re.compile(r'^(🤖 JOB bots|🐳 JOB BIG BUY|📉 JOB TEAM SELLING METER|🟢 CHUMP .* BUY:|(⚠️|🟢) JOB .* (SELLING|BUYING): net)')

def capk(mc):
    """A market cap the short way: $917K, $1.23M."""
    return f'${mc/1e6:.2f}M' if mc >= 999500 else f'${mc/1e3:.0f}K'

def short_caps(text):
    """$0.917M -> $917K (how the owner reads JOB's market cap)."""
    return re.sub(r'\$0\.(\d{2,3})M\b', lambda m: f"${round(float('0.' + m[1]) * 1000)}K", text)

def jup_boxes(kind, wallet, pay=None, price=None, cap=None, amount=None, plain=False, whole=False):
    """Every box of Jupiter's order form for one step, in the form's own order, one a line, typed values
    tap-to-copy (the form keeps nothing between visits): the link, the wallet, both coins (JOB with its address), the
    order type, the amount (`plain` = just the number; `whole` = it is all the wallet has), the price with its market
    cap and the chart level where such an order fills, the expiry and what the button should say."""
    rows = ['Fill in the form (tap a value to copy it):' if kind in ('buy', 'sell') else 'In Jupiter (tap a value to copy it):',
            f"🔗 ⟦{JUP}⟧", f"• Wallet: {wallet}"]
    near = None
    try:   # an order fills past its price: a buy with the chart under it, a sell with the chart over it (see FILL_GAP)
        pv = float(re.sub('[⟦⟧]', '', price or ''))
        near = capk((pv / (1 + FILL_GAP['buy']) if kind == 'buy' else pv * (1 + FILL_GAP['sell'])) * JOB_SUP) if kind in ('buy', 'sell') else None
    except ValueError: pass
    at = f"• Price: {price}" + (f" (this is {cap}" + (f"; it fills when the chart is near {near})" if near else ')') if cap else '') if price else None
    if kind == 'buy':
        coin = pay if pay in ('SOL', 'USDC', 'USDT') else 'SOL or USDC, whichever the sale paid'
        how = (f"⟦{amount}⟧" if amount and plain else
               f"⟦{amount}⟧ (all the {coin} in this wallet" + (', less a little for fees)' if coin == 'SOL' else ')') if amount else
               'all of it but about 0.05 for fees' if coin == 'SOL' else 'MAX')
        rows += [f"• Sell: {coin}", f"• Receive: JOB ⟦{GTP['JOB'][2]}⟧", '• Type: Buy the Dip, then Switch', f"• Amount: {how}", at, '• Expiry: 1W',
                 '• The button should say: Place Buy the Dip']
    elif kind == 'sell':
        how = (f"⟦{amount}⟧" if amount and plain else
               f"⟦{amount}⟧ (all the JOB in this wallet; MAX gives the same)" if amount and whole else
               f"⟦{amount}⟧ (only the coins that came back. The rest of this wallet stays free, so do not tap MAX)" if amount else 'MAX')
        rows += [f"• Sell: JOB ⟦{GTP['JOB'][2]}⟧", f"• Receive: {pay or 'SOL'}", '• Type: Limit - Take Profit', f"• Amount: {how}", at, '• Expiry: 1W',
                 '• The button should say: Place Take Profit Sell']
    elif kind == 'edit':
        rows += ['• Your Limit Orders → Edit', at, '• If Edit is refused (the order is part filled): Cancel it, then place it again']
    elif kind == 'cancel':
        rows += ['• Your Limit Orders → Cancel']
    return '\n'.join(x for x in rows if x)

def brief(card):
    """One card as (what happened, what to do, the boxes of a Jupiter step or None), each built from the card's own
    text. `do` names the step, the wallet and the one number; it is '' when there is nothing to do, or starts with
    "nothing" when it says why."""
    L = [x for x in card.split('\n') if x.strip()]
    h = L[0]; w = next((x[8:] for x in L if x.startswith('Wallet: ')), '')
    ws = re.sub(r' \(\w{4}…\w{4}\)$', '', w)   # the wallet's name without its address
    body = [x for x in L[1:] if not x.startswith('Wallet: ')]
    g = lambda pat: (re.search(pat, card) or [None, None])[1]
    price = g(r'(?:Price|New price): (⟦[^⟧]+⟧)'); capn = g(r'Market cap: ⟦(\d+)⟧'); cap = capk(float(capn)) if capn else None
    paid = g(r'with all the (\w+)') or 'money'
    if h.startswith(('🟢 PLACE YOUR BUY-BACK', '🟢 YOUR SELL ORDER FILLED')):
        at = g(r'Sold at about (\$[\d.,]+[MK]?)')
        what = f"✅ SOLD: {w}" + (f"'s sell order filled at about {at}" if at else ' sold its JOB')
        num = f" · at {cap}" if cap else f" · at {price} SOL per JOB" if price else ''
        return what, f"place a buy order · {ws}{num}", jup_boxes('buy', w, paid, price, cap)
    if h.startswith('🟡 RESTING SELL ORDER'):
        return f"🟡 SELL ORDER PLACED: {w}'s JOB is in a resting sell order", 'nothing. I send the buy-back number when it sells.', None
    if h.startswith('⚪ CHECK:'):
        return h, 'open that wallet and check it: I could not read a sale price, so I have no buy-back price.', None
    if h.startswith('✅ DONE:'):
        trip = next((x for x in body if x.startswith('This trip: ')), '')
        return '✅ BOUGHT BACK: ' + h[len('✅ DONE: '):] + (' · t' + trip[1:] if trip else ''), '', None
    if h.startswith('✅ SELL ORDER ENDED'):
        return h + ' (cancelled, or it ran out)', '', None
    if h.startswith('✅ PART DONE:'):
        return '✅ PART BOUGHT BACK: ' + h[len('✅ PART DONE: '):], 'nothing. The rest of its money waits at its next buy line.', None
    if h.startswith('🎯'):
        tail = body[-1].split(': ', 1)[-1] if body else 'buy JOB now with the money from your sale.'
        return h + (f' · {w}' if w else ''), f"if your buy order is resting: nothing. If it is not: {tail}", None
    if h.startswith('🟢 CHASE LINE'):
        return h + (f' · {w}' if w else ''), f"cancel its resting buys, then buy JOB at market with all the {paid} it has left · {ws}", jup_boxes('cancel', w)
    if h.startswith('🟢 GO:'):
        why = g(r'Why: (\d+ wallets are buying JOB and only buying, \d+ of them newly made)')
        what = '🟢 GO: ' + (why if why else 'a run may be starting')
        if 'CANCEL YOUR SELL ORDER' in h: return what, f"cancel the sell order · {ws} (it then keeps its JOB for the run)", jup_boxes('cancel', w)
        if 'BUY BACK NOW' in h: return what, f"cancel its limit order, then buy JOB at market with all the {paid} · {ws}", jup_boxes('cancel', w)
        return what, f"nothing. Hold your JOB: no sell cards for the next {g(r'next ([\d.]+) hours') or '24'} hours.", None
    if h.startswith('🔴 SELL NOW'):
        why = (g(r'Why: (.+)') or 'JOB is at a sell point').rstrip('.')
        only = g(r'(Only if JOB is above [^.\n]+)\.'); until = g(r'(Good until [^.\n]+)\.')
        what = '🔴 SELL SIGNAL: ' + why + (' · ⚠️ heavy volume, riskier than usual' if '⚠️ Riskier' in card else '')
        return what, (f"sell all its JOB · {ws}" + (', o' + only[1:] if only else '') + (f". {until}; after that, skip it." if until else '')), None
    if h.startswith('⚪ NOTHING TO DO'):
        return '⚪ ' + (body[0] if body else h[2:]), '', None
    if h.startswith('✏️ EDIT YOUR SELL ORDER'):
        lo = g(r'6-hour low moved to (\$[\d.]+M)'); to = g(r'market cap of (\$[\d.]+M)'); was = g(r'it was (\$[\d.]+M)')
        return (f"✏️ JOB's 6-hour low moved" + (f' to {lo}' if lo else ''),
                f"edit the sell order · {ws}" + (f" · to {to}" + (f" (it was {was})" if was else '') if to else ''),
                jup_boxes('edit', w, None, price, to))
    if h.startswith('🔔 YOUR ALERT:'):
        m = re.match(r'🔔 YOUR ALERT: (\w+) (dropped|rose) to (\$[\d.]+M)', h)
        t = re.search(r'(?:High|Low) \$[\d.]+M at about ([\d:]+ [AP]M)\. Now (\$[\d.]+M)', card); now_ = g(r'Now (\$[\d.]+M)')
        if m and t:   # it touched the line between two checks and is back on the other side
            return f"🔔 YOUR LINE: {m[1]} {'dipped to' if m[2] == 'dropped' else 'touched'} {m[3]} at {t[1]}, then came back to {t[2]}", '', None
        if m: return f"🔔 YOUR LINE: {m[1]} is {'under' if m[2] == 'dropped' else 'over'} {m[3]}" + (f" (now {now_})" if now_ else ''), '', None
        return h, '', None
    if h.startswith('🔔 JOB TOUCHED THE SELL NUMBER'):
        return h, 'nothing if your sell order rests at this number: it fills by itself, and I send the buy-back number when it does.', None
    if h.startswith(('💰', '🛒', '⚖️ REBALANCE', '🚀 JOB PUMP MODE ON')) and '). ' in h:
        what, do = h.split('). ', 1)
        return what + ')', do[0].lower() + do[1:], None
    m = re.match(r'(?:🔻|🟢|⚠️) (\w+) (STALLING|QUIET BOTTOM\?|BOUNCE ON VOLUME)', h)
    if m:   # a buying/selling-pressure signal: what the price did in plain words, then what the test of past cases found
        odds = g(r'(?:Test|Weak signal): ([^\n]+?)\.?(?: Buy back in pieces\.)?$')
        r = re.search(r'\(([\d.]+)x normal\)\. Low (\$[\d.]+M) at ([\d:]+ [AP]M), now (\$[\d.]+M)', card)
        if m[2] == 'BOUNCE ON VOLUME' and r:
            what = f"⚠️ {m[1]} bounced off its low on heavy buying: {r[2]} at {r[3]} → {r[4]} now ({r[1]}x normal volume)"
        else:
            what = (f"🔻 {m[1]} is stalling: buying has dropped" if m[2] == 'STALLING' else f"🟢 {m[1]} may have found a quiet bottom: selling has dropped"
                    if m[2] == 'QUIET BOTTOM?' else h) + (' · ' + L[1][0].lower() + L[1][1:] if len(L) > 1 else '')
        return what + (f"\n📊 Past cases like this: {odds}" if odds else ''), '', None
    if len(L) > 1 and len(L[1]) <= 80 and not L[1].startswith(('Test:', 'Why:')): h += ' · ' + L[1][0].lower() + L[1][1:]
    return (h if len(h) <= 170 else h.split('. ')[0] + '.'), '', None

_q = lambda x: f'{x/1e6:.2f}M' if x >= 1e6 else f'{x/1e3:.0f}K'   # a coin count the short way

def waiting_line(orders):
    """The owner's resting orders in one line (see open_orders), or None when there are none."""
    sells = [o for o in orders if o[1] == 'sell']; buys = [o for o in orders if o[1] == 'buy']
    sol = sum(o[3] for o in buys if o[2] == 'SOL'); usd = sum(o[3] for o in buys if o[2] == 'USD')
    cash = ' + '.join(x for x in ((f"{sol:.2f} SOL" if sol >= 0.01 else ''), (f"${usd:,.0f}" if usd >= 1 else '')) if x)
    parts = [x for x in ((f"{len(sells)} sell order{'s' * (len(sells) > 1)} ({_q(sum(o[3] for o in sells))} JOB)" if sells else ''),
                         (f"{len(buys)} buy order{'s' * (len(buys) > 1)} ({cash})" if buys else '')) if x]
    return ('📋 Still waiting: ' + ' · '.join(parts)) if parts else None

# ---- The owner's resting orders with their prices: where each one sits and when it really fills ------------------------
# An order's price is what the owner pays or gets after the pool's fees and the push of the order itself, so it does not
# fill when the chart touches it: a buy fills with the chart about this far UNDER its price, a sell about this far OVER
# (measured on fills; trade.fill_gap overrides). The order service keeps prices off the chain, so they are noted here.
FILL_GAP = {'buy': 0.028, 'sell': 0.012}
ORD = []   # this run's resting orders as plain facts, set by orders_run for orders_card (memory only: never saved or printed)
JUP_FEE = 0.003   # the order service's own cut of a fill, about
NEAR_GAP = 3600   # seconds between two "not filled" notes about the same order

def _cap_px(tok):
    """A JOB price from a price ('0.000913') or from a market cap ('855k', '$950K', '1.02m', '950000'). None if unreadable."""
    t = str(tok).strip().lower().lstrip('$').replace(',', '')
    try:
        v = float(t[:-1]) * (1e3 if t[-1] == 'k' else 1e6) if t[-1:] in ('k', 'm') else float(t)
    except ValueError:
        return None
    return v if 0 < v < 1 else v / JOB_SUP if v >= 1000 else None

def price_cmd(text):
    """"price <wallet name> sell|buy <price>" notes the price of that wallet's resting orders of that side; several orders:
    one "<price>:<amount>" each, then ":<hours until it ends>" and ":<coin it pays or gets>" when wanted. A price may
    be a market cap ("855k"). "price <wallet name> sell off" forgets them. "orders" asks for the list.
    Returns None (not such a message), {'list': True}, {'bad': True}, {'who', 'side', 'off': True}
    or {'who', 'side', 'notes': [[price, amount | None, hours | None, coin | None]]}."""
    t = text.strip().lower().lstrip('/').split('@')[0]
    if t.rstrip('?') in ('orders', 'my orders', 'order', 'open orders'): return {'list': True}
    m = re.match(r'price\s+(.+?)\s+(sell|buy)s?\b(.*)$', t, re.S)
    if not m: return None
    who, side, rest = m.group(1).strip(), m.group(2), m.group(3).split()
    if rest and rest[0] in ('off', 'clear', 'none'): return {'who': who, 'side': side, 'off': True}
    notes = []
    for tok in rest[:4]:
        a = tok.split(':'); px_ = _cap_px(a[0])
        try: amt = float(a[1]) if len(a) > 1 and a[1] else None; hrs = float(a[2]) if len(a) > 2 and a[2] else None
        except ValueError: return {'bad': True}
        if not px_: return {'bad': True}
        notes.append([px_, amt, hrs, a[3].upper() if len(a) > 3 and a[3] in ('sol', 'usdc', 'usdt') else None])
    return {'who': who, 'side': side, 'notes': notes} if notes else {'bad': True}

def check_cmd(text):
    """"check 870k" (or a price; "buy" or "sell" after it when wanted): where an order typed at that price would fill.
    Returns None (not such a message) or {'px': price | None, 'side': 'buy' | 'sell' | None}."""
    m = re.match(r'check\s+\$?\s*([\d.,]+\s*[km]?)\s*(buy|sell)?', text.strip().lower().lstrip('/'))
    return {'px': _cap_px(m.group(1).replace(' ', '')), 'side': m.group(2)} if m else None

def _notes(st, key):
    """The sealed price notes: per trading wallet and side ('0s', '1b') a list of {'p' price, 'a' amount when placed,
    'e' when it ends, 'c' coin, 'r' what was left at the last look, 'nm' and 'x' = which notes were already sent}."""
    d = unseal(st.get('ol') or '', key) or {'v': 1}
    d['n'] = {k: [n if isinstance(n, dict) else {'p': n[0], 'a': n[1], 'e': n[2]} for n in v] for k, v in (d.get('n') or {}).items()}
    return d

def price_notes(cfg, st, cmds, px, now):
    """Takes the owner's "price ..." messages into the sealed notes. Returns (the reply or None, how many prices are noted)."""
    tc = cfg.get('trade') or {}; names = [str(x) for x in (tc.get('names') or [])[:2]]
    key = _tw_key(cfg); d = _notes(st, key); said = []
    for t in cmds or []:
        c = price_cmd(t)
        if not c or c.get('list'): continue
        k = next((i for i, nm in enumerate(names) if c.get('who') and (nm.lower().startswith(c['who']) or c['who'].startswith(nm.lower()))), None)
        cur = px.get('JOB')
        if c.get('bad') or k is None or (c.get('notes') and cur and any(not 0.3 * cur <= n[0] <= 4 * cur for n in c['notes'])):
            said.append('⚪ ORDER PRICE NOT NOTED: I could not read that. Send it like: price ' + (names[1].lower() if len(names) == 2 else 'wallet name')
                     + ' buy 855k'); continue
        if c.get('off'): d['n'].pop(f"{k}{c['side'][0]}", None); said.append(f"✅ ORDER PRICE FORGOTTEN: {names[k]}, {c['side']} orders"); continue
        d['n'][f"{k}{c['side'][0]}"] = [{'p': n[0], 'a': n[1], 'e': (now + n[2] * 3600) if n[2] else None, 'c': n[3], 't': now} for n in c['notes']]
        said.append(f"✅ ORDER PRICE NOTED: {names[k]}, {c['side']} " + ' and '.join(capk(n[0] * JOB_SUP) for n in c['notes']))
    st['ol'] = seal(d, key)
    return ('\n'.join(said[-4:]) or None), sum(len(v) for v in d['n'].values())

def orders_run(cfg, st, bal, px, now, live=True, f5=None, since=600, traded=()):
    """The owner's resting orders: (the lines for the cards or None, cards about them, what this run's trades filled).
    The lines, nearest to filling first: what waits, the chart level where it really fills and how far that is from
    now, and the price the owner typed. Orders of one wallet, side and price are one line; an order ending within a
    day gets a line; an order with no noted price says so. Each order on the chain takes the note whose amount at the
    last look is nearest above its own; a note whose order is gone is dropped (when `live`): at once when a trade of
    this run explains it (`traded` = this run's own trades as (wallet name, 'sold' | 'bought')), else at the second
    look without it.
    The cards (only with `f5`, the 5-minute candles): the chart passed an order's typed price and it did not fill
    (once, armed again 3% away, and not more than once an hour); an order ends within 3 hours (and the evening before, when it ends by the next
    morning), with the boxes to place it again; an order is gone though nothing was traded.
    Private text: Telegram only, never printed."""
    tc = cfg.get('trade') or {}; ws = list(tc.get('wallets') or [])[:2]; cur = px.get('JOB'); ORD.clear()
    if len(ws) < 2 or not bal or not cur: return None, [], []
    key = _tw_key(cfg); va = (unseal(st.get('ok') or '', key) or {}).get('va') or {}
    d = _notes(st, key); gap = dict(FILL_GAP, **(tc.get('fill_gap') or {}))
    names = [str(x) for x in (tc.get('names') or [])[:2]]
    amt_s = lambda kind, a: f"{_q(a)} JOB" if kind == 'JOB' else f"{a:.2f} SOL" if kind == 'SOL' else f"${a:,.0f}"
    lvl = lambda side, p_: p_ / (1 + gap['buy']) if side == 'buy' else p_ * (1 + gap['sell'])
    off = 5 if ct_now().endswith('CDT') else 6; hour = lambda t: time.gmtime(t - off * 3600).tm_hour
    ref = lambda n: n['r'] if n.get('r') is not None else n.get('a')
    def again(k, nm, side, kind, a, n):                                        # the boxes to place an order again
        wal = f'{nm} ({ws[k][:4]}…{ws[k][-4:]})'; mark, cap = f"⟦{p5(n['p'])}⟧", capk(n['p'] * JOB_SUP)
        if side == 'buy': return jup_boxes('buy', wal, 'SOL' if kind == 'SOL' else 'USDC', mark, cap, f"{a:.2f}" if kind == 'SOL' else f"{a:.0f}", plain=True)
        return jup_boxes('sell', wal, n.get('c') or 'the same coin as before (SOL or USDC)', mark, cap, str(math.floor(a)), plain=True)
    rows = []; cards = []; done = []
    for k in (0, 1):
        v = bal.get(va.get(str(k)) or '')
        nm = names[k] if len(names) == 2 and names[k] else f'wallet {k+1}'
        if v is None:                                                          # this wallet's orders were not read: its notes stay
            ORD.append({'k': k, 'nm': nm, 'side': 'unread', 'far': 9.0}); continue
        for side in ('sell', 'buy'):
            real = sorted(((kind, a) for kind, a in v.get('ord') or [] if (kind == 'JOB') == (side == 'sell')), key=lambda x: -x[1])
            nk = f'{k}{side[0]}'; notes = list(d['n'].get(nk) or []); used = []; got = []
            did = any(kd == ('sold' if side == 'sell' else 'bought') and (str(w_).lower() == nm.lower() or str(w_).lower().startswith(nm.lower() + ' ('))
                      for w_, kd in traded)                                    # fills() names a wallet with its address ends after the name
            for kind, a in real:
                fit = sorted((n for n in notes if not any(n is u for u in used) and (ref(n) is None or ref(n) >= a * 0.999)),
                             key=lambda n: (ref(n) is None, (ref(n) or 0) - a))
                n = fit[0] if fit else None
                if n is not None:
                    used.append(n)
                    if n.get('r') and a < n['r'] * 0.999:
                        done.append(f"◐ PART FILLED: {side.upper()} · {nm}, typed {capk(n['p'] * JOB_SUP)}: {amt_s(kind, a)} still waiting of {amt_s(kind, n['r'])}")
                    n['r'] = a; n['k'] = kind; n['g'] = 0
                got.append((kind, a, n))
            keep = list(used)
            for n in [n for n in notes if not any(n is u for u in used)]:      # its order is not there
                kind = n.get('k') or ('JOB' if side == 'sell' else 'SOL'); left = ref(n)
                if did:
                    if left: done.append(f"✅ FILLED: {side.upper()} {amt_s(kind, left)} · {nm}, typed {capk(n['p'] * JOB_SUP)}")
                elif not n.get('g'):
                    n['g'] = 1; keep.append(n)                                 # one look without it is not enough
                elif f5 is not None and n.get('r'):
                    cards.append((f"⚪ ORDER NO LONGER WAITING: {side.upper()} {amt_s(kind, n['r'])} · {nm}, typed {capk(n['p'] * JOB_SUP)}. "
                                  'It ended or was cancelled without filling. ' + ('The coins are' if side == 'sell' else 'The cash is') + ' back in the wallet.',
                                  f"place it again if you still want it · {nm} · at {capk(n['p'] * JOB_SUP)}", again(k, nm, side, kind, n['r'], n)))
            if live: d['n'][nk] = keep
            for p_ in sorted({round(n['p'], 9) if n else None for _, _, n in got}, key=lambda x: (x is None, x)):
                grp = [(kind, a, n) for kind, a, n in got if (round(n['p'], 9) if n else None) == p_]
                kinds = sorted({g[0] for g in grp})
                what = ' + '.join(amt_s(kd, sum(a for kk, a, _ in grp if kk == kd)) for kd in kinds)
                if len(grp) > 1 and len(kinds) == 1: what += ' (' + ' + '.join(amt_s(kinds[0], a).split(' ')[0] for _, a, _ in grp) + ')'
                head = ('🟢 BUY ' if side == 'buy' else '🔴 SELL ') + what + f' · {nm}: '
                if p_ is None:
                    ORD.append({'k': k, 'nm': nm, 'side': side, 'what': what, 'n': len(grp), 'p': None, 'fill': None, 'far': 9.0, 'there': False, 'ends': []})
                    rows.append((9.0, head + f"price not noted. Send: price {nm.lower()} {side} and the market cap you typed")); continue
                fill = lvl(side, p_); far = fill / cur - 1
                there = far >= 0 if side == 'buy' else far <= 0
                ORD.append({'k': k, 'nm': nm, 'side': side, 'what': what, 'n': len(grp), 'p': p_, 'fill': fill, 'far': far, 'there': there, 'ends': []})
                dist = 'the chart is there now' if there else f"{abs(far) * 100:.1f}% {'under' if side == 'buy' else 'over'} now"
                rows.append((abs(far), head + f"fills when the chart is near {capk(fill * JOB_SUP)} ({dist}) · you typed {capk(p_ * JOB_SUP)}"))
                for kind, a, n in grp:
                    left = (n.get('e') or 0) - now
                    if 0 < left < 86400:
                        ORD[-1]['ends'].append((amt_s(kind, a), left))
                        rows.append((abs(far) + 1e-6, f"⏳ The {amt_s(kind, a)} {side} order ends in " + (f"{left / 3600:.0f}h" if left >= 5400 else f"{left / 60:.0f} min")))
                    soon = 0 < left <= 3 * 3600; eve = 0 < left <= 14 * 3600 and hour(now) >= 20 and hour(n['e']) < 10 if n.get('e') else False
                    if f5 is not None and ((soon and n.get('x', 0) < 2) or (eve and not n.get('x'))):
                        n['x'] = 2 if soon else 1
                        cards.append((f"⏳ ORDER ENDS SOON: {side.upper()} {amt_s(kind, a)} · {nm}, typed {capk(p_ * JOB_SUP)}, ends about {ct_hm(n['e'])}. "
                                      f"After that nothing is waiting to {side} there.",
                                      f"place it again for 1 week · {nm} · at {capk(p_ * JOB_SUP)}",
                                      'First cancel the old one: Your Limit Orders → Cancel (or let it end). Then:\n' + again(k, nm, side, kind, a, n)))
                if f5 is None: continue
                t0 = max(now - since - 300, max((n.get('t') or 0) for _, _, n in grp))   # the candles since the last look, and since the note
                cs = [y for y in f5 if y[0] >= t0 - 300]
                ext = (min(((y[3], y[0]) for y in cs if y[3]), default=None) if side == 'buy' else max(((y[2], y[0]) for y in cs if y[2]), default=None))
                passed = bool(ext) and (ext[0] <= p_ if side == 'buy' else ext[0] >= p_)
                flag = any(n.get('nm') for _, _, n in grp)
                quiet = now - max((n.get('nt') or 0) for _, _, n in grp) < NEAR_GAP     # one such note an hour for an order is enough
                if passed and not flag and not did and not quiet:
                    for _, _, n in grp: n['nm'] = 1; n['nt'] = now
                    deep = ext[0] <= fill if side == 'buy' else ext[0] >= fill
                    went = f"JOB {'dipped' if side == 'buy' else 'rose'} to {capk(ext[0] * JOB_SUP)} at {ct_hm(ext[1])}"
                    cards.append(((f"🟡 NOT FILLED YET: {went}, past the level where your {nm} {side} usually fills ({capk(fill * JOB_SUP)}). It is still waiting." if deep else
                                   f"🟡 NOT FILLED, AS EXPECTED: {went}. Your {nm} {side} needs the chart near {capk(fill * JOB_SUP)} "
                                   f"(you typed {capk(p_ * JOB_SUP)}). It is still waiting."), '', None))
                elif flag and (cur >= 1.03 * p_ if side == 'buy' else cur <= 0.97 * p_):
                    for _, _, n in grp: n['nm'] = 0
    if live:
        d['n'] = {a: b for a, b in d['n'].items() if b}
        st['ol'] = seal(d, key)
    return ('\n'.join(r for _, r in sorted(rows, key=lambda x: x[0])) or None), cards, done

def order_block(cfg, st, bal, px, now, live=True):
    """Only the lines of orders_run."""
    return orders_run(cfg, st, bal, px, now, live)[0]

def orders_card(cfg, bal):
    """The owner's resting orders for the holdings card and the "orders" reply (from ORD, set by orders_run in this
    run): sells, then buys, nearest to filling first, numbered, one fact a line: who sells what, the chart level where
    it fills and the price typed, when it ends, and what follows its fill. A sell is followed by its buy-back, typed
    `back` (8%) under the sell's typed price: about the number its fill card will carry. It always says whether a buy
    order exists, and names a trading wallet that holds cash with no buy order. Private text: never printed."""
    tc = cfg.get('trade') or {}; ws = list(tc.get('wallets') or [])[:2]
    if len(ws) < 2 or not bal: return None
    names = [str(x) for x in (tc.get('names') or [])[:2]]
    nm = lambda k: names[k] if len(names) == 2 and names[k] else f'wallet {k+1}'
    back = tc.get('back', 0.08); gap = dict(FILL_GAP, **(tc.get('fill_gap') or {})); cap = lambda x: capk(x * JOB_SUP)
    ends = lambda left: f"{left / 3600:.0f}h" if left >= 5400 else f"{left / 60:.0f} min"
    has = {sd: any(o['side'] == sd for o in ORD) for sd in ('sell', 'buy')}
    unread = [o['nm'] for o in ORD if o['side'] == 'unread']   # a wallet whose orders were not read: say so, and claim nothing about it
    idle = []
    for k in (0, 1):   # cash in a trading wallet that no buy order is using
        if any(o['k'] == k and o['side'] == 'buy' for o in ORD): continue
        w = bal.get(ws[k]) or {}; usd = w.get('USD') or 0; sol = (w.get('SOL') or 0) + (w.get('WSOL') or 0)
        cash = ' + '.join(x for x in ((f"${usd:,.0f}" if usd >= 10 else ''), (f"{sol:.2f} SOL" if sol >= 1 else '')) if x)
        if cash: idle.append(f"• {nm(k)} holds {cash} with no buy order")
    out = [f"⚪ {x}'s orders were not read this time. Tap Orders in a few minutes." for x in unread]
    if not (has['sell'] or has['buy']) and not unread: out.append('\n'.join(['📋 ORDERS: none waiting right now.'] + idle))
    for side, mark, verb in (('sell', '🔴', 'sells'), ('buy', '🟢', 'buys with')):
        mine = sorted((o for o in ORD if o['side'] == side), key=lambda o: abs(o['far']))
        if not mine:
            if unread or not (has['sell'] or has['buy']): continue
            if side == 'buy':
                out.append('\n'.join(['🛒 BUY ORDERS: none right now.'] + idle
                                     + (['When a sell fills, I send the exact steps for its buy-back.'] if has['sell'] else [])))
            elif has['buy']: out.append('🔴 SELL ORDERS: none right now.')
            continue
        cnt = sum(o['n'] for o in mine)   # orders of one wallet at one price are one numbered entry
        rows = [f"{mark} {cnt} {side.upper()} ORDER{'S' * (cnt > 1)}" + (' (nearest first)' if len(mine) > 1 else '')]
        for i, o in enumerate(mine):
            if i: rows.append('')
            rows.append(f"{i + 1}. {o['nm']} {verb} {o['what']}")
            if o['p'] is None:
                rows.append(f"Price not noted. Send: price {o['nm'].lower()} {side} and the market cap you typed"); continue
            rows.append(f"Fills near {cap(o['fill'])} (" + ('the chart is there now' if o['there'] else f"{o['far'] * 100:+.1f}%") + f") · you typed {cap(o['p'])}")
            for what, left in o['ends']:
                rows.append((f"⏳ The {what} part ends" if o['n'] > 1 else '⏳ Ends') + f" in {ends(left)} if it does not fill")
            if side == 'sell':
                b = o['p'] * (1 - back)
                rows.append(f"After it fills: buy back with the chart near {cap(b / (1 + gap['buy']))} (you type about {cap(b)})")
            else: rows.append('After it fills: I send its next sell number.')
        out.append('\n'.join(rows))
        if side == 'buy' and idle: out.append('\n'.join(idle))
    return '\n\n'.join(out) or None

def far_lines(cfg, st, px, job_all=None):
    """The owner's far alert lines (config "sells" and armed "rebuys": alerts only, no order rests there), next first:
    how far each is and, for JOB, the share of the whole position the config gives it ("slices"), worked out on ALL
    the owner's JOB today (`job_all`, coins in orders included). Levels and shares come from the private config.
    Private text: never printed."""
    rows = []
    for n in ('JOB', 'CHUMP'):
        if not px.get(n): continue
        s, r = (cfg.get('sells') or {}).get(n, []), (cfg.get('rebuys') or {}).get(n, [])
        sl = ((cfg.get('slices') or {}).get(n) or []) if n == 'JOB' else []
        hit, rb = st.get('hit', {}).get(n, []), st.get('rb', {}).get(n, [])
        away = lambda lv: f"({(lv / px[n] - 1) * 100:+.0f}%)"
        gone = sum(sl[i] for i in hit if i not in rb and i < len(sl))
        base = job_all / (1 - gone) if job_all and gone < 0.95 else None
        first = True
        for i, lv in enumerate(s):
            if i in hit: continue
            share = ''
            if i < len(sl):
                share = f": sell {sl[i]:.0%}" + (' of all your JOB' if first else '') + (f" ({_q(sl[i] * base)} today)" if base else '')
            elif first: share = ': sell alert'
            rows.append(f"• {n} {capk(lv * SUP[n])} {away(lv)}" + share); first = False
            if n != 'JOB': break                                   # the coin that is not traded: its next line only
        armed = [r[i] for i in range(len(r)) if i in hit and i not in rb]
        if armed: rows.append(f"• {n} {capk(max(armed) * SUP[n])} {away(max(armed))}: buy-back alert")
    return '\n'.join(['🚀 FAR ALERT LINES (alerts only, not orders)'] + rows) if rows else None

def check_reply(cfg, st, c, px):
    """The answer to "check <price>": the chart level where an order typed at that price fills, and for a buy what
    each waiting sale would end with (see tally); for a sell, where its buy-back would sit. Private text."""
    cur = px.get('JOB'); p_ = c.get('px'); pj = PAIR.get('JOB') or {}
    if not p_ or not cur or not 0.2 * cur <= p_ <= 5 * cur:
        return '⚪ CHECK: I could not read that. Send it like: check 870k'
    tc = cfg.get('trade') or {}; gap = dict(FILL_GAP, **(tc.get('fill_gap') or {})); names = [str(x) for x in (tc.get('names') or [])[:2]]
    side = c.get('side') or ('buy' if p_ <= cur else 'sell'); cap = lambda x: capk(x * JOB_SUP)
    fill = p_ / (1 + gap['buy']) if side == 'buy' else p_ * (1 + gap['sell']); far = fill / cur - 1
    there = far >= 0 if side == 'buy' else far <= 0
    rows = [f"🔎 CHECK: a {side.upper()} order typed at {cap(p_)}",
            f"• It fills when the chart is near {cap(fill)} (" + ('the chart is there now' if there else f"{abs(far) * 100:.1f}% {'under' if side == 'buy' else 'over'} now") + ').']
    if side == 'buy':
        pots = _ledger(st, _tw_key(cfg)).get('p') or {}
        solusd = float(pj['priceUsd']) / float(pj['priceNative']) if pj.get('priceNative') else None
        for ks in sorted(pots):
            q = pots[ks]; cash = q['u'] + (q['s'] * solusd if solusd else 0)
            if cash < 5: continue
            back = q['y'] + cash / p_ * (1 - JUP_FEE); nm = names[int(ks)] if len(names) == 2 and ks in ('0', '1') else f'wallet {int(ks) + 1}'
            rows.append(f"• {nm}: your waiting cash would buy about {_q(cash / p_ * (1 - JUP_FEE))} JOB. You sold {_q(q['j'])}, so that round trip would end "
                        f"{_gq(back - q['j'])} JOB ({(back / q['j'] - 1) * 100:+.1f}%).")
        if len(rows) == 2: rows.append('• No sale is waiting for a buy-back right now.')
    else:
        b = p_ * 0.92; bf = b / (1 + gap['buy'])
        rows.append(f"• A buy-back typed 8% lower is {cap(b)}. That one fills with the chart near {cap(bf)}, so the chart has to fall about "
                    f"{(1 - bf / fill) * 100:.0f}% after the sell fills.")
    rows.append('These are estimates from your last fills.')
    return '\n'.join(rows)

def money_parts(info):
    """The owner's money as the parts that add up to it: ([(dollars, what)], total). Each part is rounded to a dollar
    first, so the list always adds up to the total that every card shows."""
    job, chump = info.get('job') or (0, 0), info.get('chump') or (0, 0)
    m3 = lambda x: f"{x/1e6:.3f}M" if x >= 1e6 else _q(x)
    parts = [(round(job[1]), f"{m3(job[0])} JOB free in your wallets"),
             (round(info['rest']), f"{m3(info.get('rest_coins') or 0)} JOB in your sell orders"),
             (round(info['buy']), 'cash in your buy orders' + (f" ({info['buy_text']})" if 'SOL' in (info.get('buy_text') or '') else '')),
             (round(info['cash']), 'loose cash in your wallets'),
             (round(chump[1]), 'CHUMP')]
    parts = [x for x in parts if x[0] >= 1]
    return parts, sum(x[0] for x in parts)

def money_line(info, asof=None):
    """The owner's money in one line: ONE figure, everything counted, under the same name on every card (private:
    Telegram only, never printed)."""
    if not info: return '💰 ALL YOUR MONEY: not read this time. Tap Holdings in a few minutes.'
    return (f"💰 ALL YOUR MONEY: ${money_parts(info)[1]:,}" + (f" without {' and '.join(info['missed'])} (not read this time)" if info['missed'] else '')
            + (f" as of {ct_hm(asof)}" if asof else '') + ' · tap Holdings for what sits where')

def where_card(info, cfg, st, bal, asof=None, oc=None, far=None, extra=None):
    """The holdings card, sent when the owner asks ("holdings", "where" or the Holdings button): the total and the
    parts that add up to it, the JOB count (free and in orders together), every resting order with its next step
    (`oc`, see orders_card), where the JOB sits wallet by wallet, the coins gained by trading and the far alert
    lines (`far`, see far_lines). What changes least comes last. Private text: Telegram only, never printed."""
    if not info: return None
    parts, total = money_parts(info)
    job = (info.get('job') or (0, 0))[0]; rest = info.get('rest_coins') or 0
    m3 = lambda x: f"{x/1e6:.3f}M" if x >= 1e6 else _q(x)
    rows = [f"💰 ALL YOUR MONEY: ${total:,}" + (f" without {' and '.join(info['missed'])} (not read this time)" if info['missed'] else '')
            + (f" as of {ct_hm(asof)}" if asof else ''),
            'These parts add up to it:'] + [f"• ${v:,} · {what}" for v, what in parts]
    if job + rest >= 1 and 'JOB' not in info['missed']:
        rows.append(f"🪙 ALL YOUR JOB: {m3(job + rest)}" + (' (free + in sell orders)' if rest >= 1 else ''))
    if info['rest'] >= 1 or info['buy'] >= 1: rows.append('🔒 What is in orders is still yours. Your wallet app does not show it.')
    if oc: rows += ['', oc]
    tc = cfg.get('trade') or {}; ws = list(tc.get('wallets') or [])[:2]
    if bal and len(ws) == 2:
        names = [str(x) for x in (tc.get('names') or [])[:2]]
        orders = open_orders(cfg, st, bal); by = []
        for k in (0, 1):
            nm = names[k] if len(names) == 2 and names[k] else f'wallet {k+1}'
            mine = [o for o in orders if o[0] == nm]
            sell = sum(o[3] for o in mine if o[1] == 'sell')
            buy = ' + '.join((f"{o[3]:.2f} SOL" if o[2] == 'SOL' else f"${o[3]:,.0f}") for o in mine if o[1] == 'buy')
            w = bal.get(ws[k]) or {}; free = w.get('JOB') or 0; usd = w.get('USD') or 0
            by.append(f"• {nm}: " + ' · '.join(x for x in ((f"{_q(free)} free" if free >= 1 else '0 free'), (f"{_q(sell)} in sell orders" if sell >= 1 else ''),
                      (f"{buy} in buy orders" if buy else ''), (f"${usd:,.0f} cash" if usd >= 10 else '')) if x))
        other = sum((bal.get(w) or {}).get('JOB') or 0 for w in ((cfg.get('mine') or {}).get('JOB') or []) if w not in ws)
        if other >= 1: by.append(f"• Your other wallets: {_q(other)} free")
        rows += ['', f"📍 WHERE YOUR {m3(job + rest)} JOB SITS"] + by
    try: gb = gains_block(cfg, _ledger(st, _tw_key(cfg)), time.time())   # coins, apart from the money list
    except Exception: gb = None
    if gb: rows += ['', gb]
    if far: rows += ['', far]
    if extra: rows += ['', extra]
    return '\n'.join(rows)

def short_cards(now, px, cards, waiting, money):
    """One message as short cards: (the time line with the market cap, the rest). What to do comes first: each card
    with something to do opens with a 👉 DO line (the step, the wallet, the one number), then what happened, then the
    boxes of a Jupiter step. With nothing to do it says so, then one line per thing that happened, then the owner's
    resting orders (`waiting`). Last, one line with all the owner's money. The rest is private: Telegram only."""
    said = ' '.join(c if isinstance(c, str) else c[0] for c in cards)
    head = f"🕐 {ct_hm(now)} CT" + ''.join(f" · {n} {capk(px[n] * SUP[n])}" for n in ('JOB', 'CHUMP') if px.get(n) and (n == 'JOB' or 'CHUMP' in said))
    replies, acts, facts, notes = [], [], [], []
    for c in cards:
        if isinstance(c, str) and c.startswith(REPLY): replies.append(c); continue
        if isinstance(c, str) and c.startswith('🗞'): facts.append(c); notes.append(''); continue
        what, do, boxes = c if isinstance(c, tuple) else brief(c)
        if do and not do.startswith('nothing'): acts.append('\n'.join(x for x in ('👉 DO: ' + do, what, boxes) if x))
        else: facts.append(what); notes.append(do)
    blocks = replies + acts
    if facts and acts: blocks.append('\n'.join(facts))
    if acts and waiting and waiting.startswith(('🟢', '🔴', '📋 YOUR ORDERS')): blocks.append(waiting)   # the orders with their prices, under the step too
    elif facts and not acts:
        note = next((x for x in notes if x), '')
        blocks.append('\n'.join(['✅ NOTHING TO DO' + note[len('nothing'):]] + facts + ([waiting] if waiting else [])))
    return head, short_caps('\n\n'.join(blocks) + (('\n' if len(blocks) == 1 else '\n\n') + money if money else ''))

# ---- Coins gained by trading: finished round trips only ---------------------------------------------------------------
GAIN_HEAD = '🪙 JOB GAINED BY TRADING (finished round trips, both wallets)'

def _cday(ts):
    """The Central date of a unix time, like '2026-01-31' (same daylight-saving rule as ct_now)."""
    off = 5 if ct_now().endswith('CDT') else 6
    return time.strftime('%Y-%m-%d', time.gmtime(ts - off * 3600))

def _gq(x):
    """A change in coins the short way, with its sign: +32K, −18K, +1.25M."""
    return ('+' if x >= 0 else '−') + (_q(abs(x)) if abs(x) >= 1000 else f'{abs(x):.0f}')

def _ledger(st, key):
    """The coin ledger (kept sealed in the state): open round trips `p` by trading wallet and results by day `d`."""
    g = unseal(st.get('jg') or '', key) or {'v': 1}
    g.setdefault('p', {}); g.setdefault('d', {})
    return g

def tally(g, k, dj, ds, du, trade, have_s, have_u, solusd, now):
    """One trading wallet's change between two readings (coins, SOL, dollars), written into the coin ledger `g`.
    A round trip is a sale and the buy-back paid with that sale's own cash. A sale opens one, or adds to the open
    one. A buy-back counts for the share that the trip's cash paid, so money added from outside buys coins that are
    not a gain. Cash changed from dollars to SOL or back stays in the trip; cash that leaves the wallet (missing on
    two readings running, so one odd reading changes nothing) takes its share out of the trip. When the trip's cash
    is spent, but for a rest under 3% of it, the trip is finished, and its result (coins bought back minus coins
    sold) is booked on that Central day. Nothing waiting is ever counted.
    Returns None, ('open', sold, back), ('part', sold, back) or ('done', result, sold, back)."""
    ks = str(k); p = g['p'].get(ks); res = None
    if trade and dj < 0:
        p = g['p'].setdefault(ks, {'j': 0.0, 'y': 0.0, 'u': 0.0, 's': 0.0, 'c': 0.0, 'c0': 0.0})
        got = max(du, 0.0) + max(ds, 0.0) * solusd                        # c: the trip's cash still in it, c0: all it ever got
        p['j'] -= dj; p['u'] += max(du, 0.0); p['s'] += max(ds, 0.0); p['c'] += got; p['c0'] = p.get('c0', 0.0) + got
        if not g.get('since'): g['since'] = _cday(now)
        return ('open', p['j'], p['y'])
    if not p: return None
    if trade:                                                             # a buy
        us, ss = min(p['u'], max(-du, 0.0)), min(p['s'], max(-ds, 0.0))
        spent = max(-du, 0.0) + max(-ds, 0.0) * solusd; own = us + ss * solusd
        if spent > 0 and own > 0:
            p['y'] += dj * min(1.0, own / spent); p['u'] -= us; p['s'] -= ss; res = ('part', p['j'], p['y'])
    elif abs(dj) < 1000 and du < -0.5 and ds > 0 and 0.85 <= ds * solusd / -du <= 1.18:    # dollars changed into SOL
        x = min(p['u'], -du); p['u'] -= x; p['s'] += ds * x / -du
    elif abs(dj) < 1000 and ds < 0 and du > 0.5 and 0.85 <= du / (-ds * solusd) <= 1.18:   # SOL changed into dollars
        x = min(p['s'], -ds); p['s'] -= x; p['u'] += du * x / -ds
    before = p['u'] + p['s'] * solusd; hu, hs = min(p['u'], max(have_u, 0.0)), min(p['s'], max(have_s, 0.0))
    gone = before - (hu + hs * solusd)
    if gone > max(1.0, 0.02 * before):                                    # trip cash is not in the wallet
        p['m'] = p.get('m', 0) + 1
        if p['m'] >= 2 and p['c'] > 0:                                    # on two readings running: it left, its share is out of the trip
            p['u'], p['s'], p['m'] = hu, hs, 0
            p['j'] *= 1 - min(1.0, gone / p['c']); p['c'] = max(p['c'] - gone, 0.0)
    else: p['m'] = 0
    if p['u'] + p['s'] * solusd < max(5.0, 0.03 * p.get('c0', p['c'])):   # the trip's cash is spent
        del g['p'][ks]
        if p['y'] < 1: return None                                        # nothing was bought back: not a round trip
        gain = p['y'] - p['j']; d = g['d'].setdefault(_cday(now), [0.0, 0, 0])
        d[0] += gain; d[1] += 1; d[2] += 1 if gain < 0 else 0
        return ('done', gain, p['j'], p['y'])
    return res

def gains_block(cfg, g, now, how=False, waiting=True):
    """The coin ledger in lines: today, since the start (today included), then each open round trip, which is not
    counted. None when there is nothing to say. Private text: Telegram only, never printed."""
    d = g.get('d') or {}; t = d.get(_cday(now)) or [0.0, 0, 0]; pots = g.get('p') or {}
    tot = [sum(x[0] for x in d.values()), sum(x[1] for x in d.values()), sum(x[2] for x in d.values())]
    if not tot[1] and not pots: return None
    def line(x):
        n, lost = int(x[1]), int(x[2])
        return f"{_gq(x[0])} JOB ({n} finished" + (f": {n - lost} gained, {lost} lost coins" if lost else '') + ')'
    rows = [GAIN_HEAD, '• Today: ' + (line(t) if t[1] else 'no round trip finished')]
    try: tm = time.strptime(g.get('since') or '', '%Y-%m-%d'); lab = f"Since {time.strftime('%b', tm)} {tm.tm_mday}, today included"
    except Exception: lab = 'Since the start, today included'
    rows.append(f"• {lab}: " + (line(tot) if tot[1] else 'no round trip finished yet'))
    names = [str(x) for x in ((cfg.get('trade') or {}).get('names') or [])[:2]]
    for ks in sorted(pots) if waiting else []:
        nm = names[int(ks)] if len(names) == 2 and ks in ('0', '1') and names[int(ks)] else f'wallet {int(ks) + 1}'
        rows.append(f"⏳ Not counted yet: {nm} sold {_q(pots[ks]['j'])} JOB, "
                    + (f"{_q(pots[ks]['y'])} bought back so far" if pots[ks]['y'] >= 1000 else 'buy-back waiting'))
    if how: rows.append('How it is counted: JOB bought back minus JOB sold, for each finished round trip. Money you add from outside is not counted.')
    return '\n'.join(rows)

def wants_gains(text):
    t = text.strip().lower().lstrip('/').split('@')[0].rstrip('?')
    return t in ('trips', 'round trips', 'score', 'scorecard') or (t.startswith('gain') and not t.startswith('gains set'))

def gains_set(cfg, st, text):
    """"gains set since=2026-01-31 day=2026-01-31:41000:2:0 pot0=sold:back:dollars:sol:cash" loads the coin ledger
    (the start day, a day's result as coins:finished:lost, an open round trip of trading wallet 1 or 2), for trades
    made before the ledger existed or to put a wrong count right. Returns the reply, or None for any other message."""
    m = text.strip().lower()
    if not m.startswith('gains set'): return None
    key = _tw_key(cfg); g = {'v': 1, 'p': {}, 'd': {}}
    try:
        for tok in m.split()[2:]:
            a, b = tok.split('=', 1)
            if a == 'since': time.strptime(b, '%Y-%m-%d'); g['since'] = b
            elif a == 'day':
                dd, net, n, lost = b.split(':'); time.strptime(dd, '%Y-%m-%d'); g['d'][dd] = [float(net), int(n), int(lost)]
            elif a in ('pot0', 'pot1'):
                j, y, u, s, c = (float(x) for x in b.split(':')); g['p'][a[-1]] = {'j': j, 'y': y, 'u': u, 's': s, 'c': c, 'c0': c}
            else: raise ValueError(a)
    except Exception:
        return '⚪ GAINS NOT SET: I could not read that message.'
    eod = (unseal(st.get('jg') or '', key) or {}).get('eod')
    if eod: g['eod'] = eod
    st['jg'] = seal(g, key)
    return '✅ GAINS SET'

def gains_eod(cfg, st, now):
    """Once a day, on the first run from 9 PM Central on (trade.gains_hour): the day's coin result, when a round
    trip finished today or one is open. None otherwise."""
    key = _tw_key(cfg); g = _ledger(st, key); today = _cday(now)
    off = 5 if ct_now().endswith('CDT') else 6
    if time.gmtime(now - off * 3600).tm_hour < (cfg.get('trade') or {}).get('gains_hour', 21) or g.get('eod') == today: return None
    g['eod'] = today; st['jg'] = seal(g, key)
    return gains_block(cfg, g, now) if ((g['d'].get(today) or [0, 0])[1] or g['p']) else None

def fills(cfg, st, B, px, f5, now):
    """The owner's own JOB trades since the last run, as [(kind, wallet name, card)], kind 'sold' or 'bought' and
    card = (what happened, what to do, Jupiter boxes). Read from what changed in each trading wallet TOGETHER WITH
    its order account (see order_cmd) between two readings of balances(): JOB down and money up by about its worth
    is a sale, the reverse a buy. So a resting order that fills in parts or whole, paid in SOL or in dollars, is
    seen the run it happens, and so is a swap made by hand. A cancel, a new order or a transfer is not a trade.
    After a sale the card gives the buy-back price (`back`, 8%, under the sale) once the sell order is done or at
    least half of it has sold; after a buy, the wallet's sell number (its rule, see order_keeper) and, when the
    wallet keeps other coins free, the amount: only the coins that came back. Private: the reading is kept sealed, and nothing here is printed."""
    tc = cfg.get('trade') or {}; ws = list(tc.get('wallets') or [])[:2]; pj = PAIR.get('JOB') or {}
    if len(ws) < 2 or not B or not px.get('JOB') or not pj.get('priceNative'): return []
    solusd = float(pj['priceUsd']) / float(pj['priceNative'])
    key = _tw_key(cfg); o = unseal(st.get('ok') or '', key) or {}; va = o.get('va') or {}
    f = unseal(st.get('fl') or '', key) or {'v': 1, 'w': {}}
    g = _ledger(st, key)                                      # coins gained by trading (see tally)
    go_t = (unseal(st.get('tw') or '', key) or {}).get('go_t')
    go_on = bool(go_t) and now - go_t < (tc.get('go') or {}).get('hold_h', 24) * 3600
    names = [str(x) for x in (tc.get('names') or [])[:2]]
    nm = lambda k: names[k] if len(names) == 2 and names[k] else f'Wallet {k+1}'
    name = lambda k: f'{nm(k)} ({ws[k][:4]}…{ws[k][-4:]})'
    q = lambda x: f'{x/1e6:.2f}M' if x >= 1e6 else f'{x/1e3:.0f}K'
    money = lambda sol, usd: ' + '.join(x for x in ((f"{sol:.2f} SOL" if sol >= 0.01 else ''), (f"${usd:,.0f}" if usd >= 1 else '')) if x)
    back = tc.get('back', 0.08)
    six = [x[3] for x in (f5 or []) if x[0] >= now - 6 * 3600 and x[3]]; lo = min(six) if len(six) >= 60 else None
    out = []
    for k in (0, 1):
        w = B.get(ws[k]); v = B.get(va.get(str(k)) or '') or {'JOB': 0.0, 'USD': 0.0, 'WSOL': 0.0}
        if not w or (va.get(str(k)) and va[str(k)] not in B): continue
        cur = {'j': w['JOB'] + v['JOB'], 's': w['SOL'] + v['WSOL'], 'u': w['USD'] + v['USD']}
        prev = f['w'].get(str(k)); f['w'][str(k)] = cur
        if not prev: continue
        dj, ds, du = cur['j'] - prev['j'], cur['s'] - prev['s'], cur['u'] - prev['u']
        dm = ds * solusd + du; val = abs(dj) * px['JOB']
        trade = not (val < 10 or not 0.5 * val <= abs(dm) <= 2 * val or (dj > 0) == (dm > 0))
        try: tr = tally(g, k, dj, ds, du, trade, cur['s'], cur['u'], solusd, now)
        except Exception: tr = None
        if not trade: continue
        pr = abs(dm) / abs(dj)                                # dollars a coin
        in_buy = v['WSOL'] * solusd + v['USD']                # money still waiting inside buy orders
        free_sol = max(w['SOL'] - 0.05, 0.0); free = free_sol * solusd + w['USD']   # money in the wallet, less a little SOL for fees
        if dj < 0:
            what = (f"✅ SOLD: {name(k)} sold {q(-dj)} JOB at about {capk(pr * JOB_SUP)} → {money(max(ds, 0), max(du, 0))}"
                    + (f" ({q(v['JOB'])} JOB still in the sell order)" if v['JOB'] >= 1000 else ''))
            if tr and tr[0] == 'open':
                what += (f"\n⏳ Not counted yet: {q(tr[1])} JOB sold in this round trip, "
                         + (f"{q(tr[2])} bought back so far" if tr[2] >= 1000 else 'buy-back waiting'))
            do, boxes = '', None
            left = v['JOB'] * px['JOB']                       # what still waits in the sell order
            if (v['JOB'] < DUST and free >= 10) or (free >= 50 and free >= left):   # the order is done, or at least half done
                bp = pr * (1 - back); mark, cap = f"⟦{p5(bp)}⟧", capk(bp * JOB_SUP)
                sol = free_sol * solusd >= w['USD']
                do = f"place a buy order · {nm(k)} · at {cap}"
                boxes = jup_boxes('buy', name(k), 'SOL' if sol else 'USDC', mark, cap, f"{math.floor(free_sol * 100) / 100:.2f}" if sol else None)
            elif v['JOB'] >= DUST:
                do = 'nothing yet. The sell order is still filling; the buy-back comes when most of it has sold.'
            out.append(('sold', name(k), (what, do, boxes)))
        else:
            what = (f"✅ BOUGHT: {name(k)} bought {q(dj)} JOB at about {capk(pr * JOB_SUP)} with {money(max(-ds, 0), max(-du, 0))}"
                    + (f" ({money(v['WSOL'], v['USD'])} still in the buy order)" if in_buy >= 10 else ''))
            if tr and tr[0] == 'part':
                what += f"\n⏳ Buy-back part done: {q(tr[2])} JOB back of the {q(tr[1])} sold. Counted when it is finished."
            elif tr and tr[0] == 'done':
                what += (f"\n🔁 This round trip is finished: {_gq(tr[1])} JOB (sold {q(tr[2])}, got {q(tr[3])} back"
                         + (', bought back higher than sold' if tr[1] < 0 else '') + ')\n' + (gains_block(cfg, g, now, waiting=False) or ''))
            do, boxes = '', None
            pct = ((o.get('w') or {}).get(str(k)) or {}).get('pct')
            if go_on: do = 'nothing. GO is on: hold your JOB.'
            elif in_buy < 10 and w['JOB'] >= DUST:
                pay = 'SOL' if -ds * solusd >= -du else 'USDC'
                back_j = tr[3] if tr and tr[0] == 'done' else None    # the coins the finished round trip brought back
                amt = str(math.floor(back_j)) if back_j and w['JOB'] - back_j >= DUST else None   # the wallet keeps other coins free: sell only these
                all_j = None if amt else str(math.floor(w['JOB']))            # no reserve: the whole wallet, as a number to type
                if pct and lo:
                    sp = (1 + pct) * lo; mark, cap = f"⟦{p5(sp)}⟧", capk(sp * JOB_SUP)
                    do = f"place a sell order · {nm(k)} · at {cap} ({pct*100:g}% above the 6-hour low)"
                    boxes = jup_boxes('sell', name(k), pay, mark, cap, amt or all_j, whole=not amt)
                else:
                    do = f"place a sell order · {nm(k)} · at your sell number"; boxes = jup_boxes('sell', name(k), pay, amount=amt or all_j, whole=not amt)
            out.append(('bought', name(k), (what, do, boxes)))
    st['fl'] = seal(f, key); st['jg'] = seal(g, key)
    return out

def merge_fills(fl, *lists):
    """The cards of fills() and the other private cards without saying one thing twice: a sale or a buy that fills()
    reports replaces the tracker's and the keeper's own card for it (the tracker's "this trip" result is kept).
    Returns (the fill cards, each other list without the doubles)."""
    DROP = {'sold': ('🟢 PLACE YOUR BUY-BACK', '🟢 YOUR SELL ORDER FILLED', '⚪ CHECK', '🟡 RESTING SELL ORDER'), 'bought': ('✅ DONE', '✅ PART DONE')}
    cards = []; lists = [list(x) for x in lists]
    for kind, nm, (what, do, boxes) in fl:
        for msgs in lists:
            for m in [m for m in msgs if m.startswith(DROP[kind]) and nm in m]:
                trip = next((x for x in m.split('\n') if x.startswith('This trip: ')), '')
                if trip and '🔁' not in what and '⏳' not in what: what += ' · t' + trip[1:]
                msgs.remove(m)
        cards.append((what, do, boxes))
    return (cards, *lists)

def digest(cfg, st, chatter, now, due=3300, keep=12):
    """Team and bot alerts wait here (sealed) and go out as one card when the oldest has waited `due` seconds.
    Returns that card's text, or None while they wait."""
    key = _tw_key(cfg); d = unseal(st.get('dg') or '', key) or {'v': 1, 'i': []}
    d['i'] += [[round(now), a.split('\n')[0][:220]] for a in chatter]
    out = None
    if d['i'] and now - d['i'][0][0] >= due:
        rows = d['i'][-keep:]; more = len(d['i']) - len(rows)
        out = (f"🗞 TEAM AND BOT MOVES, LAST HOUR ({len(d['i'])})\n" + '\n'.join(f"• {ct_hm(t)} {x}" for t, x in rows)
               + (f"\n• and {more} more before these" if more else ''))
        d['i'] = []
    st['dg'] = seal(d, key)
    return out

def main():
    if not os.environ.get('WATCH_CONFIG'):
        print('WATCH_CONFIG secret not set yet; nothing to check'); return
    cfg = json.loads(os.environ['WATCH_CONFIG'])
    # Which config is loaded: section names and a short fingerprint only (no levels, wallets or amounts are printed).
    print(json.dumps({'config_sections': sorted(cfg.keys()), 'config_id': hashlib.sha256(json.dumps(cfg, sort_keys=True, separators=(',', ':')).encode()).hexdigest()[:12]}))
    st = json.load(open(SF)) if os.path.exists(SF) else {}
    st.setdefault('hit', {'CHUMP': [], 'JOB': []}); st.setdefault('mc_fired', {}); st.setdefault('rebal', 'in')
    st.setdefault('mode', 'default'); st.setdefault('tr', None); st.setdefault('tr_t', None)
    st.setdefault('below', {}); st.setdefault('crash_t', {}); st.setdefault('low7', {})
    st.setdefault('run', False); st.setdefault('pk', 0); st.setdefault('last_sig_t', 0)
    if cfg.get('pump_mode') is True: st['mode'] = 'pump'
    if cfg.get('pump_mode') is False: st['mode'] = 'default'
    al = []
    px = {n: price(n) for n in ('CHUMP', 'JOB')}
    # One reading of the owner's wallets and order accounts, taken first in the run, before the other checks have
    # used up what the public source allows (private: kept only sealed; the log says just whether it worked).
    B = B_at = None
    try:
        va_ = (unseal(st.get('ok') or '', _tw_key(cfg)) or {}).get('va') or {}
        own_ = list((cfg.get('mine') or {}).get('JOB') or []) + [v for v in va_.values() if v]
        if own_: B, B_at = balances(cfg, st, own_, time.time(), fresh=[v for v in va_.values() if v])
    except Exception:
        B = B_at = None
    print(json.dumps({'balances': 'none' if B is None else 'last good' if B_at else 'live'}))

    # 1. ladder sell levels
    for n in ('CHUMP', 'JOB'):
        p = px[n]
        if p is None: continue
        # when the levels for a coin change, start over: levels already under the price count as hit, without an alert
        sig = hashlib.sha256(json.dumps([cfg.get('sells', {}).get(n, []), cfg.get('rebuys', {}).get(n, [])]).encode()).hexdigest()[:12]
        if st.setdefault('lv_sig', {}).get(n) != sig:
            st['hit'][n] = [i for i, lv in enumerate(cfg.get('sells', {}).get(n, [])) if p >= lv]
            st.setdefault('rb', {})[n] = []
            st['lv_sig'][n] = sig
        for i, lv in enumerate(cfg.get('sells', {}).get(n, [])):
            if p >= lv and i not in st['hit'][n]:
                st['hit'][n].append(i)
                rb = (cfg.get('rebuys', {}).get(n) or [])
                tail = (f'Sell {i+1} should be filling; place its rebuy at ${rb[i]:.6f} (market cap ${rb[i]*SUP[n]/1e6:.2f}M) now.'
                        if i < len(rb) else f'Sell {i+1} should be filling; place its 3 rebuys now.')
                al.append(f'💰 {n} SELL LEVEL {i+1} HIT: ${p:.6f} ≥ ${lv:.6f} (market cap ${p*SUP[n]/1e6:.2f}M). ' + tail)
        # 1b. rebuy levels, e.g. {"JOB": [0.00126, 0.00144]}: rebuy i only alerts after sell i was hit
        st.setdefault('rb', {}).setdefault(n, [])
        for i, lv in enumerate(cfg.get('rebuys', {}).get(n, [])):
            if i in st['hit'][n] and i not in st['rb'][n] and p <= lv:
                st['rb'][n].append(i)
                al.append(f'🛒 {n} REBUY LEVEL {i+1} HIT: ${p:.6f} ≤ ${lv:.6f} (market cap ${p*SUP[n]/1e6:.2f}M). '
                          f'The rebuy for sell {i+1} should be filling. Ask for new levels based on the new low.')

    print(json.dumps({'levels_loaded': {q: {n: len(v) for n, v in (cfg.get(q) or {}).items()} for q in ('sells', 'rebuys')}, 'sells_hit': st['hit'], 'rebuys_hit': st.get('rb', {})}))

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

    # 2c. crash check and new 7-day low, per coin, from 5-minute and hourly candles
    cr = cfg.get('crash', {'h1': -0.20, 'h4': -0.30})
    f5s = {}; h1s = {}; crashed = set()
    for n in ('CHUMP', 'JOB'):
        f5 = candles('minute', 5, 220, n)
        f5s[n] = f5
        if f5 and len(f5) >= 49:
            p = f5[-1][4]; d1 = p / f5[-13][4] - 1; d4 = p / f5[-49][4] - 1
            if (d1 <= cr['h1'] or d4 <= cr['h4']) and time.time() - st['crash_t'].get(n, 0) >= 2 * 3600:
                st['crash_t'][n] = time.time(); crashed.add(n)
                al.append(f'🚨 {n} FAST DROP: {d1*100:+.0f}% in 1h, {d4*100:+.0f}% in 4h, now ${p*SUP[n]/1e6:.2f}M. '
                          f'Rarer than 99% of hours in its history. Check for a hack, a team-wallet sell or a rug before buying the dip.')
        h1 = candles('hour', 1, 180, n); h1s[n] = h1
        if h1 and len(h1) > 30:
            p = h1[-1][4]; ref = [x[3] for x in h1[-169:-6]]
            lo = min(ref) if ref else None
            if lo and p < lo and not st['low7'].get(n):
                st['low7'][n] = True
                al.append(f'📉 {n} NEW 7-DAY LOW: ${p*SUP[n]/1e6:.2f}M, under the week\'s low of ${lo*SUP[n]/1e6:.2f}M.')
            elif lo and p > 1.1 * lo:
                st['low7'][n] = False

    # 2b. downside lines, e.g. {"JOB": [1450000, 1150000]}: fire once when market cap falls to the line, re-arm 15% above it.
    # The line is judged on the LOWEST price since the last check (5-minute candle lows), not only on the price at this
    # moment: a dip that comes and goes between two checks still fires its line.
    t_now = time.time(); since = max(600, min(3 * 3600, t_now - st.get('below_t', t_now) + 300))
    chk_since = since   # seconds since the last check; kept under its own name because parts further down reuse "since"
    for n, levels in cfg.get('below', {}).items():
        p = px.get(n)
        if p is None: continue
        mc = p * SUP[n]
        dip = min(([x[3] * SUP[n], x[0]] for x in (f5s.get(n) or []) if x[0] >= t_now - since and x[3]), default=None)
        lo, lo_t = (dip[0], dip[1]) if dip and dip[0] < mc else (mc, None)
        for lv in levels:
            k = f'{n}:{lv}'
            if lo <= lv and not st['below'].get(k):
                st['below'][k] = True
                al.append(f'🔻 {n} MARKET CAP DOWN TO ${mc/1e6:.2f}M (line ${lv/1e6:.2f}M).' if mc <= lv else
                          f'🔻 {n} DIPPED TO ${lo/1e6:.2f}M at about {ct_hm(lo_t)} (line ${lv/1e6:.2f}M). Now ${mc/1e6:.2f}M.')
            elif mc > 1.15 * lv:
                st['below'][k] = False
    st['below_t'] = round(t_now)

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
    bots = cfg.get('bots') or {}; push_n = push_fresh = 0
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
            # Groups that trade both ways all day go into ONE hourly line instead of an alert each time
            # (WATCH_CONFIG "digest": {"groups": [...], "min": 1000000}); the other groups still alert at once.
            dg = cfg.get('digest', {}); dgroups = set(dg.get('groups', ['outside', 'bounce bots', 'holder wallets']))
            ds = st.setdefault('dig', {'t0': time.time(), 'last': 0, 'sum': {}})
            if time.time() - ds['last'] >= mins * 60 - 60:  # one sample per window, so windows do not overlap
                ds['last'] = time.time()
                for g, v in flows.items():
                    if g in dgroups: ds['sum'][g] = ds['sum'].get(g, 0) + v[0]
            if time.time() - ds['t0'] >= 3600:
                if any(abs(v) >= dg.get('min', 1000000) for v in ds['sum'].values()):
                    jm = px['JOB'] * JOB_SUP / 1e6 if px['JOB'] else 0
                    al.append('🤖 JOB bots, last hour: ' + ' · '.join(f"{label.get(g, g).lower()} {v/1e6:+.2f}M" for g, v in ds['sum'].items())
                              + f'. JOB ${jm:.2f}M.')
                st['dig'] = {'t0': time.time(), 'last': ds['last'], 'sum': {}}
            for g, (n_, usd, k) in flows.items():
                if g in dgroups: continue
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
            held = push_confirm(st.setdefault('push_ok', {'t0': 0, 'last': 0}),
                                len(batch) >= pc.get('min_wallets', 5) and bnet >= pc.get('min_total', 1500000),
                                time.time(), pc.get('confirm_min', 4) * 60)
            if held is not None and time.time() - st['bot_t'].get('push', 0) >= 60 * 60:
                st['bot_t']['push'] = time.time(); push_n = len(batch)
                ages = [fresh_wallet(w) for w, _ in sorted(batch, key=lambda b: -b[1][0])[:12]]
                push_fresh = sum(1 for a in ages if a is not False) + max(0, len(batch) - 12)   # unread counts as new
                made = sum(1 for a in ages if a)
                al.append(f"🚀 JOB PUSH BATCH? {len(batch)} new wallets ({made} made in the last 3 days) bought only, {bnet/1e6:.2f}M JOB "
                          f"(${sum(x[3] for _, x in batch):,.0f}) in the last {cover:.0f} min = "
                          f"{100*bnet/max(allbuy,1):.0f}% of net buying, and still buying only {held/60:.0f} min after the first check. "
                          f"JOB ${jm:.2f}M. Wallets: {', '.join(w[:6] for w, _ in sorted(batch, key=lambda b: -b[1][0])[:8])}.")
            if meter:
                sellers = [(w, x) for w, x in per.items() if w in meter and x[0] < 0]
                n = len(sellers); sold = -sum(x[0] for _, x in sellers)
                tier = next((t for t in (20, 12, 5) if n >= t), 0)
                if sold < cfg.get('meter_min', 300000): tier = 0  # many wallets selling dust is not a signal
                if tier and (tier > st.get('meter_tier', 0) or time.time() - st['bot_t'].get('meter', 0) >= 60 * 60):
                    st['bot_t']['meter'] = time.time()
                    al.append(f"📉 JOB TEAM SELLING METER: {n} team wallets net sold {sold/1e6:.2f}M JOB in the last "
                              f"{cover:.0f} min. JOB ${jm:.2f}M. (Past runs: about 9 selling early, 15 mid-run, 25 at the top.)")
                st['meter_tier'] = tier
                print(json.dumps({'meter_sellers': n, 'meter_sold': round(sold), 'push_batch': len(batch), 'push_net': round(bnet),
                                  'push_waiting': bool(st['push_ok'].get('t0')) and held is None}))
            else:
                print(json.dumps({'push_batch': len(batch), 'push_net': round(bnet),
                                  'push_waiting': bool(st['push_ok'].get('t0')) and held is None}))
        else:
            print('JOB trade feed not read this run; bot-flow check skipped')

    # 7b. Big JOB buyers outside every watched list (the log gets counts only: no wallet, no amount)
    try:
        r = big_buyers(cfg, st, px, al, time.time())
        if r is not None: print(json.dumps({'big_buyers': r}))
    except Exception as e:
        print('big-buyer check failed', type(e).__name__)

    # 8. CHUMP group buys: WATCH_CONFIG "chump_groups" = {"October": [wallets], ...}. A wallet whose CHUMP balance
    #    rises by chump_buy.min (default 500,000) within chump_buy.mins (default 60) is reported once, then re-based.
    cg = cfg.get('chump_groups') or {}
    if cg:
        cb = cfg.get('chump_buy', {}); th = cb.get('min', 500000); win = cb.get('mins', 60) * 60
        grp_of = {w.lower(): g for g, ws in cg.items() for w in ws}
        bal = chump_bals(list(grp_of)); hist = st.setdefault('cg', {}); now = time.time(); n_al = 0
        for w, b in bal.items():
            k = hashlib.sha256(w.encode()).hexdigest()[:12]  # state keeps no wallet address
            h = [x for x in hist.get(k, []) if now - x[0] <= win + 150]
            if h and b - h[0][1] >= th:
                b = min(b, chump_bals([w]).get(w, h[0][1]))  # read again: one odd balance read must not alert
                if b - h[0][1] >= th:
                    src = chump_sources(w, now - h[0][0] + 120)
                    moved = sum(v for f, v in src.items() if f in grp_of)
                    top = max(src, key=src.get) if src else None
                    how = ('source not read' if not src else
                           f'{moved/1e6:.2f}M of it came from other watched wallets (a move, not a buy)' if moved >= 0.5 * (b - h[0][1]) else
                           f'{len(src)} sender(s), most from {top[:10]} (pool or swap route = a market buy)')
                    cm = px['CHUMP'] * CHUMP_SUP / 1e6 if px['CHUMP'] else 0
                    al.append(f"🟢 CHUMP {grp_of[w].upper()} BUY: {w} added {(b-h[0][1])/1e6:.2f}M CHUMP in the last "
                              f"{(now-h[0][0])/60:.0f} min ({h[0][1]/1e6:.2f}M -> {b/1e6:.2f}M). {how}. CHUMP ${cm:.2f}M.")
                    h = []; n_al += 1
            h.append([round(now), round(b)]); hist[k] = h
        print(json.dumps({'chump_groups_read': len(bal), 'of': len(grp_of), 'buy_alerts': n_al}))

    # 9. Buying/selling-pressure signals per coin (WATCH_CONFIG "flow", all optional; {"on": false} turns them off)
    fc = cfg.get('flow', {}); fired = []
    if fc.get('on', True):
        for n in ('CHUMP', 'JOB'):
            c15 = agg15(f5s.get(n))
            p = px.get(n) or (c15[-1][4] if c15 else None)
            try:
                for kind, text in flow_eval(n, c15, p, st.setdefault('flow', {}).setdefault(n, {}), fc, time.time()):
                    al.append(text); fired.append((n, kind))
            except Exception as e:
                print('flow check failed for', n, type(e).__name__)
        print(json.dumps({'flow_fired': [f'{n}:{k}' for n, k in fired], 'candles15': {n: len(agg15(f5s.get(n))) for n in ('CHUMP', 'JOB')}}))

    # 10. Fast drop (both coins) and one wallet's big CHUMP sale. WATCH_CONFIG "fast_drop" / "big_sale" are optional
    #     ({"on": false} turns one off); "chump_labels" = {"name": [wallets]} only names a seller's group in the message.
    dc, bc = cfg.get('fast_drop', {}), cfg.get('big_sale', {}); now = time.time(); urgent = []; drops = {}; dlog = []
    TEST = {'CHUMP': 'about half the time it fell another 10%+ within 6 hours; about 8 in 10 were back at the pre-drop price within a day.',
            'JOB': 'about 6 in 10 fell another 10%+ within 6 hours; about 3 in 4 were back at the pre-drop price within a day.'}
    if dc.get('on', True):
        for n in ('CHUMP', 'JOB'):
            try:
                r = fast_drop(n, f5s.get(n), px.get(n), st, dc, now)
            except Exception as e:
                r = None; print('fast-drop check failed for', n, type(e).__name__)
            if r and n not in crashed: drops[n] = r; dlog.append(n)
    sales = None
    if bc.get('on', True):
        sales = chump_big_sales(cfg, st, now)
        grp = {w.lower(): g for g, ws in {**(cfg.get('chump_groups') or {}), **(cfg.get('chump_labels') or {})}.items() for w in ws}
        for s in sales or []:
            cm = px['CHUMP'] * CHUMP_SUP / 1e6 if px.get('CHUMP') else 0
            held = ('balance not read' if s['held'] is None else 'it holds nothing now' if s['held'] < 1000
                    else f"it still holds {s['held']/1e6:.2f}M")
            d = drops.pop('CHUMP', None)  # one message for the sale and the drop it caused
            move = (f"CHUMP ${d[1]*CHUMP_SUP/1e6:.2f}M -> ${cm:.2f}M ({d[0]*100:+.0f}% in {dc.get('mins', 15)} min)\nTest: after drops like this, {TEST['CHUMP']}"
                    if d else f'CHUMP ${cm:.2f}M now')
            urgent.append(f"🐋 CHUMP BIG SALE: one wallet sold {s['amt']/1e6:.2f}M (about ${s['amt']*(px.get('CHUMP') or 0):,.0f})"
                          + (f" in {s['n']} trades" if s['n'] > 1 else '') + '\n'
                          f"At {ct_hm(s['t'])} · {s['w'][:10]} · {grp[s['w']] + ' group' if s['w'] in grp else 'not in a watched group'} · {held}\n{move}")
            if ('CHUMP', 'drop') not in fired: fired.append(('CHUMP', 'drop'))
    for n, (d, ref, rt, vol) in drops.items():
        urgent.append(f"🔻 {n} FAST DROP: {d*100:+.0f}% in {dc.get('mins', 15)} min\n"
                      f"${ref*SUP[n]/1e6:.2f}M at {ct_hm(rt)} -> ${px[n]*SUP[n]/1e6:.2f}M now · volume ${vol:,.0f} in that time\n"
                      f"Test: {TEST[n]}")
        fired.append((n, 'drop'))
    al[:0] = urgent  # these go first
    print(json.dumps({'fast_drop': dlog, 'big_sale': None if sales is None else len(sales), 'pool_txs_read': st.get('bs', {}).get('seen')}))

    # 11. Two-wallet JOB trade tracker (private notes only; the log says nothing about what the wallets did)
    tw_msgs, tw_status = [], None
    reqs = owner_requests()   # read before the tracker: a "lines ..." message sets the buy lines of the wallet that is out
    try:   # a sealed note from the owner's helper counts as the owner's own message
        extra, oc = helper_requests(cfg, st, time.time())
    except Exception:
        extra, oc = [], 'failed'
    if oc: print(json.dumps({'helper_message': oc}))
    if extra: reqs = (reqs or []) + extra
    lines_asked = any(lines_cmd(t) for t in reqs or [])
    alert_asked = any(alert_cmd(t) for t in reqs or [])
    order_asked = any(order_cmd(t) for t in reqs or [])
    oa_msgs = []; ok_msgs = []
    try:   # the owner's own alert lines (private; the log shows only how many there are)
        oa_msgs, oa_did, oa_n = owner_alerts(cfg, st, px, f5s, reqs, now, chk_since)
        print(json.dumps({'owner_alert_lines': oa_n, 'alert_message': oa_did}))
    except Exception as e:
        print('owner alerts failed', type(e).__name__)
        if alert_asked: oa_msgs = ["⚪ ALERT NOT SET this time\nSomething went wrong on my side. Send the same message again in a few minutes."]
    try:
        dump = None; dump_cfg = (cfg.get('trade') or {}).get('dump') or {}; dump_on = dump_cfg.get('on', True) is not False
        if dump_on:
            dump = dump_eval(agg15(f5s.get('JOB')), h1s.get('JOB'), st.setdefault('dump', {}), dump_cfg, now)
            print(json.dumps({'dump_bounce': bool(dump)}))   # market fact only: says nothing about any wallet
        go = go_eval(push_n, push_fresh, px.get('JOB'), h1s.get('JOB'), (cfg.get('trade') or {}).get('go') or {})
        print(json.dumps({'go': bool(go)}))   # market fact only
        tw_msgs, tw_status, tw_read = trade_check(cfg, st, px, f5s.get('JOB'), fired, al, now, dump=dump, go=go, cmds=reqs)
        if dump_on:   # the sell number reached between two checks (a market fact; sent with the private notes)
            if dump: st.setdefault('touch', {})['t'] = round(now)   # the bounce card covers it
            tch = None if (dump or go or st['mode'] == 'pump') else touch_eval(f5s.get('JOB'), h1s.get('JOB'), st.setdefault('touch', {}), dump_cfg, now, chk_since)
            print(json.dumps({'sell_touch': bool(tch)}))
            busy = any((r or {}).get('out') for r in ((unseal(st.get('tw') or '', _tw_key(cfg)) or {}).get('w') or {}).values())
            if tch and not busy and not tw_msgs:   # a wallet that is out, or a card of the tracker, already says what to do
                fmj = lambda q: f'${q * JOB_SUP / 1e6:.3f}M'
                oa_msgs.append(f"🔔 JOB TOUCHED THE SELL NUMBER {fmj(tch['num'])} at about {ct_hm(tch['at'])}\n"
                               f"That is {tch['b']:.0%} above the 6-hour low ({fmj(tch['lo'])}). Now {fmj(tch['px'])}.\n"
                               "A sell order resting at this number fills by itself. When yours fills, I send the buy-back number.")
        lres = next((m.split('\n')[0].split(':')[0][2:].lower() for m in tw_msgs if m.startswith(('✅ LINES', '⚪ LINES'))), None)
        print(json.dumps({'trade_tracker': 'off' if tw_read is None else 'on', 'wallets_read': tw_read, 'lines_message': lres if lines_asked else None}))
    except Exception as e:
        print('trade check failed', type(e).__name__)
    try:   # the price each resting sell order should stand at (private; the log shows only how many rules there are)
        ok_msgs, ok_did, ok_n = order_keeper(cfg, st, px, f5s.get('JOB'), reqs, now)
        print(json.dumps({'sell_order_rules': ok_n, 'order_message': ok_did, 'edit_cards': sum(m.startswith('✏️ EDIT') for m in ok_msgs)}))
    except Exception as e:
        print('order keeper failed', type(e).__name__)
        if order_asked: ok_msgs = ["⚪ SELL ORDER RULE NOT SET this time\nSomething went wrong on my side. Send the same message again in a few minutes."]

    fl_cards = []; fl_raw = []
    try:   # the owner's own trades since the last run (private cards; the log says nothing about them)
        if B and not B_at:
            fl_raw = fills(cfg, st, B, px, f5s.get('JOB'), now)
            fl_cards, tw_msgs, ok_msgs = merge_fills(fl_raw, tw_msgs, ok_msgs)
    except Exception as e:
        print('own-trade check failed', type(e).__name__)
    # Team and bot moves wait and go out together, at most once an hour; everything else goes out now.
    chatter = [a for a in al if CHATTER.match(a)]; al_now = [a for a in al if not CHATTER.match(a)]
    try:
        news = digest(cfg, st, chatter, now)
    except Exception:
        news = None; al_now = al
    gains_did = eod = None
    try:   # "gains set ..." loads the coin ledger. It comes after this run's own trades were read, so it has the last word.
        for t in reqs or []: gains_did = gains_set(cfg, st, t) or gains_did
    except Exception: gains_did = None
    gains_asked = any(wants_gains(t) for t in reqs or []) or bool(gains_did)
    try: eod = gains_eod(cfg, st, now)   # the day's coin result, once an evening (private)
    except Exception: eod = None
    price_did, n_prices, ob, o_cards, o_done = None, None, None, [], []
    orders_asked = any((price_cmd(t) or {}).get('list') for t in reqs or [])
    checks = [c for c in (check_cmd(t) for t in reqs or []) if c]
    try:   # the prices of the owner's resting orders (private notes), then the orders in lines and the cards about them
        price_did, n_prices = price_notes(cfg, st, reqs, px, now)
        fresh_b = bool(B) and not B_at
        ob, o_cards, o_done = orders_run(cfg, st, B, px, now, live=fresh_b, f5=(f5s.get('JOB') or []) if fresh_b else None, since=chk_since,
                                         traded={(nm, kind) for kind, nm, _ in fl_raw})
    except Exception as e:
        print('order lines failed', type(e).__name__)
    print(json.dumps({'order_prices': n_prices, 'price_message': (price_did or '')[:1] or None, 'orders_asked': orders_asked,
                      'order_cards': len(o_cards), 'check_asked': len(checks)}))
    json.dump(st, open(SF, 'w'))
    status = {n: (round(px[n] * SUP[n]) if px[n] else None) for n in px}
    print(json.dumps({'mcap': status, 'mode': st['mode'], 'alerts': len(al), 'held_for_digest': len(al) - len(al_now), 'digest': bool(news)}))
    asked = bool(reqs) and any(wants_holdings(t) for t in reqs)
    where_asked = bool(reqs) and any(wants_where(t) for t in reqs)
    other = (bool(reqs) and not asked and not where_asked and not lines_asked and not alert_asked and not order_asked and not gains_asked
             and not orders_asked and not price_did and not checks)
    print(json.dumps({'gains_message': (gains_did or '')[:1] or None, 'gains_asked': gains_asked, 'gains_evening': bool(eod)}))
    if lines_asked and not any(m.startswith(('✅ LINES', '⚪ LINES')) for m in tw_msgs):   # the tracker did not run this time
        tw_msgs.append("⚪ LINES NOT SET this time\nI could not read the wallets. Send the same message again in a few minutes.")
    amts = {}
    need_hold = bool((al_now or news or asked or where_asked or fl_cards or tw_msgs or oa_msgs or ok_msgs or o_cards or os.environ.get('SEND_TEST')) and cfg.get('mine'))
    rest_o = []; buy_o = []
    if need_hold:
        try: rest_o = resting_orders(cfg, st, bal=(lambda a: (B.get(a) or {}).get('JOB')) if B else job_bal)   # coins inside resting sell orders (private)
        except Exception: rest_o = []
        try: buy_o = buying_orders(cfg, st, B)   # money inside resting buy orders (private)
        except Exception: buy_o = []
    info = {}
    hold = my_holdings(cfg, px, amts, rest_o, B, buy_o, B_at, info) if need_hold else None
    print(json.dumps({'holdings_line': bool(hold), 'my_wallets': {n: len(v) for n, v in (cfg.get('mine') or {}).items()},
                      'owner_messages': None if reqs is None else len(reqs), 'holdings_asked': asked}))
    # Layout: short cards. The time line with the market caps; per card what happened and, when there is something
    # to do, the one thing to do; then the owner's money in one line. The holdings card comes with a "holdings" message.
    money = money_line(info, B_at) if cfg.get('mine') else None
    waiting = ob or waiting_line(open_orders(cfg, st, B))
    if fl_cards and (o_done or ob):   # after a trade: every order, filled or still waiting
        waiting = '\n'.join(['📋 YOUR ORDERS NOW:'] + o_done + [ob or 'Nothing else is waiting.'])
    for cards in (fl_cards + oa_msgs + o_cards + al_now + tw_msgs + ok_msgs, [news] if news else []):
        if cards:
            head, body = short_cards(now, px, cards, waiting, money)
            send([head], None, body)
    oc = None
    if asked or where_asked or orders_asked or price_did:
        try: oc = orders_card(cfg, B)   # every resting order with its next step (private)
        except Exception as e: print('order card failed', type(e).__name__)
    if asked or where_asked:   # the holdings card: the money, the JOB count, the orders, where the coins sit, gains, far lines
        try: far = far_lines(cfg, st, px, ((info.get('job') or (0, 0))[0] + (info.get('rest_coins') or 0)) if info else None)
        except Exception: far = None
        send([f'🕐 {ct_now()}' + ''.join(f" · {n} {capk(px[n] * SUP[n])}" for n in ('JOB', 'CHUMP') if px.get(n))], None,
             where_card(info, cfg, st, B, B_at, oc or ob, far, None if any(o['side'] in ('sell', 'buy') for o in ORD) else tw_status)
             or '👛 Could not read your balances this time. Tap Holdings again in a few minutes.')
    if (orders_asked or price_did) and not (asked or where_asked):   # the resting orders, on request or after a price was noted
        send([f'🕐 {ct_now()}'], None, '\n'.join(x for x in (price_did, oc or ob or 'No resting orders right now.') if x))
    for c in checks[:3]:   # "check 870k": where an order typed there would fill, and what the round trip would end with
        try: send([f'🕐 {ct_now()}'], None, check_reply(cfg, st, c, px))
        except SystemExit: raise
        except Exception as e: print('check reply failed', type(e).__name__)
    if gains_asked or eod:   # coins gained by trading: on request, and once an evening
        gb = eod if eod and not gains_asked else (gains_block(cfg, _ledger(st, _tw_key(cfg)), now, how=True)
                                                  or '🪙 No round trip yet: nothing sold and bought back so far.')
        send([f'🕐 {ct_now()}'], None, '\n'.join(x for x in (gains_did, gb) if x))
    if other and not (asked or where_asked):
        send([f'🕐 {ct_now()}', 'Tap Holdings (or send "holdings") and I reply with all your money, your JOB count and what sits where (coins, sell orders, buy orders, cash). '
                                   'Send "orders" for where each buy and sell order sits. Send "check" and a market cap (like check 870k) to see where an '
                                   'order typed there would fill. Send "gains" for the JOB you gained by trading, today and in total. '
                                   'Send "alert" and a market cap (like alert 2000000) to set your own JOB alert line; "alerts" lists them. Replies take up to 5 minutes.'])
    if os.environ.get('SEND_TEST'):
        tip = (f"Buy-back prices will be tap-to-copy, like this (JOB in SOL now): ⟦{sig4(float(PAIR['JOB']['priceNative']))}⟧"
               if tw_status and PAIR.get('JOB') else None)
        send([f'🕐 {ct_now()}', f"✅ Watcher is live. CHUMP ${status['CHUMP']/1e6:.2f}M · JOB ${status['JOB']/1e6:.2f}M · mode {st['mode']}"],
             '\n'.join(x for x in (tw_status, tip) if x) or None, hold)

if __name__ == '__main__':
    main()

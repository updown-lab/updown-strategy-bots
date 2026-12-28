#!/usr/bin/env python3
"""up_up_down_bid_5m.py - PAPER bot.
btc 5m. At T-118 s: pattern = official winners of the markets [T-900,T-600) and [T-600,T-300) + the running candle
[T-300,T) from Binance BTCUSDT 1m (close of the minute starting T-180 vs open of the minute starting T-300).
Pattern "UUD" -> PAPER post-only bid on Up at 0.50 for 10 USD (20 shares), resting T-120 .. T-5.
If the Up best ask is <= 0.50 at the decision, a post-only bid would cross -> REJECTED (no trade).
Fill, settled after the market: the public data-api taker prints of the market; filled iff an effective Up price < 0.50
traded in [T-120, T-5) (trade-through; effective price = p for Up prints, 1 - p for Down prints). Maker fee 0.
Reference (not traded): taker = first BUY Up print in [T-120, T-90) + fee from fees.py.
NO keys, NO orders, NO accounts: public HTTP reads only. Exits without PAPER_SAFE=1."""
import os, sys, json, time, requests
import fees
from paths import DATA_DIR
import oslock as fcntl
import dapi_v2
VERSION = 'up_up_down_bid_5m 1.0.1'
if os.environ.get('PAPER_SAFE') != '1':
    sys.exit('PAPER_SAFE=1 required (paper only)')
BASE = (DATA_DIR + '/up_up_down_bid_5m')
LED = BASE + '/ledger.jsonl'
HB = (DATA_DIR + '/.up_up_down_bid_5m_heartbeat')
GR = (DATA_DIR + '/gamma_results.jsonl')
PAT, SIDE, BID, USD = 'UUD', 'Up', 0.50, 10.0
S = requests.Session()


def wr(row):
    row.setdefault('t', round(time.time(), 3)); row['version'] = VERSION
    with open(LED, 'a') as f:
        f.write(json.dumps(row, separators=(',', ':')) + '\n'); f.flush(); os.fsync(f.fileno())


def winners(nbytes=4_000_000):
    """btc 5m official winners from the tail of gamma_results.jsonl: ts -> 'Up'/'Down'"""
    out = {}
    try:
        with open(GR, 'rb') as f:
            f.seek(0, 2); n = f.tell(); f.seek(max(0, n - nbytes)); data = f.read()
        for l in data.split(b'\n')[1 if n > nbytes else 0:]:
            if b'"btc"' not in l:
                continue
            try:
                r = json.loads(l)
            except Exception:
                continue
            if r.get('coin') == 'btc' and r.get('winner') in ('Up', 'Down'):
                out[int(r['ts'])] = r['winner']
    except Exception:
        pass
    return out


def get(url, params, tries=4):
    for i in range(tries):
        try:
            r = S.get(url, params=params, timeout=12)
            if r.status_code == 200:
                return r.json()
        except Exception:
            pass
        time.sleep(1.5 * (i + 1))
    return None


def running_candle(T):
    k = get('https://api.binance.com/api/v3/klines', {'symbol': 'BTCUSDT', 'interval': '1m', 'startTime': (T - 300) * 1000, 'limit': 3})
    if not k or len(k) < 3 or int(k[2][0]) // 1000 != T - 180 or int(k[0][0]) // 1000 != T - 300:
        return None, None
    o, c = float(k[0][1]), float(k[2][4])
    return ('U' if c > o else 'D'), (o, c)


def market(T):
    m = get('https://gamma-api.polymarket.com/markets', {'slug': 'btc-updown-5m-%d' % T})
    if not m:                                          # closed markets are only listed with closed=true
        m = get('https://gamma-api.polymarket.com/markets', {'slug': 'btc-updown-5m-%d' % T, 'closed': 'true'})
    if not m:
        return None
    m = m[0]
    toks = json.loads(m.get('clobTokenIds') or '[]'); outs = json.loads(m.get('outcomes') or '[]')
    if len(toks) != 2 or 'Up' not in outs:
        return None
    return {'cid': m.get('conditionId'), 'up': toks[outs.index('Up')], 'dn': toks[1 - outs.index('Up')]}


def best_ask(tok):
    b = get('https://clob.polymarket.com/book', {'token_id': tok})
    if not b:
        return None
    asks = [float(a['price']) for a in (b.get('asks') or []) if float(a.get('size', 0)) > 0]
    return min(asks) if asks else None


def prints(cid):
    return dapi_v2.market_trades(get, cid, True, max_rows=10000)


def settle_eval(T, cid):
    """-> dict(filled, min_eff, taker_px) or None if prints unavailable"""
    tr = prints(cid)
    if tr is None:
        return None
    eff = [float(x['price']) if x.get('outcome') == 'Up' else 1 - float(x['price'])
           for x in tr if T - 120 <= int(x.get('timestamp', 0)) < T - 5]
    buys = sorted((int(x['timestamp']), float(x['price'])) for x in tr
                  if T - 120 <= int(x.get('timestamp', 0)) < T - 90 and x.get('outcome') == 'Up' and x.get('side') == 'BUY')
    mn = min(eff) if eff else None
    return {'filled': mn is not None and mn < BID - 1e-9, 'min_eff': mn, 'n_window': len(eff),
            'taker_px': buys[0][1] if buys else None}


def selftest(Ts):
    W = winners(40_000_000)
    for T in Ts:
        m = market(T); ev = settle_eval(T, m['cid']) if m else None
        print(T, 'winners', W.get(T - 900), W.get(T - 600), 'win', W.get(T), 'eval', ev)


def main():
    os.makedirs(BASE, exist_ok=True)
    lk = open((DATA_DIR + '/locks/up_up_down_bid_5m.lock'), 'w')
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        sys.exit('another up_up_down_bid_5m runs')
    pend = {}                                          # T -> order row (awaiting settlement)
    if os.path.exists(LED):
        done = set()
        for l in open(LED):
            try:
                r = json.loads(l)
            except ValueError:               # half-written line after a crash
                continue
            if r.get('ev') == 'ORDER':
                pend[r['T']] = r
            elif r.get('ev') in ('SETTLE', 'VOID'):
                done.add(r['T'])
        pend = {T: r for T, r in pend.items() if T not in done}
    code_sha = __import__('hashlib').sha256(open(os.path.abspath(__file__), 'rb').read()).hexdigest()
    wr({'ev': 'START', 'pid': os.getpid(), 'code_sha256': code_sha, 'pending': len(pend)})
    seen, last_hb, last_st, start = set(), 0, 0, time.time()
    while True:
        now = time.time()
        T = (int(now) // 300 + 1) * 300                 # next market start
        if T - 118 <= now < T - 100 and T not in seen and T - 120 > start:
            seen.add(T)
            W = {}
            for _ in range(5):                         # official winners may lag a few seconds
                W = winners()
                if T - 900 in W and T - 600 in W:
                    break
                time.sleep(3)
            run, oc = running_candle(T)
            if T - 900 not in W or T - 600 not in W or run is None:
                wr({'ev': 'SKIP', 'T': T, 'why': 'no_pattern', 'w900': W.get(T - 900), 'w600': W.get(T - 600), 'run': run})
            else:
                pat = ('U' if W[T - 900] == 'Up' else 'D') + ('U' if W[T - 600] == 'Up' else 'D') + run
                if pat == PAT:
                    m = market(T); ask = best_ask(m['up']) if m else None
                    if not m:
                        wr({'ev': 'SKIP', 'T': T, 'why': 'no_market', 'pattern': pat})
                    else:
                        st = 'REJECTED' if (ask is not None and ask <= BID + 1e-9) else 'POSTED'
                        row = {'ev': 'ORDER', 'T': T, 'pattern': pat, 'side': SIDE, 'bid': BID, 'usd': USD,
                               'shares': USD / BID, 'status': st, 'up_ask': ask, 'cid': m['cid'], 'up': m['up'],
                               'binance_open_close': oc}
                        wr(row)
                        if st == 'POSTED':
                            pend[T] = row
                        else:
                            pend[T] = row              # settled too, to record what it would have done
                else:
                    wr({'ev': 'NOSIG', 'T': T, 'pattern': pat})
        W = winners() if (pend and now - last_st >= 30) else None
        if W is not None:
            last_st = now
        for T, row in (list(pend.items()) if W is not None else []):   # settlement after the market + 10 min, every 30 s
            if now < T + 900:
                continue
            if T not in W and now < T + 6 * 3600:
                continue
            ev = settle_eval(T, row['cid'])
            if ev is None and now < T + 6 * 3600:
                continue
            if T not in W or ev is None:
                wr({'ev': 'VOID', 'T': T, 'why': 'no_winner' if T not in W else 'no_prints'}); del pend[T]; continue
            won = 1 if W[T] == SIDE else 0
            filled = row['status'] == 'POSTED' and ev['filled']
            pnl = (row['shares'] * won - USD) if filled else 0.0
            tp = ev['taker_px']
            tpnl = None if tp is None else round((USD / tp) * won - USD - fees.rate('btc', '5m') * tp * (1 - tp) * (USD / tp), 4)
            wr({'ev': 'SETTLE', 'T': T, 'status': row['status'], 'filled': filled, 'won': won, 'winner': W[T],
                'pnl': round(pnl, 4), 'min_eff': ev['min_eff'], 'n_window': ev['n_window'],
                'taker_ref_px': tp, 'taker_ref_pnl': tpnl, 'would_win_if_unfilled': None if filled else won})
            del pend[T]
        if now - last_hb >= 5:
            last_hb = now
            open(HB, 'w').write(str(int(now)))
            json.dump({'ts': int(now), 'pending': len(pend), 'version': VERSION}, open(BASE + '/heartbeat.json', 'w'))
        time.sleep(0.5)


if __name__ == '__main__':
    if len(sys.argv) > 2 and sys.argv[1] == '--selftest':
        selftest([int(x) for x in sys.argv[2:]])
    else:
        main()

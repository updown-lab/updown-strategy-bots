#!/usr/bin/env python3
"""reversal_bid_15m.py - PAPER bot.
15m btc eth sol xrp bnb, slots :00 :15 :30 counted, :45 control. At T-120: letter 2 = official winner of the market
starting T-1800, letter 1 = CLOB last-trade Up price of the running market starting T-900. UU/DD -> PAPER post-only bid
on the reversal side at 0.50, 3 USD (6 shares), resting T-120 .. T-5; REJECTED if that side's best ask <= 0.50.
Fill, settled after the market from public data-api taker prints: a print hitting our bid side at our price in
[T-120, T-5] (strict trade-through also logged). Maker fee 0. NO keys, NO orders: public HTTP reads only."""
import os, sys, json, time, hashlib, requests
from paths import DATA_DIR
import oslock as fcntl
import dapi_v2
VERSION = 'reversal_bid_15m 1.0.0'
if os.environ.get('PAPER_SAFE') != '1':
    sys.exit('PAPER_SAFE=1 required (paper only)')
BASE = (DATA_DIR + '/reversal_bid_15m')
LED = BASE + '/ledger.jsonl'
HB = (DATA_DIR + '/.reversal_bid_15m_heartbeat')
GR = (DATA_DIR + '/gamma_results_mtf.jsonl')
COINS = ('btc', 'eth', 'sol', 'xrp', 'bnb')
L, BID, USD = 900, 0.50, 3.0
SHARES = USD / BID
S = requests.Session()


def wr(row):
    row.setdefault('t', round(time.time(), 3)); row['version'] = VERSION
    with open(LED, 'a') as f:
        f.write(json.dumps(row, separators=(',', ':')) + '\n'); f.flush(); os.fsync(f.fileno())


def winners(nbytes=3_000_000):
    """15m official winners from the tail of gamma_results_mtf.jsonl: (coin, ts) -> 'Up'/'Down'"""
    out = {}
    try:
        with open(GR, 'rb') as f:
            f.seek(0, 2); n = f.tell(); f.seek(max(0, n - nbytes)); data = f.read()
        for l in data.split(b'\n')[1 if n > nbytes else 0:]:
            if b'"15m"' not in l:
                continue
            try:
                r = json.loads(l)
            except Exception:
                continue
            if r.get('tf') == '15m' and r.get('coin') in COINS and r.get('winner') in ('Up', 'Down'):
                out[(r['coin'], int(r['ts']))] = r['winner']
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


def market(c, T):
    slug = '%s-updown-15m-%d' % (c, T)
    m = get('https://gamma-api.polymarket.com/markets', {'slug': slug})
    if not m:                                          # closed markets are only listed with closed=true
        m = get('https://gamma-api.polymarket.com/markets', {'slug': slug, 'closed': 'true'})
    if not m:
        return None
    m = m[0]
    toks = json.loads(m.get('clobTokenIds') or '[]'); outs = json.loads(m.get('outcomes') or '[]')
    if len(toks) != 2 or 'Up' not in outs:
        return None
    i = outs.index('Up')
    return {'cid': m.get('conditionId'), 'Up': toks[i], 'Down': toks[1 - i]}


def book(tok):
    b = get('https://clob.polymarket.com/book', {'token_id': tok})
    if not b:
        return None, None
    asks = [float(a['price']) for a in (b.get('asks') or []) if float(a.get('size', 0)) > 0]
    bids = [float(a['price']) for a in (b.get('bids') or []) if float(a.get('size', 0)) > 0]
    return (min(asks) if asks else None), (max(bids) if bids else None)


def last_trade(tok):
    r = get('https://clob.polymarket.com/last-trade-price', {'token_id': tok})
    try:
        return float(r['price'])
    except Exception:
        return None


def prints(cid):

    return dapi_v2.market_trades(get, cid, True, max_rows=10000)


def fill_eval(T, cid, side):
    """-> dict(touch, strict, n_window) or None if prints unavailable"""
    tr = prints(cid)
    if tr is None:
        return None
    touch = strict = False; n = 0
    for x in tr:
        ts = int(x.get('timestamp', 0))
        if not (T - 120 <= ts <= T - 5):
            continue
        n += 1
        p = float(x['price']); o = x.get('outcome'); sd = x.get('side')
        if o == side and sd == 'SELL':                 # someone sold our side into the bid
            touch |= p <= BID + 1e-9; strict |= p < BID - 1e-9
        elif o != side and sd == 'BUY':                # someone bought the other side = sold ours at 1 - p
            touch |= p >= BID - 1e-9; strict |= p > BID + 1e-9
    return {'touch': touch, 'strict': strict, 'n_window': n}


def decide(T, W):
    for c in COINS:
        slot = (T // 60) % 60
        base = {'T': T, 'coin': c, 'slot': slot, 'control': slot == 45, 'counted': slot != 45}
        w2 = W.get((c, T - 2 * L))
        if w2 is None:
            wr(dict(base, ev='SKIP', why='no_winner')); continue
        mr = market(c, T - L)
        lt = last_trade(mr['Up']) if mr else None
        if lt is None or abs(lt - 0.5) < 1e-9:
            wr(dict(base, ev='SKIP', why='no_provisional', last_trade=lt)); continue
        a1, b1 = book(mr['Up'])
        l1 = 'U' if lt > 0.5 else 'D'; l2 = 'U' if w2 == 'Up' else 'D'
        pat = l2 + l1
        if l1 != l2:
            wr(dict(base, ev='NOSIG', pattern=pat, last_trade=lt)); continue
        side = 'Down' if l1 == 'U' else 'Up'
        m = market(c, T)
        if not m:
            wr(dict(base, ev='SKIP', why='no_market', pattern=pat)); continue
        ask, bid = book(m[side])
        st = 'REJECTED' if (ask is not None and ask <= BID + 1e-9) else 'POSTED'
        row = dict(base, ev='ORDER', pattern=pat, side=side, bid=BID, usd=USD, shares=SHARES, status=st,
                   ask=ask, best_bid=bid, cid=m['cid'], prov_last_trade=lt, prov_book=[b1, a1])
        wr(row)
        PEND[(c, T)] = row


PEND = {}


def selftest():
    W = winners(20_000_000)
    T = (int(time.time()) // L) * L - 4 * L
    for c in COINS:
        m = market(c, T)
        ev = fill_eval(T, m['cid'], 'Up') if m else None
        print(c, T, 'w', W.get((c, T - 2 * L)), W.get((c, T - L)), W.get((c, T)), 'fill Up', ev)
    m = market('btc', (int(time.time()) // L) * L)
    print('running btc last trade', last_trade(m['Up']) if m else None, 'book', book(m['Up']) if m else None)


def main():
    os.makedirs(BASE, exist_ok=True)
    lk = open((DATA_DIR + '/locks/reversal_bid_15m.lock'), 'w')
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        sys.exit('another reversal_bid_15m runs')
    if os.path.exists(LED):
        done = set()
        for l in open(LED):
            try:
                r = json.loads(l)
            except ValueError:               # half-written line after a crash
                continue
            if r.get('ev') == 'ORDER':
                PEND[(r['coin'], r['T'])] = r
            elif r.get('ev') in ('SETTLE', 'VOID'):
                done.add((r['coin'], r['T']))
        for k in done:
            PEND.pop(k, None)
    code_sha = hashlib.sha256(open(os.path.abspath(__file__), 'rb').read()).hexdigest()
    wr({'ev': 'START', 'pid': os.getpid(), 'code_sha256': code_sha, 'pending': len(PEND)})
    seen, last_hb, last_st, start = set(), 0, 0, time.time()
    while True:
        now = time.time()
        T = (int(now) // L + 1) * L                     # next market start
        if T - 120 <= now < T - 90 and T not in seen and T - 125 > start:
            seen.add(T)
            W = {}
            for _ in range(6):                         # official winners may lag
                W = winners()
                if all((c, T - 2 * L) in W for c in COINS):
                    break
                time.sleep(3)
            decide(T, W)
        W = winners() if (PEND and now - last_st >= 30) else None
        if W is not None:
            last_st = now
        for k, row in (list(PEND.items()) if W is not None else []):   # settle after the end + 10 min
            c, T = k
            if now < T + L + 600:
                continue
            if k not in W and now < T + 6 * 3600:
                continue
            ev = fill_eval(T, row['cid'], row['side']) if row['status'] == 'POSTED' else {'touch': False, 'strict': False, 'n_window': None}
            if ev is None and now < T + 6 * 3600:
                continue
            if k not in W or ev is None:
                wr({'ev': 'VOID', 'T': T, 'coin': c, 'why': 'no_winner' if k not in W else 'no_prints'}); del PEND[k]; continue
            won = 1 if W[k] == row['side'] else 0
            f1 = row['status'] == 'POSTED' and ev['touch']; f2 = row['status'] == 'POSTED' and ev['strict']
            wr({'ev': 'SETTLE', 'T': T, 'coin': c, 'slot': row['slot'], 'control': row['control'], 'counted': row['counted'],
                'status': row['status'], 'side': row['side'], 'winner': W[k], 'won': won,
                'filled': f1, 'pnl': round(SHARES * won - USD, 4) if f1 else 0.0,
                'filled_strict': f2, 'pnl_strict': round(SHARES * won - USD, 4) if f2 else 0.0,
                'n_window': ev['n_window']})
            del PEND[k]
        if now - last_hb >= 5:
            last_hb = now
            open(HB, 'w').write(str(int(now)))
            json.dump({'ts': int(now), 'pending': len(PEND), 'version': VERSION}, open(BASE + '/heartbeat.json', 'w'))
        time.sleep(0.5)


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == '--selftest':
        selftest()
    else:
        main()

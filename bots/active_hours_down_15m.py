#!/usr/bin/env python3
"""active_hours_down_15m.py - PAPER bot.
15m btc eth sol xrp bnb. At T+2 s (up to T+45 s): letter 2 = official winner of the market starting T-1800, letter 1 =
CLOB last-trade Up price of the market starting T-900 (just ended), 4 h class = activity class of the block containing T (data/market_class.json,
see README). Pattern UD -> PAPER taker buy of Down on market T: 5 shares walked on the live ask book, fee: fees.py.
Arms: primary = btc & ACTIVE; replica = other coins & ACTIVE; control = any coin & CALM/MID. Settled on the official
winner (gamma_results_mtf.jsonl). NO keys, NO orders: public HTTP reads only."""
import os, sys, json, time, hashlib, requests
import fees
from paths import DATA_DIR
import oslock as fcntl
VERSION = 'active_hours_down_15m 1.0.1'
if os.environ.get('PAPER_SAFE') != '1':
    sys.exit('PAPER_SAFE=1 required (paper only)')
BASE = (DATA_DIR + '/active_hours_down_15m')
LED = BASE + '/ledger.jsonl'
HB = (DATA_DIR + '/.active_hours_down_15m_heartbeat')
GR = (DATA_DIR + '/gamma_results_mtf.jsonl')
MS = (DATA_DIR + '/market_class.json')
COINS = ('btc', 'eth', 'sol', 'xrp', 'bnb')
L, BLOCK, SHARES, FEE = 900, 14400, 5.0, fees.rate('btc', '15m')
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


def block_class(T):
    """4 h activity class of the block containing T, or None if market_class.json has no class for it"""
    try:
        s = json.load(open(MS))
        if int(s.get('block', 0)) == (T // BLOCK) * BLOCK and s.get('class') in ('CALM', 'MID', 'ACTIVE'):
            return s['class']
    except Exception:
        pass
    return None


def get(url, params, tries=4):
    for i in range(tries):
        try:
            r = S.get(url, params=params, timeout=12)
            if r.status_code == 200:
                return r.json()
        except Exception:
            pass
        time.sleep(1.0 * (i + 1))
    return None


MK = {}


def market(c, T):
    if (c, T) in MK:
        return MK[(c, T)]
    slug = '%s-updown-15m-%d' % (c, T)
    m = get('https://gamma-api.polymarket.com/markets', {'slug': slug}, tries=2)
    if not m:                                          # closed markets are only listed with closed=true
        m = get('https://gamma-api.polymarket.com/markets', {'slug': slug, 'closed': 'true'}, tries=2)
    if not m:                                          # just-ended markets are in neither list; the event lists them
        e = get('https://gamma-api.polymarket.com/events', {'slug': slug}, tries=3)
        m = e[0].get('markets') if e else None
    if not m:
        return None
    m = m[0]
    toks = json.loads(m.get('clobTokenIds') or '[]'); outs = json.loads(m.get('outcomes') or '[]')
    if len(toks) != 2 or 'Up' not in outs:
        return None
    i = outs.index('Up')
    MK[(c, T)] = {'cid': m.get('conditionId'), 'Up': toks[i], 'Down': toks[1 - i]}
    return MK[(c, T)]


def last_trade(tok):
    r = get('https://clob.polymarket.com/last-trade-price', {'token_id': tok})
    try:
        return float(r['price'])
    except Exception:
        return None


def walk_asks(tok, need=SHARES):
    """-> (avg price for `need` shares walked on the ask book, best ask, best ask size, depth ok) or Nones"""
    b = get('https://clob.polymarket.com/book', {'token_id': tok}, tries=2)
    if not b:
        return None, None, None, False
    asks = sorted((float(a['price']), float(a['size'])) for a in (b.get('asks') or []) if float(a.get('size', 0)) > 0)
    if not asks:
        return None, None, None, False
    left, cost = need, 0.0
    for p, s in asks:
        q = min(left, s); cost += q * p; left -= q
        if left <= 1e-9:
            break
    return (round(cost / need, 4) if left <= 1e-9 else None), asks[0][0], asks[0][1], left <= 1e-9


def decide(T):
    t_dec = time.time()
    cls = block_class(T)
    while cls is None and time.time() < T + 45:
        time.sleep(1); cls = block_class(T)
    W = winners()
    while not all((c, T - 2 * L) in W for c in COINS) and time.time() < T + 45:
        time.sleep(2); W = winners()
    for c in COINS:
        base = {'T': T, 'coin': c, 'class': cls}
        if cls is None:
            wr(dict(base, ev='SKIP', why='no_class')); continue
        w2 = W.get((c, T - 2 * L))
        if w2 is None:
            wr(dict(base, ev='SKIP', why='no_winner')); continue
        prev = market(c, T - L)
        lt = last_trade(prev['Up']) if prev else None
        if lt is None or abs(lt - 0.5) < 1e-9:
            wr(dict(base, ev='SKIP', why='no_provisional', last_trade=lt)); continue
        pat = ('U' if w2 == 'Up' else 'D') + ('U' if lt > 0.5 else 'D')
        if pat != 'UD':
            wr(dict(base, ev='NOSIG', pattern=pat, last_trade=lt)); continue
        arm = 'control' if cls != 'ACTIVE' else ('primary' if c == 'btc' else 'replica')
        m = market(c, T)
        if not m:
            wr(dict(base, ev='SKIP', why='no_market', pattern=pat, arm=arm)); continue
        px, ask, ask_sz, ok = walk_asks(m['Down'])
        if px is None:
            wr(dict(base, ev='SKIP', why='no_depth', pattern=pat, arm=arm, ask=ask)); continue
        row = dict(base, ev='ORDER', pattern=pat, arm=arm, side='Down', shares=SHARES, price=px, ask=ask, ask_size=ask_sz,
                   fee=round(FEE * px * (1 - px) * SHARES, 5), cid=m['cid'], prov_last_trade=lt,
                   delay_s=round(time.time() - T, 2), dec_start_s=round(t_dec - T, 2))
        wr(row)
        PEND[(c, T)] = row


PEND = {}


def selftest():
    W = winners(20_000_000)
    T = (int(time.time()) // L) * L
    print('class of running block', block_class(T))
    for c in COINS:
        prev = market(c, T - L)
        print(c, 'L2', W.get((c, T - 2 * L)), 'prev last trade', last_trade(prev['Up']) if prev else None,
              'Down book walk 5 sh', walk_asks(market(c, T)['Down']))


def main():
    os.makedirs(BASE, exist_ok=True)
    lk = open((DATA_DIR + '/locks/active_hours_down_15m.lock'), 'w')
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        sys.exit('another active_hours_down_15m runs')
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
        T = (int(now) // L) * L                         # running market start
        if T + 2 <= now < T + 30 and T not in seen and T > start:
            seen.add(T)
            decide(T)
        if now >= T + 600 and (COINS[-1], T) not in MK:   # cache the running markets' tokens for the next decision
            for c in COINS:
                market(c, T)
            for k in [k for k in MK if k[1] < T - 2 * L]:
                del MK[k]
        W = winners() if (PEND and now - last_st >= 30) else None
        if W is not None:
            last_st = now
        for k, row in (list(PEND.items()) if W is not None else []):   # settle after the end + 10 min
            c, T0 = k
            if now < T0 + L + 600:
                continue
            if k not in W:
                if now >= T0 + 6 * 3600:
                    wr({'ev': 'VOID', 'T': T0, 'coin': c, 'why': 'no_winner'}); del PEND[k]
                continue
            won = 1 if W[k] == row['side'] else 0
            l1 = W.get((c, T0 - L))
            wr({'ev': 'SETTLE', 'T': T0, 'coin': c, 'arm': row['arm'], 'class': row['class'],
                'side': row['side'], 'winner': W[k], 'won': won, 'price': row['price'], 'fee': row['fee'],
                'pnl': round(SHARES * (won - row['price']) - row['fee'], 4),
                'l1_official': l1, 'l1_match': (l1 == 'Down') if l1 else None})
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

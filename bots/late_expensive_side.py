#!/usr/bin/env python3
"""late_expensive_side.py - PAPER bot. Buys the expensive side of a btc 5m market when Bitcoin has moved little.
Two arms, each at most one trade per market:
  LATE : 210 .. 269 s after the open     EARLY: 30 .. 89 s after the open
Every 10 s in the window the books of both tokens are read. The first time a side's mid is in [0.65, 0.90] is the only
check of that window: if Bitcoin's move since the open is below 1 sigma (|price now - close at T-1| / (s10 * sqrt(j + 1)),
s10 = standard deviation of 10 s changes in the hour before the open, Binance 1 s klines), the side is bought: 10 USD
walked over its asks (<= 0.99), taker fee from fees.py. Otherwise that window makes no trade.
Held to the official result. Needs truth_collector.py running. Usage: PAPER_SAFE=1 python late_expensive_side.py"""
import os, sys, json, time, math
import requests
import fees
from paths import DATA_DIR
import oslock as fcntl
VERSION = 'late_expensive_side 1.0.1'
OUT = DATA_DIR + '/late_expensive_side'
LED = OUT + '/ledger.jsonl'
HB = DATA_DIR + '/.late_expensive_side_heartbeat'
TRUTH = DATA_DIR + '/gamma_results.jsonl'
BN = ('https://data-api.binance.vision', 'https://api.binance.com')
ARMS = {'LATE': range(21, 27), 'EARLY': range(3, 9)}
STAKE, FEE = 10.0, fees.rate('btc', '5m')
S = requests.Session(); S.headers.update({'User-Agent': 'pm-paper-bots/1.0'})


def wr(row):
    row.setdefault('t', round(time.time(), 3)); row['version'] = VERSION
    with open(LED, 'a') as f:
        f.write(json.dumps(row, separators=(',', ':')) + '\n')


def get(url, params=None):
    for _ in range(3):
        try:
            r = S.get(url, params=params, timeout=8)
            if r.status_code == 200:
                return r.json()
        except Exception:
            pass
        time.sleep(0.5)
    return None


def tokens(T):
    d = get('https://gamma-api.polymarket.com/events', {'slug': 'btc-updown-5m-%d' % T})
    try:
        m = d[0]['markets'][0]
        outs = json.loads(m['outcomes']); toks = json.loads(m['clobTokenIds'])
        return {'Up': toks[outs.index('Up')], 'Down': toks[outs.index('Down')]}
    except Exception:
        return None


def btc_hour(T):
    """closes of the 1 s klines in [T-3600, T) -> (close at T-1, s10)"""
    closes = {}
    for h in BN:
        closes.clear(); ok = True
        for a in range(T - 3600, T, 1000):
            d = get(h + '/api/v3/klines', {'symbol': 'BTCUSDT', 'interval': '1s', 'startTime': a * 1000, 'limit': 1000})
            if not d:
                ok = False; break
            for k in d:
                s = int(k[0]) // 1000
                if T - 3600 <= s < T:
                    closes[s] = float(k[4])
        if ok and len(closes) > 3000:
            break
    if len(closes) < 3000:
        return None
    seq = []; last = None
    for s in range(T - 3600, T):
        last = closes.get(s, last)
        if last is not None:
            seq.append(last)
    tens = seq[::10]
    diffs = [b - a for a, b in zip(tens, tens[1:])]
    mu = sum(diffs) / len(diffs)
    s10 = math.sqrt(sum((x - mu) ** 2 for x in diffs) / len(diffs))
    return seq[-1], s10


def btc_now():
    for h in BN:
        d = get(h + '/api/v3/ticker/price', {'symbol': 'BTCUSDT'})
        if d and 'price' in d:
            return float(d['price'])
    return None


def book(tok):
    b = get('https://clob.polymarket.com/book', {'token_id': tok})
    if not b:
        return None
    try:
        bids = sorted((float(x['price']) for x in b.get('bids') or []), reverse=True)
        asks = sorted((float(x['price']), float(x['size'])) for x in b.get('asks') or [] if float(x['price']) > 0)
    except (TypeError, ValueError, KeyError, AttributeError):   # malformed answer
        return None
    return bids, asks


def walk(asks):
    usd = sh = 0.0
    for p, sz in asks:
        if p > 0.99:
            break
        take = min(sz, (STAKE - usd) / p); sh += take; usd += take * p
        if usd >= STAKE - 1e-9:
            break
    if sh <= 0:
        return None
    vw = usd / sh
    return {'shares': round(sh, 6), 'usd': round(usd, 6), 'vwap': round(vw, 6), 'fee': round(FEE * vw * (1 - vw) * sh, 6),
            'partial': usd < STAKE - 1e-6}


def main():
    if os.environ.get('PAPER_SAFE') != '1':
        sys.exit('PAPER_SAFE=1 required')
    os.makedirs(OUT, exist_ok=True)
    lk = open(DATA_DIR + '/locks/late_expensive_side.lock', 'w')
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        sys.exit('another late_expensive_side runs')
    openp, seen = {}, set()                  # seen: (arm, T) already checked before a restart
    if os.path.exists(LED):
        for l in open(LED):
            try:
                r = json.loads(l)
            except Exception:
                continue
            if r.get('ev') in ('FILL', 'SKIP', 'NOFILL', 'NOCHECK'):
                seen.add((r['arm'], int(r['T'])))
            if r.get('ev') == 'FILL':
                openp[r['key']] = r
            elif r.get('ev') == 'SETTLE':
                openp.pop(r['key'], None)
    wr({'ev': 'START', 'pid': os.getpid(), 'open': len(openp),
        'sha256': __import__('hashlib').sha256(open(os.path.abspath(__file__), 'rb').read()).hexdigest()})
    cur = None; truth = {}; toff = 0
    while True:
        now = time.time(); T = int(now) // 300 * 300
        if cur is None or cur['T'] != T:
            cur = {'T': T, 'tok': None, 'btc': None, 'done': {a for a, t0 in seen if t0 == T}, 'ready': False}
        if not cur['ready'] and now >= T + 5:
            cur['tok'] = tokens(T); cur['btc'] = btc_hour(T); cur['ready'] = True
            wr({'ev': 'CANDLE', 'T': T, 'tokens_ok': cur['tok'] is not None, 'btc_open': cur['btc'][0] if cur['btc'] else None,
                's10': round(cur['btc'][1], 4) if cur['btc'] else None})
        if cur['ready'] and cur['tok'] and cur['btc']:
            for arm, steps in ARMS.items():
                if arm in cur['done']:
                    continue
                j = int((now - T - 2) // 10)
                if j not in steps:
                    if j > max(steps):
                        cur['done'].add(arm); wr({'ev': 'NOCHECK', 'arm': arm, 'T': T, 'why': 'no side in 0.65-0.90 in the window'})
                    continue
                if now < T + 10 * j + 2 or ('mark', arm, j) in cur['done']:
                    continue
                cur['done'].add(('mark', arm, j))
                bk = {s: book(t) for s, t in cur['tok'].items()}
                mids = {}
                for s, x in bk.items():
                    if x and x[0] and x[1]:
                        mids[s] = (x[0][0] + x[1][0][0]) / 2
                side = next((s for s in ('Up', 'Down') if s in mids and 0.65 <= mids[s] <= 0.90), None)
                if side is None:
                    continue
                cur['done'].add(arm)
                p = btc_now(); o, s10 = cur['btc']
                zm = abs(p - o) / (s10 * math.sqrt(j + 1)) if (p is not None and s10 > 0) else None
                base = {'arm': arm, 'T': T, 'step': j, 'side': side, 'mid': round(mids[side], 4), 'btc_move': None if p is None else round(p - o, 2),
                        'zmove': None if zm is None else round(zm, 3)}
                if zm is None or zm >= 1:
                    wr(dict(base, ev='SKIP', why='btc moved >= 1 sigma' if zm is not None else 'no btc price')); continue
                f = walk(bk[side][1])
                if f is None:
                    wr(dict(base, ev='NOFILL', why='no asks <= 0.99')); continue
                key = '%s|%d' % (arm, T)
                row = dict(base, ev='FILL', key=key, **f, t_rel=round(time.time() - T, 2)); wr(row); openp[key] = row
        if os.path.exists(TRUTH):
            with open(TRUTH) as fh:
                fh.seek(toff)
                for line in fh:
                    if not line.endswith('\n'):
                        break
                    toff += len(line)
                    try:
                        d = json.loads(line)
                    except Exception:
                        continue
                    if d.get('coin') == 'btc' and 'tf' not in d and d.get('winner') in ('Up', 'Down'):
                        truth[int(d['ts'])] = d['winner']
        for key, o_ in list(openp.items()):
            w = truth.get(int(o_['T']))
            if w is None:
                continue
            won = int(w == o_['side'])
            wr({'ev': 'SETTLE', 'key': key, 'arm': o_['arm'], 'T': o_['T'], 'side': o_['side'], 'winner': w, 'won': won,
                'vwap': o_['vwap'], 'pnl': round(o_['shares'] * won - o_['usd'] - o_['fee'], 6)})
            del openp[key]
        try:
            with open(HB + '.tmp', 'w') as f:
                f.write(str(int(time.time())))
            os.replace(HB + '.tmp', HB)
        except OSError:                      # another program has the file open (Windows)
            pass
        time.sleep(0.5)


if __name__ == '__main__':
    main()

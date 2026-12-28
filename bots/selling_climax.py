#!/usr/bin/env python3
"""selling_climax.py - PAPER bot. Buys Up after a heavy, wide falling candle ("selling climax").
Signal: the btc 5m candle that just closed (Binance BTCUSDT spot) has a volume and a high-low range above fixed cuts and
closed down. Then Up is bought in the next two Polymarket btc 5m markets, 10 USD each, by walking the asks read 10 s after
each market opens. Taker fee from fees.py. Every signal starts its own two buys. Held to the official result.
  strict (default): volume >= 158.2652 BTC and range >= 109.47 USD (top 5 % and top third of September 2026)
  loose:            volume >= 85.3513 BTC and range >= 82.0 USD (top 15 % and top half)
The cuts are fixed numbers from one month. In a calmer or busier market they will fire less or more often.
Needs truth_collector.py running (it settles the trades). Usage: PAPER_SAFE=1 python selling_climax.py [loose]"""
import os, sys, json, time
import requests
import fees
from paths import DATA_DIR
import oslock as fcntl
NAME = 'selling_climax_loose' if 'loose' in sys.argv[1:] else 'selling_climax'
VERSION = NAME + ' 1.0.1'
VOL_CUT, RNG_CUT = (85.3513, 82.0) if NAME.endswith('loose') else (158.2652, 109.47)
STAKE, FEE = 10.0, fees.rate('btc', '5m')
OUT = DATA_DIR + '/' + NAME
LED = OUT + '/ledger.jsonl'
HB = DATA_DIR + '/.%s_heartbeat' % NAME
TRUTH = DATA_DIR + '/gamma_results.jsonl'
BN = ('https://data-api.binance.vision/api/v3/klines', 'https://api.binance.com/api/v3/klines')
S = requests.Session(); S.headers.update({'User-Agent': 'pm-paper-bots/1.0'})


def wr(row):
    row.setdefault('t', round(time.time(), 3)); row['version'] = VERSION
    with open(LED, 'a') as f:
        f.write(json.dumps(row, separators=(',', ':')) + '\n')


def get(url, params=None):
    for _ in range(3):
        try:
            r = S.get(url, params=params, timeout=10)
            if r.status_code == 200:
                return r.json()
        except Exception:
            pass
        time.sleep(1)
    return None


def kline(t0):
    for u in BN:
        d = get(u, {'symbol': 'BTCUSDT', 'interval': '5m', 'startTime': t0 * 1000, 'limit': 1})
        if d and int(d[0][0]) // 1000 == t0:
            return d[0]
    return None


def up_token(T):
    d = get('https://gamma-api.polymarket.com/events', {'slug': 'btc-updown-5m-%d' % T})
    try:
        m = d[0]['markets'][0]
        outs = json.loads(m['outcomes']); toks = json.loads(m['clobTokenIds'])
        return toks[outs.index('Up')]
    except Exception:
        return None


def walk(token):
    b = get('https://clob.polymarket.com/book', {'token_id': token})
    try:
        asks = sorted((float(a['price']), float(a['size'])) for a in b['asks'] if float(a['price']) > 0)
    except (TypeError, ValueError, KeyError):   # no answer or malformed answer
        return None
    if not asks:
        return None
    usd = sh = 0.0
    for p, sz in asks:
        if p > 0.99:
            break
        take = min(sz, (STAKE - usd) / p)
        sh += take; usd += take * p
        if usd >= STAKE - 1e-9:
            break
    if sh <= 0:
        return None
    vw = usd / sh
    return {'shares': round(sh, 6), 'usd': round(usd, 6), 'vwap': round(vw, 6), 'best_ask': asks[0][0],
            'fee': round(FEE * vw * (1 - vw) * sh, 6), 'partial': usd < STAKE - 1e-6}


def main():
    if os.environ.get('PAPER_SAFE') != '1':
        sys.exit('PAPER_SAFE=1 required')
    os.makedirs(OUT, exist_ok=True)
    lk = open(DATA_DIR + '/locks/%s.lock' % NAME, 'w')
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        sys.exit('another %s runs' % NAME)
    pending, openp, seen = [], {}, set()          # pending buys (candle T, signal T); open fills key -> row
    if os.path.exists(LED):                      # restart: rebuild pending buys and open fills
        sig, done = set(), set()
        for l in open(LED):
            try:
                r = json.loads(l)
            except Exception:
                continue
            if r.get('ev') == 'SIGNAL':
                sig.add(r['T'])
            elif r.get('ev') in ('FILL', 'NOFILL'):
                done.add(r['key'])
                if r['ev'] == 'FILL':
                    openp[r['key']] = r
            elif r.get('ev') == 'SETTLE':
                openp.pop(r['key'], None)
            if r.get('ev') == 'CANDLE':
                seen.add(r['T'])
        for T in sig:
            for j in (0, 1):
                key = '%d|%d' % (T, T + 300 * j)
                if key not in done and T + 300 * j + 60 > time.time():
                    pending.append((T + 300 * j, T, key))
    wr({'ev': 'START', 'pid': os.getpid(), 'vol_cut': VOL_CUT, 'rng_cut': RNG_CUT, 'pending': len(pending), 'open': len(openp),
        'sha256': __import__('hashlib').sha256(open(os.path.abspath(__file__), 'rb').read()).hexdigest()})
    truth, toff = {}, 0
    while True:
        now = time.time()
        T = int(now) // 300 * 300                 # the candle opening now
        # 1) the candle that just closed (T-300), once, from 3 s after the open
        if now >= T + 3 and T not in seen:
            k = kline(T - 300)
            if k is not None and int(k[6]) // 1000 < now:
                o, h, l, c, v = float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[5])
                sigl = v >= VOL_CUT and (h - l) >= RNG_CUT and c < o
                wr({'ev': 'CANDLE', 'T': T, 'prev_open': T - 300, 'o': o, 'h': h, 'l': l, 'c': c, 'vol': v, 'signal': sigl})
                seen.add(T)
                if sigl:
                    wr({'ev': 'SIGNAL', 'T': T, 'vol': v, 'range': round(h - l, 2)})
                    for j in (0, 1):
                        pending.append((T + 300 * j, T, '%d|%d' % (T, T + 300 * j)))
            elif now > T + 60:
                wr({'ev': 'ERROR', 'T': T, 'err': 'no closed Binance kline'}); seen.add(T)
        # 2) buys due: 10 s after their candle's open
        for item in list(pending):
            C, Tsig, key = item
            if now >= C + 10:
                pending.remove(item)
                if now > C + 60:
                    wr({'ev': 'NOFILL', 'key': key, 'T': C, 'signal_T': Tsig, 'why': 'too_late'}); continue
                tok = up_token(C)
                f = walk(tok) if tok else None
                if f is None:
                    wr({'ev': 'NOFILL', 'key': key, 'T': C, 'signal_T': Tsig, 'why': 'no_token' if not tok else 'no_asks'})
                    continue
                row = {'ev': 'FILL', 'key': key, 'T': C, 'signal_T': Tsig, 'side': 'Up', 'token': tok, **f, 't_rel': round(time.time() - C, 2)}
                wr(row); openp[key] = row
        # 3) settlement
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
        for key, o in list(openp.items()):
            w = truth.get(int(o['T']))
            if w is None:
                continue
            won = int(w == 'Up')
            pnl = o['shares'] * won - o['usd'] - o['fee']
            wr({'ev': 'SETTLE', 'key': key, 'T': o['T'], 'signal_T': o['signal_T'], 'winner': w, 'won': won,
                'vwap': o['vwap'], 'pnl': round(pnl, 6)})
            del openp[key]
        try:
            with open(HB + '.tmp', 'w') as f:
                f.write(str(int(time.time())))
            os.replace(HB + '.tmp', HB)
        except OSError:                      # another program has the file open (Windows)
            pass
        time.sleep(1)


if __name__ == '__main__':
    main()

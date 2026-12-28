#!/usr/bin/env python3
"""average_price_futures.py - average-settlement model with the CURRENT Bitcoin price taken from Binance USD-M FUTURES (bookTicker
mid, minus the futures-spot basis averaged over the last 60 s); futures lead spot by ~1 s.
PAPER only (no keys, no orders). Idea: a model of the 60 s average settlement wins when it sees Bitcoin before the
market prices it, and loses when it is late. This bot measures whether this machine is fast enough.
Settlement rule (gamma text): Up iff mean(P[T+240, T+300))
>= mean(P[T-60, T)).
Every second (T+20 .. T+295 s): Bitcoin = Binance BTCUSDT aggTrade websocket (last trade price per second; REST 1 s
klines to fill the history at start and after gaps); model P(Up) (sigma1 = sd of 1 s
changes over the last 900 s); books of both tokens by one POST /books. Arms (one paper trade per arm per candle):
  m05 : P(side) - ask - fee(ask) > 0.05, any time T+20 .. T+295
  m10 : same with 0.10
  m05last : 0.05, only T+240 .. T+295
A trade walks the side's asks for 10 USD, using only levels p with P(side) - p - fee(p) > margin; taker fee: fees.py.
After a trade the best ask of that token is logged again at +2, +5, +10 s (how fast the market moved).
Held to the official result (data/gamma_results.jsonl). Ledger data/average_price_futures/ledger.jsonl,
heartbeat data/.average_price_futures_heartbeat.  Usage: PAPER_SAFE=1 python3 average_price_futures.py"""
import os, sys, json, time, math, threading, collections
import fees
from paths import DATA_DIR
import oslock as fcntl
import requests, websocket
VERSION = 'average_price_futures 1.0.1'
OUT = (DATA_DIR + '/average_price_futures')
LED = OUT + '/ledger.jsonl'
HB = (DATA_DIR + '/.average_price_futures_heartbeat')
TRUTH = (DATA_DIR + '/gamma_results.jsonl')
ARMS = (('m05', 20, 295, 0.05), ('m10', 20, 295, 0.10), ('m05last', 240, 295, 0.05))
STAKE, FEE = 10.0, fees.rate('btc', '5m')
S = requests.Session(); S.headers.update({'User-Agent': 'pm-paper-bots/1.0'})
LAST = {}                      # second -> last Binance trade price in that second
WS = {'last_msg': 0.0, 'last_trade_ms': 0, 'drops': 0}
FLAST = {}                     # second -> last futures bookTicker mid in that second
FWS = {'last_msg': 0.0, 'mid': None, 'drops': 0}
LOCK = threading.Lock()
fee = lambda p: FEE * p * (1 - p)
Phi = lambda z: 0.5 * (1 + math.erf(z / math.sqrt(2)))


def wr(row):
    row.setdefault('t', round(time.time(), 3)); row['version'] = VERSION
    with open(LED, 'a') as f:
        f.write(json.dumps(row, separators=(',', ':')) + '\n')


def get(url, params=None, js=None):
    for _ in range(2):
        try:
            r = S.post(url, json=js, timeout=3) if js is not None else S.get(url, params=params, timeout=5)
            if r.status_code == 200:
                return r.json()
        except Exception:
            pass
    return None


def ws_thread():
    def on_msg(ws, m):
        try:
            d = json.loads(m); p = float(d['p']); ts = int(d['T'])
        except Exception:
            return
        with LOCK:
            LAST[ts // 1000] = p
        WS['last_msg'] = time.time(); WS['last_trade_ms'] = ts
    while True:
        try:
            ws = websocket.WebSocketApp('wss://stream.binance.com:9443/ws/btcusdt@aggTrade', on_message=on_msg)
            ws.run_forever(ping_interval=20, ping_timeout=10)
        except Exception:
            pass
        WS['drops'] += 1
        time.sleep(1)


def fut_thread():
    def on_msg(ws, m):
        try:
            d = json.loads(m); mid = (float(d['b']) + float(d['a'])) / 2
        except Exception:
            return
        now = time.time()
        with LOCK:
            FLAST[int(now)] = mid
        FWS['last_msg'] = now; FWS['mid'] = mid
    while True:
        try:
            ws = websocket.WebSocketApp('wss://fstream.binance.com/ws/btcusdt@bookTicker', on_message=on_msg)
            ws.run_forever(ping_interval=20, ping_timeout=10)
        except Exception:
            pass
        FWS['drops'] += 1
        time.sleep(1)


def fseries(a, z):
    with LOCK:
        out = []; last = None
        for s in range(a - 30, z):
            if s in FLAST:
                last = FLAST[s]
            if s >= a:
                out.append(last)
    return out


def backfill(a, z):
    """REST 1 s klines [a, z): close per second into LAST (never overwrites a second the websocket already has)"""
    for h in ('https://data-api.binance.vision', 'https://api.binance.com'):
        ok = True
        for s in range(a, z, 1000):
            d = get(h + '/api/v3/klines', {'symbol': 'BTCUSDT', 'interval': '1s', 'startTime': s * 1000, 'limit': 1000})
            if d is None:
                ok = False; break
            with LOCK:
                for k in d:
                    sec = int(k[0]) // 1000
                    if a <= sec < z and sec not in LAST:
                        LAST[sec] = float(k[4])
        if ok:
            return True
    return False


def series(a, z):
    """forward-filled prices for seconds a .. z-1 (None if the first is unknown and nothing before it)"""
    with LOCK:
        out = []; last = None
        for s in range(a - 30, z):
            if s in LAST:
                last = LAST[s]
            if s >= a:
                out.append(last)
    return None if any(x is None for x in out) else out


def model(T, now):
    t = int(now)
    ref = series(T - 60, T); hist = series(t - 900, t)
    if ref is None or hist is None:
        return None
    A0 = sum(ref) / 60
    fs = fseries(t - 60, t)
    pairs = [(f_, s_) for f_, s_ in zip(fs, hist[-60:]) if f_ is not None]
    if len(pairs) < 30 or FWS['mid'] is None:
        return None
    basis = sum(f_ - s_ for f_, s_ in pairs) / len(pairs)
    x = FWS['mid'] - basis                         # current price from futures, in spot terms
    d = [b - a for a, b in zip(hist, hist[1:])]
    mu = sum(d) / len(d); s1 = math.sqrt(sum((v - mu) ** 2 for v in d) / len(d))
    if s1 <= 0:
        return None
    if t <= T + 240:
        m = T + 240 - t; mean, var = x, s1 * s1 * (m + 61 * 121 / 360)
    else:
        part = series(T + 240, t - 1); n = T + 300 - t
        if part is None:
            return None
        mean, var = (sum(part) + x + n * x) / 60, s1 * s1 * n * (n + 1) * (2 * n + 1) / 6 / 3600
    return Phi((mean - A0) / math.sqrt(var)) if var > 0 else float(mean >= A0), A0, x, s1


def tokens(T):
    d = get('https://gamma-api.polymarket.com/events', {'slug': 'btc-updown-5m-%d' % T})
    try:
        m = d[0]['markets'][0]
        outs = json.loads(m['outcomes']); toks = json.loads(m['clobTokenIds'])
        return {'Up': toks[outs.index('Up')], 'Down': toks[outs.index('Down')]}
    except Exception:
        return None


def books(tok):
    b = get('https://clob.polymarket.com/books', js=[{'token_id': t} for t in tok.values()])
    if not b:
        return None
    out = {}
    for s, t in tok.items():
        bk = next((x for x in b if x.get('asset_id') == t), None)
        if bk is None:
            return None
        out[s] = sorted((float(a['price']), float(a['size'])) for a in bk.get('asks', []))
    return out


def main():
    if os.environ.get('PAPER_SAFE') != '1':
        sys.exit('PAPER_SAFE=1 required')
    os.makedirs(OUT, exist_ok=True)
    lk = open((DATA_DIR + '/locks/average_price_futures.lock'), 'w')
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        sys.exit('another average_price_futures runs')
    openp = {}
    if os.path.exists(LED):
        for l in open(LED):
            try:
                r = json.loads(l)
            except Exception:
                continue
            if r.get('ev') == 'FILL':
                openp[r['key']] = r
            elif r.get('ev') == 'SETTLE':
                openp.pop(r['key'], None)
    threading.Thread(target=ws_thread, daemon=True).start()
    threading.Thread(target=fut_thread, daemon=True).start()
    now = int(time.time()); ok = backfill(now - 1200, now)
    wr({'ev': 'START', 'pid': os.getpid(), 'backfill_ok': ok, 'open': len(openp),
        'sha256': __import__('hashlib').sha256(open(os.path.abspath(__file__), 'rb').read()).hexdigest()})
    cur = None; truth = {}; toff = 0; follow = []; last_sec = 0; last_fill_check = 0
    while True:
        now = time.time(); sec = int(now)
        if sec == last_sec:
            time.sleep(0.05); continue
        last_sec = sec
        T = sec // 300 * 300
        if cur is None or cur['T'] != T:
            cur = {'T': T, 'tok': None, 'done': set(), 'sample': 0}
        if cur['tok'] is None and sec >= T + 1 and (sec - T) % 3 == 1:
            cur['tok'] = tokens(T)
            if cur['tok'] is not None or sec - T < 3:
                wr({'ev': 'CANDLE', 'T': T, 'tokens_ok': cur['tok'] is not None, 'ws_drops': WS['drops']})
        # websocket health: refill history after a gap (> 3 s without a message)
        if now - WS['last_msg'] > 3 and sec - last_fill_check > 10:
            last_fill_check = sec; backfill(sec - 120, sec)
        with LOCK:
            for s in [s for s in LAST if s < sec - 1500]:
                del LAST[s]
            for s in [s for s in FLAST if s < sec - 300]:
                del FLAST[s]
        rel = sec - T
        if cur['tok'] and 20 <= rel <= 295 and len(cur['done']) < len(ARMS) and now - WS['last_msg'] <= 3 and now - FWS['last_msg'] <= 3:
            mo = model(T, now)
            bk = books(cur['tok']) if mo else None
            if mo and bk:
                pu, A0, x, s1 = mo; tb = time.time()
                if rel - cur['sample'] >= 30:
                    cur['sample'] = rel
                    wr({'ev': 'SAMPLE', 'T': T, 'rel': rel, 'p_up': round(pu, 4), 'ask_up': bk['Up'][0][0] if bk['Up'] else None,
                        'ask_down': bk['Down'][0][0] if bk['Down'] else None, 'btc': x, 'A0': round(A0, 2), 's1': round(s1, 4),
                        'book_ms': round((tb - now) * 1000)})
                for arm, a, z, mg in ARMS:
                    if arm in cur['done'] or not (a <= rel <= z):
                        continue
                    for side, ps in (('Up', pu), ('Down', 1 - pu)):
                        asks = bk[side]
                        if not asks or ps - asks[0][0] - fee(asks[0][0]) <= mg:
                            continue
                        usd = sh = 0.0
                        for p, size in asks:
                            if p > 0.99 or ps - p - fee(p) <= mg:
                                break
                            take = min(size, (STAKE - usd) / p); sh += take; usd += take * p
                            if usd >= STAKE - 1e-9:
                                break
                        if sh <= 0:
                            continue
                        vw = usd / sh; key = '%s|%d' % (arm, T)
                        row = {'ev': 'FILL', 'key': key, 'arm': arm, 'T': T, 'rel': rel, 'side': side, 'p_model': round(ps, 4),
                               'best_ask': asks[0][0], 'vwap': round(vw, 4), 'shares': round(sh, 6), 'usd': round(usd, 6),
                               'fee': round(fee(vw) * sh, 6), 'partial': usd < STAKE - 1e-6, 'btc': x, 'A0': round(A0, 2),
                               's1': round(s1, 4), 'book_ms': round((tb - now) * 1000),
                               'btc_age_ms': round(now * 1000 - WS['last_trade_ms']), 'fut_age_ms': round((now - FWS['last_msg']) * 1000)}
                        wr(row); openp[key] = row; cur['done'].add(arm)
                        for dt in (2, 5, 10):
                            follow.append((sec + dt, key, side, cur['tok'][side], dt))
                        break
        for item in [f for f in follow if f[0] <= sec]:
            follow.remove(item)
            b = get('https://clob.polymarket.com/book', {'token_id': item[3]})
            ask = min((float(a['price']) for a in b.get('asks', [])), default=None) if b else None
            wr({'ev': 'FOLLOW', 'key': item[1], 'side': item[2], 'after_s': item[4], 'best_ask': ask})
        if sec % 5 == 0 and os.path.exists(TRUTH):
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
                won = int(w == o['side'])
                wr({'ev': 'SETTLE', 'key': key, 'arm': o['arm'], 'T': o['T'], 'side': o['side'], 'winner': w, 'won': won,
                    'vwap': o['vwap'], 'pnl': round(o['shares'] * won - o['usd'] - o['fee'], 6)})
                del openp[key]
        try:
            with open(HB + '.tmp', 'w') as f:
                f.write(str(sec))
            os.replace(HB + '.tmp', HB)
        except OSError:                      # another program has the file open (Windows)
            pass


if __name__ == '__main__':
    main()

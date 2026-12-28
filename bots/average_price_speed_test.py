#!/usr/bin/env python3
"""average_price_speed_test.py - PAPER only (no keys, no orders).
The average_price_futures 1.0.0 rule (same model, arms m05 / m10 / m05last, 10 USD, fee: fees.py) in ONE event-driven
process: Binance spot aggTrade + futures bookTicker websockets and the Polymarket market websocket (LOCAL book), model
re-evaluated every 10 ms instead of once per second + POST /books. On a decision at t0 the local book is walked again at
t0 + D for D in DELAYS and at t0 + DEST (half the measured CLOB round trip + the median Polymarket feed lag); each D is a
separate paper fill held to the official result. Measures what a direct order from this machine would get.
Usage: PAPER_SAFE=1 python3 average_price_speed_test.py"""
import os, sys, json, time, math, threading, collections, statistics
import fees
from paths import DATA_DIR
import oslock as fcntl
import requests, websocket
VERSION = 'average_price_speed_test 1.0.1'
OUT = (DATA_DIR + '/average_price_speed_test')
LED = OUT + '/ledger.jsonl'
HB = (DATA_DIR + '/.average_price_speed_test_heartbeat')
TRUTH = (DATA_DIR + '/gamma_results.jsonl')
ARMS = (('m05', 20, 295, 0.05), ('m10', 20, 295, 0.10), ('m05last', 240, 295, 0.05))
DELAYS = (0.0, 0.15, 0.25, 0.35, 0.5, 0.75, 1.0)
STAKE, FEE = 10.0, fees.rate('btc', '5m')
PM_WS = 'wss://ws-subscriptions-clob.polymarket.com/ws/market'
S = requests.Session(); S.headers.update({'User-Agent': 'pm-paper-bots/1.0'})
R = requests.Session(); R.headers.update({'User-Agent': 'pm-paper-bots/1.0'})      # keep-alive session for the RTT probe
LOCK = threading.Lock()
WLOCK = threading.Lock()
LAST = {}                      # second -> last Binance spot trade price in that second
WS = {'last_msg': 0.0, 'last_trade_ms': 0, 'drops': 0}
FLAST = {}                     # second -> last futures bookTicker mid in that second
FWS = {'last_msg': 0.0, 'mid': None, 'drops': 0, 'lag': collections.deque(maxlen=3000), 'n': 0}
RTT = collections.deque(maxlen=60)
BOOKS = {}                     # T -> Book
fee = lambda p: FEE * p * (1 - p)
Phi = lambda z: 0.5 * (1 + math.erf(z / math.sqrt(2)))


def wr(row):
    row.setdefault('t', round(time.time(), 3)); row['version'] = VERSION
    with WLOCK, open(LED, 'a') as f:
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


def med(xs, q=0.5):
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(q * len(xs)))], 1) if xs else None


# ---------------------------------------------------------------- Binance (as average_price_futures, plus the futures event lag)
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
        now = time.time()
        try:
            d = json.loads(m); d = d.get('data', d); mid = (float(d['b']) + float(d['a'])) / 2
        except Exception:
            return
        with LOCK:
            FLAST[int(now)] = mid
        FWS['last_msg'] = now; FWS['mid'] = mid; FWS['n'] += 1
        if d.get('E'):
            FWS['lag'].append(now * 1000 - int(d['E']))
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
    with LOCK:
        out = []; last = None
        for s in range(a - 30, z):
            if s in LAST:
                last = LAST[s]
            if s >= a:
                out.append(last)
    return None if any(x is None for x in out) else out


def prep(T, t):
    """the per-second part of average_price_futures's model(T, now) (t = int(now)); the tick part is in p_up()"""
    ref = series(T - 60, T); hist = series(t - 900, t)
    if ref is None or hist is None:
        return None
    A0 = sum(ref) / 60
    fs = fseries(t - 60, t)
    pairs = [(f_, s_) for f_, s_ in zip(fs, hist[-60:]) if f_ is not None]
    if len(pairs) < 30:
        return None
    basis = sum(f_ - s_ for f_, s_ in pairs) / len(pairs)
    d = [b - a for a, b in zip(hist, hist[1:])]
    mu = sum(d) / len(d); s1 = math.sqrt(sum((v - mu) ** 2 for v in d) / len(d))
    if s1 <= 0:
        return None
    c = {'T': T, 't': t, 'A0': A0, 'basis': basis, 's1': s1}
    if t > T + 240:
        part = series(T + 240, t - 1)
        if part is None:
            return None
        c['psum'] = sum(part); c['n'] = T + 300 - t
    return c


def p_up(c, mid):
    T, t, s1 = c['T'], c['t'], c['s1']
    x = mid - c['basis']
    if t <= T + 240:
        m = T + 240 - t; mean, var = x, s1 * s1 * (m + 61 * 121 / 360)
    else:
        n = c['n']; mean, var = (c['psum'] + x + n * x) / 60, s1 * s1 * n * (n + 1) * (2 * n + 1) / 6 / 3600
    return (Phi((mean - c['A0']) / math.sqrt(var)) if var > 0 else float(mean >= c['A0'])), x


# ---------------------------------------------------------------- Polymarket local book (one websocket per candle)
class Book:
    def __init__(self, T, tok):
        self.T = T; self.tok = tok; self.inv = {v: k for k, v in tok.items()}
        self.asks = {'Up': None, 'Down': None}; self.lag = collections.deque(maxlen=3000)
        self.last_recv = 0.0; self.connected = False; self.stop = False; self.ws = None; self.n = 0; self.drops = 0

    def start(self):
        threading.Thread(target=self.run, daemon=True).start()

    def ready(self):
        return self.connected and self.asks['Up'] is not None and self.asks['Down'] is not None

    def ladder(self, side):
        with LOCK:
            a = self.asks[side]
            return sorted((p, s) for p, s in a.items() if s > 0) if a else []

    def stamp(self, now, ts):
        self.last_recv = now; self.n += 1
        try:
            self.lag.append(now * 1000 - int(ts))
        except Exception:
            pass

    def run(self):
        def on_open(ws):
            ws.send(json.dumps({'assets_ids': list(self.tok.values()), 'type': 'market'}))
            self.connected = True

        def on_down(ws, *a):
            if self.connected and not self.stop:
                self.drops += 1
            self.connected = False
            with LOCK:
                self.asks = {'Up': None, 'Down': None}

        def on_message(ws, msg):
            now = time.time()
            try:
                m = json.loads(msg)
            except Exception:
                return
            for it in (m if isinstance(m, list) else [m]):
                if not isinstance(it, dict):
                    continue
                et = it.get('event_type')
                if et == 'book':
                    side = self.inv.get(it.get('asset_id'))
                    if side is None:
                        continue
                    a = {float(x['price']): float(x['size']) for x in (it.get('asks') or it.get('sells') or [])}
                    with LOCK:
                        self.asks[side] = a
                    self.stamp(now, it.get('timestamp'))
                elif et == 'price_change':
                    chs = it.get('price_changes')
                    if chs is None:
                        chs = [dict(x, asset_id=it.get('asset_id')) for x in (it.get('changes') or [])]
                    for x in chs:
                        side = self.inv.get(x.get('asset_id'))
                        if side is None or (x.get('side') or '').upper() != 'SELL':
                            continue
                        try:
                            p = float(x['price']); s = float(x['size'])
                        except Exception:
                            continue
                        with LOCK:
                            a = self.asks[side]
                            if a is None:
                                continue
                            if s > 0:
                                a[p] = s
                            else:
                                a.pop(p, None)
                        self.stamp(now, x.get('timestamp') or it.get('timestamp'))

        while not self.stop:
            try:
                self.ws = websocket.WebSocketApp(PM_WS, on_open=on_open, on_message=on_message, on_close=on_down, on_error=on_down)
                self.ws.run_forever(ping_interval=10, ping_timeout=8)
            except Exception:
                pass
            on_down(None)
            if not self.stop:
                time.sleep(1)

    def close(self):
        self.stop = True
        try:
            self.ws.close()
        except Exception:
            pass


def tokens(T):
    d = get('https://gamma-api.polymarket.com/events', {'slug': 'btc-updown-5m-%d' % T})
    try:
        m = d[0]['markets'][0]
        outs = json.loads(m['outcomes']); toks = json.loads(m['clobTokenIds'])
        return {'Up': toks[outs.index('Up')], 'Down': toks[outs.index('Down')]}
    except Exception:
        return None


def market_thread():
    tried = {}
    while True:
        now = time.time(); T = int(now) // 300 * 300
        for TT in (T, T + 300):
            if TT in BOOKS or (TT > T and now < T + 240) or now - tried.get(TT, 0) < 2:
                continue
            tried[TT] = now
            tok = tokens(TT)
            if tok:
                b = Book(TT, tok); b.start(); BOOKS[TT] = b
                wr({'ev': 'CANDLE', 'T': TT, 'lead_s': round(TT - now, 1)})
        for TT in [k for k in BOOKS if k + 300 + 5 < now]:
            BOOKS.pop(TT).close()
        for TT in [k for k in tried if k < T - 600]:
            tried.pop(TT)
        time.sleep(0.5)


def rtt_thread():
    while True:
        try:
            t0 = time.time(); r = R.get('https://clob.polymarket.com/ok', timeout=3)
            if r.status_code == 200:
                RTT.append((time.time() - t0) * 1000)
        except Exception:
            pass
        time.sleep(10)


def check_thread():
    """every 60 s: REST POST /books vs the local best ask (validity of the local book)"""
    while True:
        time.sleep(60)
        T = int(time.time()) // 300 * 300; b = BOOKS.get(T)
        if b is None or not b.ready():
            continue
        # the REST snapshot is taken somewhere inside [t0, t1] and the local book shows it ~pm_lag later, so the local
        # best ask is sampled every 10 ms from t0 until t1 + 0.4 s; agree = the REST best ask appears in those samples
        seen = {'Up': set(), 'Down': set()}; stop = threading.Event()

        def sampler():
            while not stop.is_set():
                for s in seen:
                    la = b.ladder(s); seen[s].add(la[0][0] if la else None)
                time.sleep(0.01)
        th = threading.Thread(target=sampler, daemon=True); th.start()
        t0 = time.time()
        try:
            rb = requests.post('https://clob.polymarket.com/books', json=[{'token_id': t} for t in b.tok.values()], timeout=3).json()
        except Exception:
            rb = None
        t1 = time.time(); la_t1 = {s: b.ladder(s) for s in seen}
        time.sleep(0.4); stop.set(); th.join()
        if not isinstance(rb, list):
            continue
        for x in rb:
            side = b.inv.get(x.get('asset_id'))
            if side is None:
                continue
            ra = sorted((float(a['price']), float(a['size'])) for a in x.get('asks', []))
            la = la_t1[side]; rp = ra[0][0] if ra else None
            wr({'ev': 'CHECK', 'T': T, 'side': side, 'rest_ask': ra[0] if ra else None, 'local_ask_t1': la[0] if la else None,
                'rest_top3': ra[:3], 'local_top3_t1': la[:3], 'rest_ms': round((t1 - t0) * 1000),
                'local_seen': sorted(seen[side], key=lambda v: -1 if v is None else v)[:12], 'agree': rp in seen[side]})


def walk(asks, ps, mg):
    usd = sh = 0.0
    for p, size in asks:
        if p > 0.99 or ps - p - fee(p) <= mg:
            break
        take = min(size, (STAKE - usd) / p); sh += take; usd += take * p
        if usd >= STAKE - 1e-9:
            break
    return sh, usd


def main():
    if os.environ.get('PAPER_SAFE') != '1':
        sys.exit('PAPER_SAFE=1 required')
    os.makedirs(OUT, exist_ok=True); os.makedirs((DATA_DIR + '/locks'), exist_ok=True)
    lk = open((DATA_DIR + '/locks/average_price_speed_test.lock'), 'w')
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        sys.exit('another average_price_speed_test runs')
    openp, done = {}, set()
    if os.path.exists(LED):
        for l in open(LED):
            try:
                r = json.loads(l)
            except Exception:
                continue
            if r.get('ev') == 'DEC':
                done.add((r['arm'], r['T']))
            elif r.get('ev') == 'FILL' and r.get('filled'):
                openp[r['key']] = r
            elif r.get('ev') == 'SETTLE':
                openp.pop(r['key'], None)
    for f in (ws_thread, fut_thread, market_thread, rtt_thread, check_thread):
        threading.Thread(target=f, daemon=True).start()
    now = int(time.time()); ok = backfill(now - 1200, now)
    wr({'ev': 'START', 'pid': os.getpid(), 'backfill_ok': ok, 'open': len(openp),
        'sha256': __import__('hashlib').sha256(open(os.path.abspath(__file__), 'rb').read()).hexdigest()})
    c = None; pend = []; truth = {}; toff = 0; last_sec = 0; last_fill_check = 0; last_stat = time.time(); loops = 0
    while True:
        time.sleep(0.01)
        now = time.time(); sec = int(now); T = sec // 300 * 300; rel = sec - T; loops += 1
        # ---- delayed fills (local book at t0 + D)
        for item in [p for p in pend if p[0] <= now]:
            pend.remove(item)
            due, dec, lab = item
            b = BOOKS.get(dec['T'])
            asks = b.ladder(dec['side']) if b is not None and b.ready() else None
            row = {'ev': 'FILL', 'key': '%s|%d|%s' % (dec['arm'], dec['T'], lab), 'arm': dec['arm'], 'T': dec['T'], 'D': lab,
                   'side': dec['side'], 'p_model': dec['p_model'], 'delay_ms': round((now - dec['t0']) * 1000, 1),
                   'best_ask': asks[0][0] if asks else None, 'book_ok': asks is not None}
            sh, usd = walk(asks, dec['p_model'], dec['mg']) if asks else (0.0, 0.0)
            if sh > 0:
                vw = usd / sh
                row.update(filled=True, vwap=round(vw, 4), shares=round(sh, 6), usd=round(usd, 6), fee=round(fee(vw) * sh, 6),
                           partial=usd < STAKE - 1e-6)
                openp[row['key']] = row
            else:
                row['filled'] = False
            wr(row)
        # ---- second boundary: housekeeping and the per-second model part
        if sec != last_sec:
            last_sec = sec
            if now - WS['last_msg'] > 3 and sec - last_fill_check > 10:
                last_fill_check = sec; backfill(sec - 120, sec)
            with LOCK:
                for s in [s for s in LAST if s < sec - 1500]:
                    del LAST[s]
                for s in [s for s in FLAST if s < sec - 300]:
                    del FLAST[s]
            c = prep(T, sec) if 20 <= rel <= 295 else None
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
                    wr({'ev': 'SETTLE', 'key': key, 'arm': o['arm'], 'T': o['T'], 'D': o['D'], 'side': o['side'], 'winner': w,
                        'won': won, 'vwap': o['vwap'], 'shares': o['shares'], 'pnl': round(o['shares'] * won - o['usd'] - o['fee'], 6)})
                    del openp[key]
            if now - last_stat >= 60:
                b = BOOKS.get(T)
                wr({'ev': 'STAT', 'loops_per_s': round(loops / (now - last_stat), 1), 'fut_lag_med': med(FWS['lag']),
                    'fut_lag_p90': med(FWS['lag'], 0.9), 'fut_msgs': FWS['n'], 'pm_lag_med': med(b.lag) if b else None,
                    'pm_lag_p90': med(b.lag, 0.9) if b else None, 'pm_msgs': b.n if b else None, 'pm_ready': bool(b and b.ready()),
                    'pm_drops': b.drops if b else None, 'rtt_med': med(RTT), 'rtt_p90': med(RTT, 0.9),
                    'spot_drops': WS['drops'], 'fut_drops': FWS['drops'], 'open': len(openp), 'pend': len(pend)})
                last_stat = now; loops = 0
            try:
                with open(HB + '.tmp', 'w') as f:
                    f.write(str(sec))
                os.replace(HB + '.tmp', HB)
            except OSError:                      # another program has the file open (Windows)
                pass
        # ---- decision (every 10 ms)
        if c is None or c['t'] != sec or c['T'] != T or FWS['mid'] is None:
            continue
        if now - WS['last_msg'] > 3 or now - FWS['last_msg'] > 3:
            continue
        b = BOOKS.get(T)
        if b is None or not b.ready():
            continue
        live = [(arm, mg) for arm, a, z, mg in ARMS if (arm, T) not in done and a <= rel <= z]
        if not live:
            continue
        pu, x = p_up(c, FWS['mid'])
        lad = {s: b.ladder(s) for s in ('Up', 'Down')}
        for arm, mg in live:
            for side, ps in (('Up', pu), ('Down', 1 - pu)):
                asks = lad[side]
                if not asks or asks[0][0] > 0.99 or ps - asks[0][0] - fee(asks[0][0]) <= mg:
                    continue
                done.add((arm, T))
                pm_lag = med(b.lag) or 150.0; rtt = med(RTT) or 150.0
                dest = round((rtt / 2 + pm_lag) / 1000, 3)
                dec = {'ev': 'DEC', 'arm': arm, 'T': T, 'rel': round(now - T, 3), 'side': side, 'p_model': round(ps, 4),
                       'mg': mg, 'best_ask': asks[0][0], 'ask_size': asks[0][1], 'btc': round(x, 2), 'A0': round(c['A0'], 2),
                       's1': round(c['s1'], 4), 'fut_age_ms': round((now - FWS['last_msg']) * 1000, 1),
                       'fut_lag_ms': round(FWS['lag'][-1], 1) if FWS['lag'] else None,
                       'pm_age_ms': round((now - b.last_recv) * 1000, 1), 'pm_lag_med': pm_lag, 'rtt_med': rtt, 'dest_s': dest,
                       't0': round(now, 4)}
                wr(dict(dec))
                dec['t0'] = now
                for D in DELAYS:
                    pend.append((now + D, dec, 'D%03d' % round(D * 100)))
                pend.append((now + dest, dec, 'DEST'))
                break


if __name__ == '__main__':
    main()

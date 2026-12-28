#!/usr/bin/env python3
"""near_certain_late_buy.py - PAPER only (no keys, no orders). Near-certainty buyer, 4 coins, 5m and 15m.
NOT WORKING NOW: Polymarket retired the public price stream this bot reads. The new stream needs API credentials, and
this repository uses none. The file is kept for reading only.

Markets: btc, eth, sol, xrp up/down, 5m and 15m. Settlement (gamma resolutionSource):
Chainlink <coin>-usd-twap-60s stream. Price to beat (PTB) = value of that stream at the last observation <= market
start; settlement = its value at the last observation <= market end E.
Sources (public, no credentials): Polymarket RTDS websocket topics crypto_prices_twap_sixty (the official average)
and crypto_prices_chainlink (Chainlink spot, ~1 update/s); Binance 1 s klines for the volatility (average_price_spot).

Each second t in the decision window (5m: E-30 .. E-1, 15m: E-90 .. E-1; maker: E-60 .. E-1):
  est = mean over the settlement window of Chainlink spot, seconds already seen = forward-filled values,
        seconds not yet seen = latest Chainlink spot x;
  sd  = sigma1 * sqrt(sum_ij min(d_i, d_j)) over the unseen seconds (d = seconds after the latest observation),
        sigma1 = 1.3 x sd of Binance 1 s close changes over the last 900 s (average_price_spot calibration), in Chainlink units;
  z   = (est - PTB) / sd.  Favourite = Up if z > 0 else Down.
TAKER arm (one per market): |z| >= 3, Up ask + Down ask >= 1.00 (else stale, skip this second), favourite best ask
  <= 0.99 -> paper buy 10 USD walking the asks up to 0.99 (fee from fees.py); depth at <= 0.99 and VWAP for
  10 / 50 / 200 USD recorded.
MAKER arm (one per market): first second in E-60 .. E-1 with |z| >= 3, book not stale and favourite best ask > 0.99
  -> paper bid 0.99 for 10 USD (queue ahead recorded). Filled iff a trade of that token prints at <= 0.99 after the
  placement second and <= E (data-api trades, read from E+20 min; it lags minutes); strict fill also recorded. Fee 0.
Held to the official result (data/gamma_results.jsonl 5m, data/gamma_results_mtf.jsonl tf 15m).
Usage: PAPER_SAFE=1 python3 near_certain_late_buy.py      (self-test: NEAR_CERTAIN_OUT=<dir> NEAR_CERTAIN_RUN_S=<seconds>)"""
import os, sys, json, time, math, threading, collections, hashlib
import fees
from paths import DATA_DIR
import oslock as fcntl
import dapi_v2
import requests, websocket

VERSION = 'near_certain_late_buy 1.2.1'
OUT = os.environ.get('NEAR_CERTAIN_OUT', (DATA_DIR + '/near_certain_late_buy'))
RUN_S = int(os.environ.get('NEAR_CERTAIN_RUN_S', '0'))          # self-test: stop after this many seconds (0 = forever)
LED = OUT + '/ledger.jsonl'
HB = DATA_DIR + '/.near_certain_late_buy_heartbeat' if not RUN_S else OUT + '/.heartbeat'
LOCKF = (DATA_DIR + '/locks/near_certain_late_buy.lock') if not RUN_S else OUT + '/.lock'
TRUTH5, TRUTH15 = (DATA_DIR + '/gamma_results.jsonl'), (DATA_DIR + '/gamma_results_mtf.jsonl')
COINS = ('btc', 'eth', 'sol', 'xrp')
FRAMES = {'5m': (300, 30), '15m': (900, 90)}           # frame -> (length s, taker window s)
MAKER_W = 60
ZMIN, PMAX, STAKE, SIGK = 3.0, 0.99, 10.0, 1.3
# taker arms: (arm, key prefix, |z| threshold). 'taker' = the main rule; the two shadow arms are report-only
# (added after the self-test showed the favourite's asks <= 0.99 are usually gone before |z| reaches 3).
TAKERS = (('taker', 'T', 3.0), ('taker_z25', 'T25', 2.5), ('taker_z20', 'T20', 2.0))
ZLOG = 1.5
DEPTHS = (10.0, 50.0, 200.0)
WOFF = -2          # settlement window = Chainlink seconds [E-62, E-2)
S = requests.Session(); S.headers.update({'User-Agent': 'pm-paper-bots/1.0'})
LOCK = threading.Lock()
CL = {c: {} for c in COINS}          # Chainlink spot: second -> value
TW = {c: {} for c in COINS}          # official 60 s average: second -> value
BN = {c: {} for c in COINS}          # Binance 1 s close: second -> value
RT = {'last_cl': 0.0, 'last_tw': 0.0, 'drops': 0}
MC = {}                              # maker key -> MAKER_CHECK row
fee = lambda p, rate: rate * p * (1 - p)


def wr(row):
    row.setdefault('t', round(time.time(), 3)); row['version'] = VERSION
    with LOCK:
        with open(LED, 'a') as f:
            f.write(json.dumps(row, separators=(',', ':')) + '\n')


def get(url, params=None, js=None, timeout=5):
    for _ in range(2):
        try:
            r = S.post(url, json=js, timeout=3) if js is not None else S.get(url, params=params, timeout=timeout)
            if r.status_code == 200:
                return r.json()
        except Exception:
            pass
    return None


def rtds_thread():
    def on_open(ws):
        for tp in ('crypto_prices_chainlink', 'crypto_prices_twap_sixty'):
            ws.send(json.dumps({'action': 'subscribe', 'subscriptions': [{'topic': tp, 'type': '*', 'filters': ''}]}))

        def png():
            while True:
                time.sleep(5)
                try:
                    ws.send('PING')
                except Exception:
                    return
        threading.Thread(target=png, daemon=True).start()

    def on_msg(ws, m):
        try:
            d = json.loads(m); p = d['payload']; c = p['symbol'].split('/')[0].lower()
            if c not in CL:
                return
            sec = int(p['timestamp']) // 1000; v = float(p['value'])
        except Exception:
            return
        if not v > 0:
            return
        now = time.time()
        with LOCK:
            if d.get('topic') == 'crypto_prices_chainlink':
                CL[c][sec] = v; RT['last_cl'] = now
            elif d.get('topic') == 'crypto_prices_twap_sixty':
                TW[c][sec] = v; RT['last_tw'] = now
    while True:
        alive = [True]
        try:
            app = websocket.WebSocketApp('wss://ws-live-data.polymarket.com', on_open=on_open, on_message=on_msg)
            RT['last_cl'] = RT['last_tw'] = time.time()

            def killer(w, alive=alive):
                while alive[0]:
                    time.sleep(1)
                    if time.time() - min(RT['last_cl'], RT['last_tw']) > 6:
                        try:
                            w.close()
                        except Exception:
                            pass
                        return
            threading.Thread(target=killer, args=(app,), daemon=True).start()
            app.run_forever(ping_interval=25)
        except Exception:
            pass
        alive[0] = False; RT['drops'] += 1
        time.sleep(1)


def bn_fill(c, a, z):
    for h in ('https://data-api.binance.vision', 'https://api.binance.com'):
        ok = True
        for s in range(a, z, 1000):
            d = get(h + '/api/v3/klines', {'symbol': c.upper() + 'USDT', 'interval': '1s', 'startTime': s * 1000, 'limit': 1000})
            if d is None:
                ok = False; break
            with LOCK:
                for k in d:
                    sec = int(k[0]) // 1000
                    if a <= sec < z:
                        BN[c][sec] = float(k[4])
        if ok:
            return True
    return False


def bn_thread():
    """Binance 1 s closes for the volatility, refreshed every 20 s by REST (no websocket needed)."""
    while True:
        now = int(time.time())
        for c in COINS:
            have = [s for s in BN[c] if s >= now - 960]
            a = max(have) - 5 if len(have) > 800 else now - 960
            bn_fill(c, a, now)
            with LOCK:
                for s in [s for s in BN[c] if s < now - 1000]:
                    del BN[c][s]
                for dct in (CL[c], TW[c]):
                    for s in [s for s in dct if s < now - 1900]:
                        del dct[s]
        time.sleep(20)


def sigma1(c, now):
    with LOCK:
        xs = [BN[c][s] for s in range(now - 900, now) if s in BN[c]]
        cl = CL[c].get(max(CL[c])) if CL[c] else None
    if len(xs) < 600 or cl is None:
        return None
    d = [b - a for a, b in zip(xs, xs[1:])]
    mu = sum(d) / len(d); sd = math.sqrt(sum((v - mu) ** 2 for v in d) / len(d))
    return SIGK * sd * cl / xs[-1]           # Binance (USDT) units -> Chainlink (USD) units


def estimate(c, E, s1):
    """(est, sd, t_cl, x, n_unseen) of the official average at E from Chainlink spot seen so far."""
    with LOCK:
        h = CL[c]
        if not h:
            return None
        t_cl = max(h); x = h[t_cl]
        win = range(E - 60 + WOFF, E + WOFF)
        last = None
        for s in range(win[0] - 15, win[0]):
            if s in h:
                last = h[s]
        seen = []; unseen = []
        for s in win:
            if s <= t_cl:
                if s in h:
                    last = h[s]
                if last is None:
                    return None
                seen.append(last)
            else:
                unseen.append(s - t_cl)
    n = len(unseen)
    est = (sum(seen) + n * x) / 60
    v = sum(min(a, b) for a in unseen for b in unseen)
    sd = s1 * math.sqrt(v) / 60 if v > 0 else 0.0
    return est, sd, t_cl, x, n


def official_at(c, B):
    """value of the official average at the last observation <= B (and that second), None if not seen."""
    with LOCK:
        h = TW[c]
        ks = [s for s in h if B - 10 <= s <= B]
        if not ks or not any(s > B for s in h):
            return None
        k = max(ks)
        return h[k], k


def market(c, f, S0):
    d = get('https://gamma-api.polymarket.com/events', {'slug': '%s-updown-%s-%d' % (c, f, S0)})
    try:
        m = d[0]['markets'][0]
        outs = json.loads(m['outcomes']); toks = json.loads(m['clobTokenIds'])
        return {'Up': toks[outs.index('Up')], 'Down': toks[outs.index('Down')], 'cid': m['conditionId']}
    except Exception:
        return None


def books(tokens):
    b = get('https://clob.polymarket.com/books', js=[{'token_id': t} for t in tokens])
    if not b:
        return None
    out = {}
    for bk in b:
        out[bk.get('asset_id')] = (sorted((float(a['price']), float(a['size'])) for a in bk.get('asks', [])),
                                   sorted(((float(a['price']), float(a['size'])) for a in bk.get('bids', [])), reverse=True))
    return out


def walk(asks, usd_target, rate):
    usd = sh = fe = 0.0
    for p, size in asks:
        if p > PMAX + 1e-9:
            break
        take = min(size, (usd_target - usd) / p)
        sh += take; usd += take * p; fe += fee(p, rate) * take
        if usd >= usd_target - 1e-9:
            break
    return usd, sh, fe


def maker_check(key, row, pending):
    """read the market's prints (data-api, newest first, lags minutes); fill if a print of the token at <= 0.99 after
    the placement second and <= E. If the prints do not reach E yet, retry every 10 min until E+30 min (then a thin market is taken as complete)."""

    d = dapi_v2.market_trades(lambda u, p: get(u, p, timeout=10), row['cid'], False, stop_before=row['placed_sec'], max_rows=10000)
    tr = d or []
    tok = row['token']; t0 = row['placed_sec']; E = row['E']
    tmax = max((int(x.get('timestamp', 0)) for x in tr), default=0)
    failed = not tr and not isinstance(d, list)
    if (failed and time.time() < E + 3600) or (not failed and tmax < E and time.time() < E + 1800):
        pending.append((int(time.time()) + 600, key)); return      # lag: retry; after E+30 min a thin market is complete
    if failed:
        r = {'ev': 'MAKER_CHECK', 'key': key, 'ok': False}
        wr(r); MC[key] = r; return
    after = [x for x in tr if x.get('asset') == tok and t0 < int(x.get('timestamp', 0)) <= E]
    at99 = sum(float(x['size']) for x in after if abs(float(x['price']) - PMAX) < 1e-9)
    below = [x for x in after if float(x['price']) < PMAX - 1e-9]
    loose = any(float(x['price']) <= PMAX + 1e-9 for x in after)
    strict = bool(below) or at99 > row['queue_ahead'] + row['shares']
    comp = sum(1 for x in tr if x.get('asset') != tok and t0 < int(x.get('timestamp', 0)) <= E and float(x['price']) <= 1 - PMAX + 1e-9)
    r = {'ev': 'MAKER_CHECK', 'key': key, 'ok': True, 'n_trades': len(tr), 'tmax_rel_E': tmax - E, 'prints_after': len(after),
         'size_at99': round(at99, 4), 'n_below99': len(below), 'fill': loose, 'fill_strict': strict, 'complement_prints_le01': comp}
    wr(r); MC[key] = r


def main():
    if os.environ.get('PAPER_SAFE') != '1':
        sys.exit('PAPER_SAFE=1 required')
    sys.exit('near_certain_late_buy cannot run: its public price stream was retired (see the note at the top of the file)')
    os.makedirs(OUT, exist_ok=True)
    lk = open(LOCKF, 'w')
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        sys.exit('another near_certain_late_buy runs')
    openp = {}; done = set(); mk_open = {}
    if os.path.exists(LED):
        for l in open(LED):
            try:
                r = json.loads(l)
            except Exception:
                continue
            if r.get('ev') in ('TAKER', 'MAKER_PLACE'):
                openp[r['key']] = r; done.add(r['key'])
            elif r.get('ev') == 'SETTLE':
                openp.pop(r['key'], None)
            elif r.get('ev') == 'MAKER_CHECK':
                MC[r['key']] = r
    threading.Thread(target=rtds_thread, daemon=True).start()
    threading.Thread(target=bn_thread, daemon=True).start()
    t_start = time.time()
    wr({'ev': 'START', 'pid': os.getpid(), 'open': len(openp), 'run_s': RUN_S,
        'sha256': hashlib.sha256(open(os.path.abspath(__file__), 'rb').read()).hexdigest()})
    mk = {}                     # (coin, frame, S0) -> market state
    truth = {}; toff = {TRUTH5: 0, TRUTH15: 0}; last_sec = 0; losses_day = collections.Counter()
    pending_checks = [(o['E'] + 1200, k) for k, o in openp.items() if o['arm'] == 'maker' and k not in MC]
    while True:
        now = time.time(); sec = int(now)
        if RUN_S and now - t_start > RUN_S:
            wr({'ev': 'STOP_SELFTEST'}); return
        if sec == last_sec:
            time.sleep(0.05); continue
        last_sec = sec
        # markets: register the current one per coin x frame, fetch tokens in a thread
        for f, (L, W) in FRAMES.items():
            S0 = sec // L * L
            for c in COINS:
                k = (c, f, S0)
                if k not in mk:
                    st = {'c': c, 'f': f, 'S0': S0, 'E': S0 + L, 'W': W, 'tok': None, 'ptb': None, 'n_stale': 0, 'n_noask': 0,
                          'tries': 0, 'z_hist': []}
                    mk[k] = st
                st = mk[k]
                if st['tok'] is None and st['tries'] < 20 and (sec - S0) % 5 == 2:
                    st['tries'] += 1
                    threading.Thread(target=lambda st=st: st.__setitem__('tok', market(st['c'], st['f'], st['S0'])), daemon=True).start()
                if st['ptb'] is None and sec - S0 >= 3:
                    o = official_at(c, S0)
                    if o:
                        st['ptb'], st['ptb_sec'] = o
        # finished markets: official average at E (stream check), then forget
        for k, st in list(mk.items()):
            if sec >= st['E'] + 5:
                o = official_at(st['c'], st['E'])
                if st.get('logged_any'):
                    wr({'ev': 'END', 'c': st['c'], 'f': st['f'], 'S0': st['S0'], 'E': st['E'], 'ptb': st['ptb'],
                        'tw_end': o[0] if o else None, 'stream_winner': (('Up' if o[0] >= st['ptb'] else 'Down') if o and st['ptb'] else None),
                        'n_stale': st['n_stale'], 'n_noask': st['n_noask'], 'z_path': st['z_hist']})
                del mk[k]
        # active decision windows
        act = [st for st in mk.values() if st['tok'] and st['E'] - max(st['W'], MAKER_W) <= sec < st['E']]
        healthy = now - RT['last_cl'] <= 3 and now - RT['last_tw'] <= 3
        if act and healthy:
            ztab = {}
            for st in act:
                if st['ptb'] is None:
                    if not st.get('noptb'):
                        st['noptb'] = 1; st['logged_any'] = 1
                        wr({'ev': 'NO_PTB', 'c': st['c'], 'f': st['f'], 'S0': st['S0']})
                    continue
                s1 = sigma1(st['c'], sec)
                e = estimate(st['c'], st['E'], s1) if s1 else None
                if not e or e[1] <= 0:
                    continue
                est, sd, t_cl, x, n = e
                ztab[id(st)] = ((est - st['ptb']) / sd, est, sd, t_cl, x, n, s1)
            toks = [t for st in act if id(st) in ztab for t in (st['tok']['Up'], st['tok']['Down'])]
            tb0 = time.time(); bk = books(toks) if toks else None; bms = round((time.time() - tb0) * 1000)
            for st in act:
                if id(st) not in ztab or not bk:
                    continue
                z, est, sd, t_cl, x, n, s1 = ztab[id(st)]
                rel = st['E'] - sec
                fav = 'Up' if z > 0 else 'Down'; az = abs(z)
                bu, bd = bk.get(st['tok']['Up']), bk.get(st['tok']['Down'])
                if bu is None or bd is None:
                    continue
                au = bu[0][0][0] if bu[0] else None; ad = bd[0][0][0] if bd[0] else None
                fa, fb = (bu if fav == 'Up' else bd)
                st['logged_any'] = 1
                if rel % 5 == 0 or az >= ZLOG:
                    st['z_hist'].append([rel, round(z, 3), est, round(sd, 8), au, ad])
                stale = au is not None and ad is not None and au + ad < 1.0 - 1e-9
                base = {'c': st['c'], 'f': st['f'], 'S0': st['S0'], 'E': st['E'], 'rel': rel, 'side': fav, 'z': round(z, 3),
                        'est': est, 'ptb': st['ptb'], 'sd': sd, 'x': x, 'cl_age': sec - t_cl, 'n_unseen': n, 's1': s1,
                        'ask_up': au, 'ask_down': ad, 'bid_fav': fb[0][0] if fb else None, 'book_ms': bms}
                if az < min(t[2] for t in TAKERS):
                    continue
                if stale:
                    st['n_stale'] += 1
                    continue
                fask = fa[0][0] if fa else None
                # taker arms
                for arm, pre, zt in TAKERS:
                    key = '%s|%s|%s|%d' % (pre, st['c'], st['f'], st['S0'])
                    if az < zt or key in done or rel > st['W']:
                        continue
                    if fask is not None and fask <= PMAX + 1e-9:
                        usd, sh, fe = walk(fa, STAKE, fees.rate(c, f))
                        dep = {}
                        for D in DEPTHS:
                            u, s_, f_ = walk(fa, D, fees.rate(c, f)); dep['usd_%d' % D] = round(u, 4); dep['vwap_%d' % D] = round(u / s_, 5) if s_ else None
                        dep['depth_usd_le99'] = round(sum(p * s for p, s in fa if p <= PMAX + 1e-9), 2)
                        row = dict(base, ev='TAKER', key=key, arm=arm, token=st['tok'][fav], best_ask=fask, usd=round(usd, 6),
                                   shares=round(sh, 6), fee=round(fe, 6), vwap=round(usd / sh, 5), partial=usd < STAKE - 1e-6, **dep)
                        wr(row); openp[key] = row; done.add(key)
                    elif arm == 'taker':
                        st['n_noask'] += 1
                if az < ZMIN:
                    continue
                # maker
                key = 'M|%s|%s|%d' % (st['c'], st['f'], st['S0'])
                if key not in done and rel <= MAKER_W and (fask is None or fask > PMAX + 1e-9):
                    q = sum(s for p, s in fb if abs(p - PMAX) < 1e-9)
                    sh = STAKE / PMAX
                    row = dict(base, ev='MAKER_PLACE', key=key, arm='maker', token=st['tok'][fav], cid=st['tok']['cid'], best_ask=fask,
                               placed_sec=sec, queue_ahead=round(q, 4), usd=STAKE, shares=round(sh, 6), fee=0.0)
                    wr(row); openp[key] = row; done.add(key); pending_checks.append((st['E'] + 1200, key))
        elif act and not healthy and sec % 10 == 0:
            wr({'ev': 'UNHEALTHY', 'cl_age': round(now - RT['last_cl'], 1), 'tw_age': round(now - RT['last_tw'], 1), 'drops': RT['drops']})
        for item in [p for p in pending_checks if p[0] <= sec]:
            pending_checks.remove(item)
            if item[1] in openp and item[1] not in MC:
                threading.Thread(target=maker_check, args=(item[1], dict(openp[item[1]]), pending_checks), daemon=True).start()
        # settlement
        if sec % 5 == 0:
            for path in (TRUTH5, TRUTH15):
                if not os.path.exists(path):
                    continue
                with open(path) as fh:
                    fh.seek(toff[path])
                    for line in fh:
                        if not line.endswith('\n'):
                            break
                        toff[path] += len(line)
                        try:
                            d = json.loads(line)
                        except Exception:
                            continue
                        tf = d.get('tf', '5m') if path == TRUTH15 else ('5m' if 'tf' not in d else None)
                        if tf in FRAMES and d.get('coin') in COINS and d.get('winner') in ('Up', 'Down'):
                            truth[(d['coin'], tf, int(d['ts']))] = d['winner']
            for key, o in list(openp.items()):
                w = truth.get((o['c'], o['f'], int(o['S0'])))
                if w is None:
                    continue
                won = int(w == o['side'])
                if o['arm'] == 'maker':
                    mc = MC.get(key)
                    if mc is None:
                        if sec < o['E'] + 7200:
                            continue
                        mc = {'ok': False}
                    filled = bool(mc.get('fill')) if mc.get('ok') else None
                    pnl = round((o['shares'] * won - o['usd']), 6) if filled else 0.0
                    wr({'ev': 'SETTLE', 'key': key, 'arm': 'maker', 'c': o['c'], 'f': o['f'], 'S0': o['S0'], 'side': o['side'],
                        'winner': w, 'won': won, 'filled': filled, 'filled_strict': mc.get('fill_strict'), 'pnl': pnl,
                        'pnl_if_strict': round((o['shares'] * won - o['usd']), 6) if mc.get('fill_strict') else 0.0})
                else:
                    pnl = round(o['shares'] * won - o['usd'] - o['fee'], 6)
                    wr({'ev': 'SETTLE', 'key': key, 'arm': o['arm'], 'c': o['c'], 'f': o['f'], 'S0': o['S0'], 'side': o['side'],
                        'winner': w, 'won': won, 'vwap': o['vwap'], 'pnl': pnl, 'pnl_slip1c': round(pnl - 0.01 * o['shares'], 6),
                        'entry_t': o['t']})
                    if not won and o['arm'] == 'taker':
                        day = time.strftime('%Y-%m-%d', time.gmtime(o['t']))
                        losses_day[day] += 1
                        if losses_day[day] == 3:
                            wr({'ev': 'DAY_STOP_RULE', 'day': day, 'note': '3rd taker loss of the UTC day (recorded, paper keeps trading)'})
                del openp[key]
        hb = OUT + '/.hb.tmp'
        with open(hb, 'w') as f:
            f.write(str(sec))
        os.replace(hb, HB)


if __name__ == '__main__':
    main()

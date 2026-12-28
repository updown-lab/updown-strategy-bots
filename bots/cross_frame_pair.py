#!/usr/bin/env python3
"""cross_frame_pair.py - PAPER bot. A btc 15m market and its last 5m child end at the same moment E but start from different
prices. A pair of opposite sides pays 1 only if the close lands outside the two start prices.
At 120 / 180 / 240 s after the 5m open: diff = mid(15m Up) - mid(5m Up). diff >= 0.05 -> pair (15m Down, 5m Up);
diff <= -0.05 -> pair (15m Up, 5m Down); otherwise no trade.
Leg 1: taker, 10 shares of the 5m token walked on the local book 0.5 s after the decision, fee from fees.py.
Leg 2: virtual post-only bid, 10 shares of the 15m token at its mid rounded down to the cent, cancelled 5 s before the
end, filled by the strict model of market_book.py, no fee. If it is not filled, leg 1 is held alone.
Settles by itself, no collector needed. Usage: PAPER_SAFE=1 python cross_frame_pair.py"""
import os, sys, json, time, math, hashlib, requests
if os.environ.get('PAPER_SAFE') != '1':
    raise SystemExit('PAPER_SAFE=1 required')
import fees
from paths import DATA_DIR
import oslock as fcntl
import market_book
VERSION = 'cross_frame_pair 1.0.1'
D = DATA_DIR + '/cross_frame_pair'; LED = D + '/ledger.jsonl'; HB = DATA_DIR + '/.cross_frame_pair_heartbeat'
KS, THR, N, LAT, CANCEL_AT = (120, 180, 240), 0.05, 10, 0.5, -5
S = requests.Session(); S.headers.update({'User-Agent': 'pm-paper-bots/1.0'})
fee = lambda p: fees.rate('btc', '5m') * p * (1 - p)


def wr(d):
    d['t'] = round(time.time(), 3); d['version'] = VERSION
    with open(LED, 'a') as f:
        f.write(json.dumps(d, separators=(',', ':')) + '\n')


def market(f, T):
    try:
        d = S.get('https://gamma-api.polymarket.com/events', params={'slug': 'btc-updown-%s-%d' % (f, T)}, timeout=6).json()
        m = d[0]['markets'][0]; outs = json.loads(m['outcomes']); toks = json.loads(m['clobTokenIds'])
        return {'Up': toks[outs.index('Up')], 'Down': toks[outs.index('Down')], 'm': m}
    except Exception:
        return None


def outcome(f, T):
    mk = market(f, T)
    try:
        m = mk['m']; op = [float(x) for x in json.loads(m['outcomePrices'])]; outs = json.loads(m['outcomes'])
        if m.get('closed') and max(op) >= 0.99:
            return outs[op.index(max(op))]
    except Exception:
        pass
    return None


def mid(b, t):
    bb, _, ba, _ = b.best(t)
    return (bb + ba) / 2 if bb is not None and ba is not None else None


def main():
    os.makedirs(D, exist_ok=True)
    lk = open(DATA_DIR + '/locks/cross_frame_pair.lock', 'w')
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        sys.exit('another cross_frame_pair runs')
    wr({'ev': 'START', 'pid': os.getpid(), 'sha256': hashlib.sha256(open(os.path.abspath(__file__), 'rb').read()).hexdigest(),
        'market_book_sha256': hashlib.sha256(open(market_book.__file__, 'rb').read()).hexdigest()})
    done, opn = set(), {}
    try:
        for l in open(LED):
            try:
                r = json.loads(l)
            except ValueError:               # half-written line after a crash
                continue
            if r['ev'] in ('DEC', 'NOSIG', 'NOBOOK'):
                done.add((r['k'], r['T15']))
            elif r['ev'] == 'PAIR':
                opn[(r['k'], r['T15'])] = r
            elif r['ev'] == 'SETTLE':
                opn.pop((r['k'], r['T15']), None)
    except FileNotFoundError:
        pass
    cur = None; pend = []; live = []; last_settle = last_hb = 0
    while True:
        now = time.time()
        if now - last_hb >= 5:
            last_hb = now
            try:
                with open(HB, 'w') as f:
                    f.write(str(int(now)))
            except OSError:                  # another program has the file open (Windows)
                pass
        T15 = int(now) // 900 * 900; T5 = T15 + 600; E = T15 + 900
        if (cur is None or cur['T15'] != T15) and now >= T5 - 40:
            if cur is None or cur['T15'] != T15 or cur.get('b') is None:
                m15, m5 = market('15m', T15), market('5m', T5)
                if m15 and m5:
                    if cur and cur.get('b') and cur['E'] + 10 < now:
                        cur['b'].close()
                    cur = {'T15': T15, 'T5': T5, 'E': E, 'm15': m15, 'm5': m5,
                           'b': market_book.Books([m15['Up'], m15['Down'], m5['Up'], m5['Down']]).start()}
                    wr({'ev': 'MARKETS', 'T15': T15, 'T5': T5})
                else:
                    time.sleep(1)
        if cur and cur['T15'] == T15:
            b = cur['b']
            for k in KS:
                if (k, T15) in done or now < T5 + k:
                    continue
                done.add((k, T15))
                if now > T5 + k + 5 or not b.ready():
                    wr({'ev': 'NOBOOK', 'k': k, 'T15': T15, 'why': 'late' if now > T5 + k + 5 else 'not_ready'}); continue
                m15, m5 = mid(b, cur['m15']['Up']), mid(b, cur['m5']['Up'])
                if m15 is None or m5 is None:
                    wr({'ev': 'NOBOOK', 'k': k, 'T15': T15, 'why': 'one_sided_book'}); continue
                diff = m15 - m5
                if abs(diff) < THR - 1e-9:
                    wr({'ev': 'NOSIG', 'k': k, 'T15': T15, 'mid15': round(m15, 4), 'mid5': round(m5, 4)}); continue
                s15, s5 = ('Down', 'Up') if diff > 0 else ('Up', 'Down')
                dec = {'ev': 'DEC', 'k': k, 'T15': T15, 'T5': T5, 'mid15': round(m15, 4), 'mid5': round(m5, 4), 'diff': round(diff, 4),
                       'side15': s15, 'side5': s5}
                wr(dict(dec)); dec['t0'] = now; pend.append((now + LAT, dec, cur))
        for item in [p for p in pend if p[0] <= now]:
            pend.remove(item); _, dec, c = item; b = c['b']
            t5, t15 = c['m5'][dec['side5']], c['m15'][dec['side15']]
            sh = usd = 0.0
            for p, s in b.asks(t5):
                if p > 0.99:
                    break
                take = min(s, N - sh); sh += take; usd += take * p
                if sh >= N - 1e-9:
                    break
            row = {'ev': 'LEG1', 'k': dec['k'], 'T15': dec['T15'], 'side5': dec['side5'], 'filled': sh >= N - 1e-9}
            if not row['filled']:
                wr(row); continue
            vw = usd / N; row.update(vwap=round(vw, 4), usd=round(usd, 4), fee=round(fee(vw) * N, 5)); wr(row)
            bb, _, ba, _ = b.best(t15)
            px = math.floor(((bb + ba) / 2) * 100 + 1e-9) / 100 if bb is not None and ba is not None else None
            o = b.post('L2', t15, px, N, c['E'] + CANCEL_AT) if px and px > 0 else None
            live.append((dec, row, o, px, c))
        for item in list(live):
            dec, l1, o, px, c = item
            if o is not None and o.state == 'LIVE' and now < c['E'] + CANCEL_AT + 1:
                continue
            live.remove(item)
            pr = {'ev': 'PAIR', 'k': dec['k'], 'T15': dec['T15'], 'T5': dec['T5'], 'side15': dec['side15'], 'side5': dec['side5'],
                  'diff': dec['diff'], 'l1_vwap': l1['vwap'], 'l1_usd': l1['usd'], 'l1_fee': l1['fee'], 'l2_px': px,
                  'l2_state': o.state if o else 'NOPRICE', 'l2_how': o.how if o else None, 'l2_queue': round(o.queue, 2) if o else None,
                  'l2_fill_rel': round(o.t_fill - c['T5'], 1) if o and o.t_fill else None}
            wr(pr); opn[(dec['k'], dec['T15'])] = pr
        if now - last_settle > 60:
            last_settle = now
            for key, r in list(opn.items()):
                if now < r['T15'] + 900 + 120:
                    continue
                w15, w5 = outcome('15m', r['T15']), outcome('5m', r['T5'])
                if w15 is None or w5 is None:
                    continue
                won5 = int(w5 == r['side5']); won15 = int(w15 == r['side15'])
                l1 = N * won5 - r['l1_usd'] - r['l1_fee']
                f2 = r['l2_state'] == 'FILLED'
                l2 = (N * won15 - N * r['l2_px']) if f2 else 0.0
                wr({'ev': 'SETTLE', 'k': r['k'], 'T15': r['T15'], 'w15': w15, 'w5': w5, 'won5': won5, 'won15': won15,
                    'l2_filled': f2, 'leg1_pnl': round(l1, 5), 'leg2_pnl': round(l2, 5), 'pair_pnl': round(l1 + l2, 5)})
                opn.pop(key)
        time.sleep(0.05)


if __name__ == '__main__':
    main()

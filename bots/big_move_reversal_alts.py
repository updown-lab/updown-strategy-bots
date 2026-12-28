#!/usr/bin/env python3
"""big_move_reversal_alts.py - PAPER forward test of the big_move_reversal rule on xrp / doge / bnb / hype 5m (same code as big_move_reversal_sol.py). PAPER ONLY:
no keys, no orders, public reads only. Same rule as big_move_reversal (T-120 decision, older bit = official result of the slot
before the running one, provisional bit = Binance, |z| >= 1 with sigma of 30 days of Binance 5m candles before 00:00Z,
UU -> Down, DD -> Up). Two variants on the same signal, 10 USD paper stake, fee from fees.py:
  A = buy at the decision: walk the asks of the book read at the decision.
  B = wait for the first public print (BUY of either outcome) stamped >= D + 3 s, up to D + 60 s, then read the book
      and walk the asks; no print by D + 60 -> no trade (NOFILL_B). The print price is logged too.
Settlement on the official winner (data/gamma_results.jsonl). Ledger data/big_move_reversal_alts/ledger.jsonl."""
import random
import os, sys, json, time, math, statistics, threading
import fees
from paths import DATA_DIR
import oslock as fcntl
_av = sys.argv[:]
sys.argv = [sys.argv[0]]
import two_candle_reversal as P                                    # walk / view / books / iso_ts / SESS (main() not run)
sys.argv = _av
VERSION = 'big_move_reversal_alts 1.0.1'
COINS = tuple(x for x in os.environ.get('ALT_COINS', 'xrp,doge,bnb,hype').split(',') if x)
OUT = (DATA_DIR + '/big_move_reversal_alts')
LED = OUT + '/ledger.jsonl'
HB = (DATA_DIR + '/.big_move_reversal_alts_heartbeat')
LOCK = (DATA_DIR + '/locks/big_move_reversal_alts.lock')
TRUTH = (DATA_DIR + '/gamma_results.jsonl')
PRE_S, PRE_WIN, B_FROM, B_TO, STAKE, ZTHR = 120, 20.0, 3, 60, 10.0, 1.0
os.makedirs(OUT, exist_ok=True)
HDR = {'User-Agent': 'pm-paper-bots/1.0'}


def wr(row):
    row.setdefault('t', round(time.time(), 3)); row['version'] = VERSION
    with open(LED, 'a') as f:
        f.write(json.dumps(row, separators=(',', ':')) + '\n')


def jget(url, params=None, timeout=8):
    try:
        r = P.SESS.get(url, params=params, headers=HDR, timeout=timeout)
        return r.json() if r.status_code == 200 else None
    except Exception:
        return None


def klines(coin, interval, start_s, end_s):
    out, s = [], start_s * 1000
    while s < end_s * 1000:
        b = jget('https://api.binance.com/api/v3/klines', {'symbol': coin.upper() + 'USDT', 'interval': interval,
                                                           'startTime': s, 'endTime': end_s * 1000 - 1, 'limit': 1000})
        if not b:
            break
        out += [(x[0] // 1000, float(x[1]), float(x[4]), x[6]) for x in b]
        s = b[-1][0] + 60000 * (5 if interval == '5m' else 1)
        if len(b) < 1000:
            break
    return out


SIG = {}


def sigma(coin, day0):
    k = (coin, day0)
    if k not in SIG:
        bars = klines(coin, '5m', day0 - 30 * 86400, day0)
        lr = [math.log(c / o) for t, o, c, _ in bars if t >= day0 - 30 * 86400 and t + 300 <= day0 and o > 0 and c > 0]
        SIG[k] = statistics.stdev(lr) if len(lr) >= 30 else None
        wr({'ev': 'SIGMA', 'coin': coin, 'day0': day0, 'sigma': SIG[k], 'n': len(lr)})
    return SIG[k]


TR = {}
TR_OFF = [0]


def truth_poll():
    try:
        with open(TRUTH) as f:
            f.seek(TR_OFF[0]); data = f.read(); TR_OFF[0] = f.tell()
    except Exception:
        return
    for l in data.splitlines():
        try:
            r = json.loads(l)
        except Exception:
            continue
        if r.get('coin') in COINS and r.get('winner') in ('Up', 'Down'):
            TR[(r['coin'], int(r['ts']))] = r['winner']


def market(coin, T):
    ev = jget('https://gamma-api.polymarket.com/events', [('slug', '%s-updown-5m-%d' % (coin, T))])
    if not ev or not ev[0].get('markets'):
        return None
    m = ev[0]['markets'][0]
    try:
        tk = json.loads(m.get('clobTokenIds') or '[]'); ou = json.loads(m.get('outcomes') or '[]')
    except Exception:
        return None
    if 'Up' not in ou or 'Down' not in ou or len(tk) < 2:
        return None
    ui = ou.index('Up')
    return {'up': str(tk[ui]), 'dn': str(tk[1 - ui]), 'cid': str(m.get('conditionId') or ''), 'slug': ev[0].get('slug')}


def book_fill(tok):
    bk, t0, t1 = P.books([tok])
    v = P.view((bk or {}).get(tok))
    if v is None or not v['_asks']:
        return None, v, t1
    f = P.walk(v['_asks'], usd=STAKE, fee_rate=fees.CRYPTO)
    vv = {k: v[k] for k in ('bb', 'ba', 'bb_sz', 'ba_sz', 'asks5', 'bids5', 'last')}
    return f, vv, t1


def first_print(cid, D):
    tr = (jget('https://data-api.polymarket.com/v2/trades', {'condition': cid, 'limit': random.randint(300, 499), 'taker_only': 'false'}) or {}).get('data')
    if not tr:
        return None
    w = sorted([x for x in tr if D + B_FROM <= x['timestamp'] <= D + B_TO and x.get('side') == 'BUY'], key=lambda x: x['timestamp'])
    return w[0] if w else None


def b_worker(coin, T, D, m, side, ikey):
    tok = m['up'] if side == 'Up' else m['dn']
    while time.time() <= D + B_TO + 3:
        x = first_print(m['cid'], D)
        if x:
            f, v, t1 = book_fill(tok)
            e3 = float(x['price']) if x.get('outcome') == side else round(1 - float(x['price']), 4)
            ok = f and f['shares'] > 0 and f['vwap'] and f['vwap'] <= 0.95
            wr({'ev': 'FILL_B' if ok else 'NOFILL_B', 'ikey': ikey, 'coin': coin, 'T': T, 'side': side, 'fill': f, 'book': v,
                'print': {'ts': x['timestamp'], 'outcome': x.get('outcome'), 'price': float(x['price']), 'size': float(x['size'])},
                'print_price': e3, 'lat_from_D': round(t1 - D, 2), 'why': None if ok else 'no_ask'})
            return
        time.sleep(3)
    wr({'ev': 'NOFILL_B', 'ikey': ikey, 'coin': coin, 'T': T, 'side': side, 'why': 'no_print_by_D+60'})


def heartbeat():
    with open(HB, 'w') as f:
        f.write(str(int(time.time())))


def load_state():
    done, pend = set(), {}
    if os.path.exists(LED):
        for l in open(LED):
            try:
                r = json.loads(l)
            except Exception:
                continue
            k = r.get('ikey')
            if r.get('ev') in ('DECISION', 'SKIP') and k: done.add((r['coin'], r['T']))
            if r.get('ev') in ('FILL_A', 'FILL_B') and k: pend[(k, r['ev'][-1])] = r
            if r.get('ev') == 'SETTLE' and k:
                pend.pop((k, r.get('variant')), None); SETTLED.add((k, r.get('variant')))
    return done, pend


def main():
    if os.environ.get('PAPER_SAFE') != '1':
        sys.exit('run under PAPER_SAFE=1')
    lk = open(LOCK, 'w')
    fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    done, pend = load_state()
    wr({'ev': 'START', 'coins': COINS, 'stake': STAKE, 'z_thr': ZTHR, 'pre_s': PRE_S, 'b_window': [B_FROM, B_TO],
        'open_positions': len(pend)})
    MK = {}
    while True:
        now = time.time()
        heartbeat(); truth_poll()
        T = (int(now) // 300 + 1) * 300            # next market start
        D = T - PRE_S
        for coin in COINS:
            if MK.get((coin, T)) is None and now >= T - 290 and now - MKTRY.get((coin, T), 0) >= 10:
                MKTRY[(coin, T)] = now
                MK[(coin, T)] = market(coin, T)
            if (coin, T) in done or now < D:
                continue
            m = MK.get((coin, T))
            ikey = 'big_move_reversal_alts|%s|%d' % (coin, T)
            base = {'ikey': ikey, 'coin': coin, 'tf': '5m', 'T': T}
            final = now > D + PRE_WIN
            s0, s1 = T - 300, T - 600
            old = TR.get((coin, s1))
            if m is None or old is None:
                if final:
                    wr(dict(base, ev='SKIP', why='no_market' if m is None else 'truth_missing_j2')); done.add((coin, T))
                continue
            bars = klines(coin, '1m', s0, int(now) // 60 * 60 + 60)
            if not bars or bars[0][0] != s0:
                if final:
                    wr(dict(base, ev='SKIP', why='no_binance')); done.add((coin, T))
                continue
            o, last = bars[0][1], bars[-1][2]
            prov = 'U' if last >= o else 'D'
            pat2 = old[0] + prov
            sg = sigma(coin, int(D) // 86400 * 86400)
            z = math.log(last / o) / sg if sg else None
            row = dict(base, ev='DECISION', pat2=pat2, z=None if z is None else round(z, 4), sigma=sg, open=o, last=last,
                       last_bar=bars[-1][0], cid=m['cid'], up=m['up'], dn=m['dn'])
            done.add((coin, T))
            if pat2 not in ('UU', 'DD') or z is None or abs(z) < ZTHR:
                row.update(action='NOTRADE', why='no_signal' if pat2 not in ('UU', 'DD') else 'small_move')
                wr(row); continue
            side = 'Down' if pat2 == 'UU' else 'Up'
            row.update(action='TRADE', side=side); wr(row)
            f, v, t1 = book_fill(m['up'] if side == 'Up' else m['dn'])
            if f and f['shares'] > 0 and f['vwap'] and f['vwap'] <= 0.95:
                r = dict(base, ev='FILL_A', side=side, fill=f, book=v, lat_from_D=round(t1 - D, 2))
                wr(r); pend[(ikey, 'A')] = r
            else:
                wr(dict(base, ev='NOFILL_A', side=side, book=v, why='no_ask'))
            threading.Thread(target=b_worker, args=(coin, T, D, m, side, ikey), daemon=True).start()
        # pick up B fills written by workers
        if os.path.exists(LED) and now - LASTSCAN[0] >= 15:
            LASTSCAN[0] = now
            for l in open(LED).readlines()[-200:]:
                try:
                    r = json.loads(l)
                except Exception:
                    continue
                if r.get('ev') == 'FILL_B' and (r['ikey'], 'B') not in pend and not any(
                        k == (r['ikey'], 'B') for k in SETTLED):
                    pend[(r['ikey'], 'B')] = r
        for (k, var), r in list(pend.items()):
            w = TR.get((r['coin'], r['T']))
            if w is None:
                continue
            f = r['fill']; won = int(w == r['side'])
            pnl = f['shares'] * won - f['notional'] - f['fee']
            wr({'ev': 'SETTLE', 'ikey': k, 'variant': var, 'coin': r['coin'], 'T': r['T'], 'side': r['side'], 'winner': w,
                'won': won, 'vwap': f['vwap'], 'shares': f['shares'], 'notional': f['notional'], 'fee': f['fee'],
                'pnl': round(pnl, 6), 'print_price': r.get('print_price')})
            SETTLED.add((k, var)); del pend[(k, var)]
        for k in [k for k in MK if k[1] < now - 3600]:
            del MK[k]
        time.sleep(1)


SETTLED = set()
MKTRY = {}
LASTSCAN = [0.0]
if __name__ == '__main__':
    main()

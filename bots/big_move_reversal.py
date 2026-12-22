#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""big_move_reversal.py - third two_candle_reversal variant, `big_move_reversal`.  PAPER ONLY.
Same rules as `before_open` (two_candle_reversal.py, imported unchanged and read-only), plus one gate: a signalled pattern (UU/DD) is
traded only if |z| >= 1, z = logret(open of the running candle -> Binance price at the decision, T-120 s) / sigma,
sigma = sample std of ln(close/open) of that coin+frame's full Binance candles whose open is in the 30 days before the
sigma reference time (computed at start, refreshed every 24 h, logged as SIGMA rows).  Else NOTRADE `small_move`.
5m/15m/1h candles = Binance spot klines of that interval; 4h candles = 1h klines aggregated on the Polymarket ET 4h
grid (win4h/next4h), complete windows only.  at_open / before_open and their ledgers are not touched.
Usage: big_move_reversal.py [--dry MINUTES] | --status"""
import os, sys, json, time, math, threading, collections, statistics
from paths import DATA_DIR
import oslock as fcntl

_argv = sys.argv[:]
sys.argv = [sys.argv[0]]                      # two_candle_reversal must not see our flags at import (its VARIANT stays None)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import two_candle_reversal as P
sys.argv = _argv

ZVERSION = 'big_move_reversal 1.1.0'     # big_move_reversal trades 5m only
ZNAME = 'big_move_reversal'
MODE = 'dry' if '--dry' in sys.argv else ('status' if '--status' in sys.argv else 'paper')
TFS_Z = ('5m',)                  # frames decided by big_move_reversal (set in main() only; importers unaffected)
Z_THR = 1.0
SIG_DAYS = 30
SIG_REFRESH = 86400
SIG_URLS = ('https://api.binance.com/api/v3/klines', 'https://data-api.binance.vision/api/v3/klines')

# --- identity and paths of the third variant (the before_open code path is reused: P.VARIANT = 'before_open' internally)
P.VARIANT = 'before_open'
P.MODE = MODE
P.TAG = 'two_candle_reversal_%s' % ZNAME
P.OUT = '%s/two_candle_reversal%s/%s' % (P.BASE, '_dry' if MODE == 'dry' else '', ZNAME)
P.LED = P.OUT + '/ledger.jsonl'
P.HBJ = P.OUT + '/heartbeat.json'
P.FIRSTF = P.OUT + '/first_start.txt'
P.HB = (DATA_DIR + '/.two_candle_reversal_%s_heartbeat%s') % (ZNAME, '_dry' if MODE == 'dry' else '')
P.LOCK = (DATA_DIR + '/locks/two_candle_reversal_%s%s.lock') % (ZNAME, '_dry' if MODE == 'dry' else '')
P.SESS.headers.update(P.HDR)


def wr(row):
    row.setdefault('t', round(time.time(), 3))
    row['tag'] = P.TAG
    row['variant'] = ZNAME
    with P.WLOCK:
        with open(P.LED, 'a') as f:
            f.write(json.dumps(row, separators=(',', ':')) + '\n')


def ikey_of(m, coin, tf, T):
    return '%s|%s' % (ZNAME, (m or {}).get('cid') or P.slug_of(coin, tf, T))


def heartbeat(now):
    P.atomic_write(P.HB, str(int(now)))
    P.atomic_write(P.HBJ, json.dumps({'ts': int(now), 'version': ZVERSION, 'base_version': P.VERSION, 'variant': ZNAME,
                                      'mode': MODE, 'first_start': P.FIRST[0], 'counts': dict(P.CNT),
                                      'pending_settle': len(P.PEND), 'errors': dict(P.ERRC), 'markets_known': len(P.MK),
                                      'official_known': len(P.OFF), 'proxies': len(P.PROXY),
                                      'sigma_ref_t': {'%s_%s' % k: v['ref_t'] for k, v in SIG.items()}}))


P.wr = wr
P.ikey_of = ikey_of
P.heartbeat = heartbeat


# ---------------------------------------------------------------- sigma
SIG = {}                  # (coin, tf) -> dict(sigma, n, mean, ref_t, lo, first, last)
SIGL = threading.Lock()


def klines_iv(coin, interval, start_s, end_s):
    """all klines of `interval` with open in [start_s, end_s) -> [(open_s, open, close, close_ms)]; None on failure"""
    sym = coin.upper() + 'USDT'
    step = {'5m': 300, '15m': 900, '1h': 3600}[interval]
    out, t = [], int(start_s)
    while t < end_s:
        rows = None
        for url in SIG_URLS:
            try:
                r = P.SESS.get(url, params={'symbol': sym, 'interval': interval, 'startTime': t * 1000,
                                            'endTime': int(end_s) * 1000 - 1, 'limit': 1000}, timeout=10)
                if r.status_code == 200:
                    rows = r.json()
                    break
                P.err('sigma_http', '%s %s %s' % (url, r.status_code, r.text[:120]))
            except Exception as e:
                P.err('sigma_exc', '%s %r' % (url, e))
        if rows is None:
            return None
        if not rows:
            break
        for k in rows:
            o = int(k[0]) // 1000
            if start_s <= o < end_s:
                out.append((o, float(k[1]), float(k[4]), int(k[6])))
        nt = int(rows[-1][0]) // 1000 + step
        if nt <= t:
            break
        t = nt
        time.sleep(0.15)
    d = {}
    for x in out:
        d[x[0]] = x
    return [d[k] for k in sorted(d)]


def candle_logrets(coin, tf, ref_t):
    """full candles of (coin, tf) with open in [ref_t - 30 d, ref_t) and closed by ref_t -> (logrets, first, last)"""
    lo = ref_t - SIG_DAYS * 86400
    if tf in ('5m', '15m', '1h'):
        span = P.SPAN[tf]
        bars = klines_iv(coin, tf, lo, ref_t)
        if bars is None:
            return None
        c = [(o, op, cl) for o, op, cl, _ in bars if o >= lo and o + span <= ref_t]
    else:
        bars = klines_iv(coin, '1h', P.win4h(lo), ref_t)
        if bars is None:
            return None
        by = {b[0]: b for b in bars}
        c = []
        s = P.win4h(lo)
        if s < lo:
            s = P.next4h(s)
        while True:
            e = P.next4h(s)
            if e > ref_t:
                break
            hs = list(range(s, e, 3600))
            if all(h in by for h in hs):
                c.append((s, by[hs[0]][1], by[hs[-1]][2]))
            s = e
    lr = [math.log(cl / op) for _, op, cl in c if op > 0 and cl > 0]
    if len(lr) < 30:
        return None
    return lr, c[0][0], c[-1][0]


def refresh_sigma(ref_t=None):
    ref_t = ref_t if ref_t is not None else time.time()
    for coin in P.COINS:
        for tf in P.TFS:
            res = candle_logrets(coin, tf, ref_t)
            if res is None:
                wr({'ev': 'SIGMA', 'coin': coin, 'tf': tf, 'ok': False, 'ref_t': round(ref_t, 3)})
                continue
            lr, first, last = res
            row = {'sigma': statistics.stdev(lr), 'n': len(lr), 'mean': statistics.fmean(lr), 'ref_t': round(ref_t, 3),
                   'lo': round(ref_t - SIG_DAYS * 86400, 3), 'first': first, 'last': last}
            with SIGL:
                SIG[(coin, tf)] = row
            wr({'ev': 'SIGMA', 'coin': coin, 'tf': tf, 'ok': True, **row})


def sigma_thread(first_ref):
    nxt = first_ref + SIG_REFRESH
    while True:
        if time.time() >= nxt:
            try:
                refresh_sigma()
            except Exception as e:
                P.err('sigma_refresh', repr(e))
            nxt += SIG_REFRESH
        time.sleep(30)


def zinfo(coin, tf, info):
    with SIGL:
        s = SIG.get((coin, tf))
    lr = None                                  # exact ln(last / open) (two_candle_reversal rounds its logged logret)
    if info and info.get('ok') and info.get('open') and info.get('last') and info['open'] > 0 and info['last'] > 0:
        lr = math.log(info['last'] / info['open'])
    if s is None or lr is None or not s['sigma'] > 0:
        return {'z': None, 'sigma': s and s['sigma'], 'sigma_n': s and s['n'], 'sigma_ref_t': s and s['ref_t'],
                'logret': lr, 'z_thr': Z_THR}
    return {'z': lr / s['sigma'], 'sigma': s['sigma'], 'sigma_n': s['n'], 'sigma_ref_t': s['ref_t'], 'logret': lr,
            'z_thr': Z_THR}


# ---------------------------------------------------------------- B decision with the z gate (copy of P.do_B + gate)
def do_B(units, now):
    work = []
    for coin, tf, T in units:
        D = T - P.PRE_S
        m = P.mk(coin, tf, T)
        if now > D + P.PRE_WIN:
            P.skip(coin, tf, T, D, now, 'no_market' if m is None else 'late')
            continue
        if m is None or now - P.BTRY.get((coin, tf, T), 0) < 2.0:
            continue
        P.BTRY[(coin, tf, T)] = now
        bit, info = P.provisional(coin, tf, T, now)
        if bit is None:
            continue
        pats, srcp, sl = P.patterns(coin, tf, T, now, j1=(bit, 'b'))
        info['bn_server_ms'] = P.bn_server_time()
        work.append((coin, tf, T, D, m, pats, srcp, sl, info))
    if not work:
        return
    cur = [P.mk(c, tf, P.prev_start(tf, T)) for c, tf, T, *_ in work]
    toks = []
    for w, cm in zip(work, cur):
        toks += [w[4]['up'], w[4]['dn']]
        if cm:
            toks += [cm['up'], cm['dn']]
    bk, t_req, t_resp = P.books(toks)
    now2 = time.time()
    for (coin, tf, T, D, m, pats, srcp, sl, info), cm in zip(work, cur):
        final = now2 > D + P.PRE_WIN
        miss = [j for j in (2,) if pats['2'][0] == '?']
        zi = zinfo(coin, tf, info)
        extra = {'binance': info, 'provisional_bit': pats['1'], 'running_market': None, 'zgate': zi,
                 'z': zi['z'], 'sigma': zi['sigma']}
        if cm is not None and bk is not None:
            ru, rd = P.view(bk.get(cm['up'])), P.view(bk.get(cm['dn']))
            extra['running_market'] = {'slug': cm['slug'], 'up_bb': ru and ru['bb'], 'up_ba': ru and ru['ba'],
                                       'dn_bb': rd and rd['bb'], 'dn_ba': rd and rd['ba'], 'ts': ru and ru['ts']}
        if miss:
            if final:
                P.skip(coin, tf, T, D, now2, 'truth_missing_j2', pats, srcp, sl, extra)
            continue
        side = P.side_of(pats['2'])
        if side is None:
            row = P.decision_row(coin, tf, T, m, D, now2, t_req, t_resp, pats, srcp, sl, None, bk, 'NOTRADE',
                                 'no_signal', extra)
            P.emit_decision(row, m, now2)
            continue
        if zi['z'] is None:                          # no sigma (or no move): no trade, logged
            row = P.decision_row(coin, tf, T, m, D, now2, t_req, t_resp, pats, srcp, sl, None, bk, 'SKIP',
                                 'no_sigma', extra)
            P.emit_decision(row, m, now2)
            continue
        if abs(zi['z']) < Z_THR:
            row = P.decision_row(coin, tf, T, m, D, now2, t_req, t_resp, pats, srcp, sl, None, bk, 'NOTRADE',
                                 'small_move', extra)
            row['signal_side'] = side
            P.emit_decision(row, m, now2)
            continue
        if bk is None:
            if final:
                P.skip(coin, tf, T, D, now2, 'no_book', pats, srcp, sl, extra)
            continue
        action, reason, f = P.do_fill(None, m, bk, side)
        if action == 'SKIP' and not final:
            continue
        row = P.decision_row(coin, tf, T, m, D, now2, t_req, t_resp, pats, srcp, sl, side, bk, action, reason, extra)
        row['fill'] = f
        P.emit_decision(row, m, now2)


P.do_B = do_B


def status():
    led = P.LED.replace('/two_candle_reversal_dry/', '/two_candle_reversal/')
    c = collections.Counter(); reasons = collections.Counter()
    if os.path.exists(led):
        for line in open(led):
            try:
                r = json.loads(line)
            except Exception:
                continue
            e = r.get('ev'); c[e] += 1
            if e == 'DECISION':
                c['dec_' + r['action']] += 1
                c['dec_%s_%s' % (r['tf'], r['action'])] += 1
                if r['reason']:
                    reasons[r['reason']] += 1
            if e == 'CHECK' and r.get('pattern_changed'):
                c['pattern_changed'] += 1
    hb = None
    try:
        h = json.load(open(P.HBJ.replace('/two_candle_reversal_dry/', '/two_candle_reversal/')))
        hb = {'age_s': int(time.time() - h['ts']), 'pending_settle': h['pending_settle'], 'errors': h['errors']}
    except Exception:
        pass
    print(json.dumps({ZNAME: {'counts': dict(c), 'reasons': dict(reasons), 'heartbeat': hb}}, indent=1))


def main():
    if MODE == 'status':
        status()
        return
    if os.environ.get('PAPER_SAFE') != '1':
        sys.exit('PAPER_SAFE=1 required (paper only) - exit')
    P.TFS = TFS_Z                              # decide 5m only; open positions of other frames still settle
    os.makedirs(P.OUT, exist_ok=True)
    os.makedirs((DATA_DIR + '/locks'), exist_ok=True)
    lk = open(P.LOCK, 'w')
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        sys.exit('another two_candle_reversal %s instance runs' % ZNAME)
    now0 = time.time()
    run_until = None
    if MODE == 'dry':
        args = [a for a in sys.argv[1:] if not a.startswith('--')]
        run_until = now0 + 60 * (float(args[0]) if args else 10.0)
    if os.path.exists(P.FIRSTF):
        P.FIRST[0] = float(open(P.FIRSTF).read().strip())
    else:
        P.FIRST[0] = now0
        P.atomic_write(P.FIRSTF, str(now0))
    n = P.restore()
    since = P.LAST_ALIVE[0]
    wr({'ev': 'START', 'version': ZVERSION, 'base_version': P.VERSION, 'mode': MODE,
        'bot_sha256': P.sha256_file(os.path.abspath(__file__)), 'base_sha256': P.sha256_file(os.path.abspath(P.__file__)),
        'paper_safe': os.environ.get('PAPER_SAFE'), 'pid': os.getpid(), 'first_start': P.FIRST[0],
        'ledger_rows': n, 'decided': len(P.DECIDED), 'pending_settle': len(P.PEND), 'last_alive': since,
        'run_until': run_until, 'coins': P.COINS, 'tfs': P.TFS, 'stake': P.STAKE, 'z_thr': Z_THR, 'sig_days': SIG_DAYS})
    ref0 = time.time()
    refresh_sigma(ref0)
    threading.Thread(target=sigma_thread, args=(ref0,), daemon=True).start()
    threading.Thread(target=P.market_thread, daemon=True).start()
    P.missed(now0, since)
    P.main_loop(run_until)


if __name__ == '__main__':
    main()

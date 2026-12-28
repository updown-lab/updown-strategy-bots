#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""guarded_reversal.py - PAPER bots. The two-candle reversal at the open, with guards on the cost of the entry.
Rule: the last two markets of a frame ended Up-Up -> buy Down, Down-Down -> buy Up. The decision uses the first book read
that starts 3 s or more after the open. Guards: skip if the spread of that side is above 2 cents, or if the average price
of a 10 USD walk is more than 1 cent above the mid. Then 10 USD are bought at the asks, fee from fees.py.
  low_price     : btc and eth, 5m 15m 4h, only if the average price is below 0.40
  with_market   : btc, 5m 15m 1h 4h, only if the mid of that side is 0.60 or more
  with_market_4h: btc and eth, 4h, same 0.60 condition
The limits 0.40 and 0.60 were chosen after looking at early results, so the first days are in-sample.
Until 11 October low_price had no price limit and also traded 1h, and with_market also traded eth.
Needs truth_collector.py running. Usage: PAPER_SAFE=1 python guarded_reversal.py low_price|with_market|with_market_4h
[--dry MINUTES] | --status"""
import os, sys, json, time, threading, collections
import fees
from paths import DATA_DIR
import oslock as fcntl

VARIANTS = ('low_price', 'with_market', 'with_market_4h')
VAR = next((a for a in sys.argv[1:] if a in VARIANTS), None)
_argv = sys.argv[:]
sys.argv = [sys.argv[0]]
import two_candle_reversal as P
sys.argv = _argv

VERSION = 'guarded_reversal 1.1.1'
MODE = 'dry' if '--dry' in sys.argv else ('status' if '--status' in sys.argv else 'live')
BASE = DATA_DIR + '/guarded_reversal'
G_MKT_COINS = ('btc',)      # with_market decides btc only
G_OPEN_VWAP_MAX = 0.40      # low_price: 10 USD walk vwap, fee excluded
G_OPEN_TFS = ('5m', '15m', '4h')   # low_price frames
DELAY = 3.0               # s after the open: the decision poll must START at or after T + 3 s
SPREAD_MAX = 0.02         # skip if best ask - best bid of the side token > 2 c
WALK_OVER_MID = 0.01      # skip if walk vwap (fee excluded) > mid + 1 c
TOL = 1e-6
MKT_MID_MIN = 0.60        # with_market: side mid
OUT = '%s%s/%s' % (BASE, '_dry' if MODE == 'dry' else '', VAR)

P.VARIANT = 'at_open'      # decision moment = the open (missed-window logic)
P.TAG = VAR
P.MODE = MODE
P.OUT = OUT
P.LED = OUT + '/ledger.jsonl'
P.HBJ = OUT + '/heartbeat.json'
P.FIRSTF = OUT + '/first_start.txt'
P.HB = DATA_DIR + '/.guarded_reversal_%s_heartbeat%s' % (VAR, '_dry' if MODE == 'dry' else '')
P.LOCK = DATA_DIR + '/locks/guarded_reversal_%s%s.lock' % (VAR, '_dry' if MODE == 'dry' else '')
if VAR == 'with_market_4h':
    P.TFS = ('4h',)
elif VAR == 'low_price':
    P.TFS = G_OPEN_TFS
P.SESS.headers.update(P.HDR)


def wr(row):
    row.setdefault('t', round(time.time(), 3))
    row['tag'] = VAR
    row['variant'] = VAR
    with P.WLOCK:
        with open(P.LED, 'a') as f:
            f.write(json.dumps(row, separators=(',', ':')) + '\n')


def ikey_of(m, coin, tf, T):
    return '%s|%s' % (VAR, (m or {}).get('cid') or P.slug_of(coin, tf, T))


P.wr = wr
P.ikey_of = ikey_of


# ---------------------------------------------------------------- guard rule
def guards(var, v, fee_rate=P.FEE):
    """v = view of the pattern-side token at the decision book -> (ok, reason, info)"""
    if v is None or v['ba'] is None or v['bb'] is None:
        return False, 'no_bid_or_ask', {'spread': None, 'mid': None}
    spread = v['ba'] - v['bb']
    mid = (v['ba'] + v['bb']) / 2
    w = P.walk(v['_asks'], fee_rate=fee_rate)
    vwap = w['vwap']
    info = {'spread': round(spread, 6), 'mid': round(mid, 6), 'vwap10': vwap,
            'vwap_minus_mid': round(vwap - mid, 6) if vwap is not None else None, 'walk10': w}
    if spread > SPREAD_MAX + TOL:
        return False, 'spread_gt_2c', info
    if vwap is None:
        return False, 'no_ask_le_max', info
    if vwap - mid > WALK_OVER_MID + TOL:
        return False, 'walk_gt_mid_1c', info
    if var == 'low_price' and vwap >= G_OPEN_VWAP_MAX - TOL:
        return False, 'vwap_ge_0.40', info
    if var in ('with_market', 'with_market_4h') and mid < MKT_MID_MIN - TOL:
        return False, 'mkt_mid_lt_0.60', info
    return True, None, info


# ---------------------------------------------------------------- decisions
BOOK0 = {}        # (coin, tf, T) -> first book after T: dict(t_req, t_resp, up, dn)


def units(now):
    out = []
    for tf in P.TFS:
        T = P.start_of(tf, now)
        if now - T > P.DEC_TIMEOUT + 5:
            continue
        for c in P.COINS:
            if VAR == 'with_market' and c not in G_MKT_COINS:
                continue
            if (c, tf, T) not in P.DEC_UNIT and T >= P.FIRST[0]:
                out.append((c, tf, T))
    return out


def decide(units_, now, bk, t_req, t_resp):
    for coin, tf, T in units_:
        m = P.mk(coin, tf, T)
        key = (coin, tf, T)
        final = now >= T + P.DEC_TIMEOUT
        if m is None:
            if final:
                P.skip(coin, tf, T, T, now, 'no_market')
            continue
        if bk is not None and key not in BOOK0 and (m['up'] in bk or m['dn'] in bk):
            BOOK0[key] = {'t_req': round(t_req, 3), 't_resp': round(t_resp, 3), 'lat_from_T': round(t_resp - T, 3),
                          'up': P.strip(P.view(bk.get(m['up']))), 'dn': P.strip(P.view(bk.get(m['dn'])))}
        if t_req is None or t_req < T + DELAY:
            if final:
                P.skip(coin, tf, T, T, now, 'no_poll_after_delay')
            continue
        pats, srcp, sl = P.patterns(coin, tf, T, now)
        miss = [j for j in (1, 2) if pats['2'][2 - j] == '?']
        extra = {'book_T': BOOK0.get(key), 'delay_s': DELAY, 'guards': None}
        if miss:
            if final:
                P.skip(coin, tf, T, T, now, 'truth_missing_j' + '_'.join(map(str, miss)), pats, srcp, sl, extra)
            continue
        side = P.side_of(pats['2'])
        if side is None:
            row = P.decision_row(coin, tf, T, m, T, now, t_req, t_resp, pats, srcp, sl, None, bk, 'NOTRADE',
                                 'no_signal', extra)
            P.emit_decision(row, m, now)
            continue
        if bk is None or (m['up'] not in bk and m['dn'] not in bk):
            if final:
                P.skip(coin, tf, T, T, now, 'no_book', pats, srcp, sl, extra)
            continue
        v = P.view(bk.get(m['up'] if side == 'Up' else m['dn']))
        ok, reason, info = guards(VAR, v, fees.rate(coin, tf))
        extra['guards'] = dict(info, ok=ok, reason=reason, spread_max=SPREAD_MAX, walk_over_mid=WALK_OVER_MID,
                               mkt_mid_min=MKT_MID_MIN if VAR != 'low_price' else None,
                               vwap_max=G_OPEN_VWAP_MAX if VAR == 'low_price' else None)
        if not ok:
            row = P.decision_row(coin, tf, T, m, T, now, t_req, t_resp, pats, srcp, sl, side, bk, 'NOTRADE', reason, extra)
            row['signal_side'] = side
            P.emit_decision(row, m, now)
            continue
        action, reason, f = P.do_fill(None, m, bk, side)
        if action == 'SKIP' and not final:
            continue
        row = P.decision_row(coin, tf, T, m, T, now, t_req, t_resp, pats, srcp, sl, side, bk, action, reason, extra)
        row['fill'] = f
        P.emit_decision(row, m, now)


def heartbeat(now):
    P.atomic_write(P.HB, str(int(now)))
    P.atomic_write(P.HBJ, json.dumps({'ts': int(now), 'version': VERSION, 'variant': VAR, 'mode': MODE,
                                      'first_start': P.FIRST[0], 'counts': dict(P.CNT), 'pending_settle': len(P.PEND),
                                      'errors': dict(P.ERRC), 'markets_known': len(P.MK), 'tfs': P.TFS}))


P.heartbeat = heartbeat


def main_loop(run_until=None):
    tails = [P.TruthTail(p, k) for p, k in P.TRUTH_FILES]
    now = time.time()
    for t in tails:
        t.poll(now, first=True)
    last = collections.defaultdict(float)
    while True:
        now = time.time()
        if run_until and now >= run_until:
            heartbeat(now)
            return
        if now - last['truth'] >= 5:
            last['truth'] = now
            for t in tails:
                try:
                    t.poll(now)
                except Exception as e:
                    P.err('truth', '%s %s' % (os.path.basename(t.path), type(e).__name__))
            try:
                P.proxy_checks(now)
                P.settle(now)
            except Exception as e:
                P.err('settle', repr(e))
        busy = False
        try:
            us = units(now)
            toks = list(P.proxy_tokens(now))
            for c, tf, T in us:
                m = P.mk(c, tf, T)
                if m:
                    toks += [m['up'], m['dn']]
            if toks:
                bk, t_req, t_resp = P.books(toks)
                now = time.time()
                if bk is not None:
                    P.proxies(now, bk)
                if us:
                    decide(us, now, bk, t_req, t_resp)
                busy = True
            elif us:
                decide(us, now, None, None, None)
            P.afters(time.time())
        except Exception as e:
            P.err('loop', repr(e))
        if now - last['hb'] >= 5:
            last['hb'] = now
            try:
                heartbeat(now)
            except Exception as e:
                P.err('heartbeat', repr(e))
        time.sleep(P.POLL_S if busy else 0.25)


def status():
    out = {}
    for v in VARIANTS:
        led = '%s/%s/ledger.jsonl' % (BASE, v)
        c = collections.Counter(); reasons = collections.Counter()
        if os.path.exists(led):
            for line in open(led):
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                e = r.get('ev'); c[e] += 1
                if e == 'DECISION':
                    c['dec_%s_%s' % (r['tf'], r['action'])] += 1
                    reasons[r.get('reason')] += 1
        hb = None
        try:
            h = json.load(open('%s/%s/heartbeat.json' % (BASE, v)))
            hb = {'age_s': int(time.time() - h['ts']), 'pending_settle': h['pending_settle'], 'errors': h['errors']}
        except Exception:
            pass
        out[v] = {'counts': dict(c), 'reasons': dict(reasons), 'heartbeat': hb}
    print(json.dumps(out, indent=1))


def main():
    if MODE == 'status':
        status(); return
    if VAR is None:
        sys.exit('usage: guarded_reversal.py low_price|with_market|with_market_4h [--dry MINUTES] | --status')
    if os.environ.get('PAPER_SAFE') != '1':
        sys.exit('PAPER_SAFE=1 required (paper only) - exit')
    os.makedirs(OUT, exist_ok=True)
    lk = open(P.LOCK, 'w')
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        sys.exit('another %s instance runs' % VAR)
    now0 = time.time()
    run_until = None
    if MODE == 'dry':
        a = [x for x in sys.argv[1:] if not x.startswith('--') and x not in VARIANTS]
        run_until = now0 + 60 * (float(a[0]) if a else 10.0)
    if os.path.exists(P.FIRSTF):
        P.FIRST[0] = float(open(P.FIRSTF).read().strip())
    else:
        P.FIRST[0] = now0
        P.atomic_write(P.FIRSTF, str(now0))
    n = P.restore()
    since = P.LAST_ALIVE[0]
    wr({'ev': 'START', 'version': VERSION, 'variant': VAR, 'mode': MODE,
        'code_sha256': P.sha256_file(os.path.abspath(__file__)), 'paper_safe': os.environ.get('PAPER_SAFE'),
        'pid': os.getpid(), 'first_start': P.FIRST[0], 'ledger_rows': n, 'decided': len(P.DECIDED),
        'pending_settle': len(P.PEND), 'last_alive': since, 'run_until': run_until, 'coins': P.COINS, 'tfs': P.TFS,
        'delay_s': DELAY, 'spread_max': SPREAD_MAX, 'walk_over_mid': WALK_OVER_MID,
        'mkt_mid_min': MKT_MID_MIN if VAR != 'low_price' else None, 'stake': P.STAKE,
        'decide_coins': G_MKT_COINS if VAR == 'with_market' else P.COINS,
        'vwap_max': G_OPEN_VWAP_MAX if VAR == 'low_price' else None})
    if VAR == 'with_market':                          # no missed rows for coins it does not decide
        saved = P.COINS
        P.COINS = G_MKT_COINS
        try:
            P.missed(now0, since)
        finally:
            P.COINS = saved
    else:
        P.missed(now0, since)
    threading.Thread(target=P.market_thread, daemon=True).start()
    main_loop(run_until)


if __name__ == '__main__':
    main()
